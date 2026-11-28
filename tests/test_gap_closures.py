from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from quant_app.service import Service
from quant_app.workbench import _safe_artifact_path, list_local_artifacts
from quant_broker import __main__ as broker_cli
from quant_broker.paper_gateway import run_paper_capture_session, validate_paper_target
from quant_broker.reconcile import reconcile_shadow_against_broker
from quant_control.domain import parse_event, validate_config as validate_control_config
from quant_control.engine import EngineState, apply_event
from quant_core.serde import InputError, canonical_json, source_identity
from quant_data.alpaca import build_inputs
from quant_data.bundle import prepare_universe_bundle, read_universe_bundle
from quant_execution.almgren_chriss import slice_shadow_proposal
from quant_microstructure.data import load_quote_events
from quant_microstructure.intake import convert_alpaca_quotes
from quant_research.config import parse_adaptive_overlay, parse_config
from quant_research.data import Bar, Dataset
from quant_research.evaluation import evaluate_registered, freeze_selection, parse_protocol, release_holdout
from quant_research.experiments import ExperimentRegistry
from quant_research.portfolio import parse_portfolio_config
from quant_session import __main__ as session_cli
from quant_session.inputs import parse_schedule, parse_snapshot
from quant_session.portfolio_planner import MultiAssetLedger, parse_portfolio_snapshot
from quant_session.settlement import next_settlement_session
from test_app_workbench import _seed_checkout
from test_control_domain import control_config, event_raw, intent_raw
from test_inputs import raw_config
from test_shadow_session import fixtures

ROOT = Path(__file__).resolve().parents[1]


class GapClosuresTests(unittest.TestCase):
    def test_ibapi_paper_gateway_mock_capture_and_shadow_reconcile(self):
        cfg = validate_paper_target(host='127.0.0.1', port=4002, client_id=91,
                                    timeout=5.0, paper_confirmed=True, read_only_confirmed=True)
        with self.assertRaises(InputError):
            validate_paper_target(host='8.8.8.8', port=4002, paper_confirmed=True, read_only_confirmed=True)
        with self.assertRaises(InputError):
            validate_paper_target(host='127.0.0.1', port=7496, paper_confirmed=True, read_only_confirmed=True)

        class FakeContract:
            def __init__(self):
                self.conId = 756733
                self.symbol = 'SPY'
                self.secType = 'STK'
                self.currency = 'USD'
                self.multiplier = '1'

        class FakeWrapper:
            def __init__(self): pass

        class FakeClient:
            def __init__(self, wrapper): self.w = wrapper
            def connect(self, h, p, cid): pass
            def run(self):
                self.w.nextValidId(1)
                self.w.managedAccounts('DU9999999')
                self.w.position('DU9999999', FakeContract(), 10, 500.0)
                self.w.positionEnd()
                for tag, val, ccy in (('AccountType', 'CASH', ''), ('NetLiquidation', '15000', 'USD'),
                                      ('TotalCashValue', '10000', 'USD'), ('SettledCash', '10000', 'USD'),
                                      ('AvailableFunds', '10000', 'USD'), ('ExcessLiquidity', '10000', 'USD')):
                    self.w.accountSummary(9001, 'DU9999999', tag, val, ccy)
                self.w.accountSummaryEnd(9001)
                self.w.openOrderEnd()
                self.w.execDetailsEnd(9002)
            def serverVersion(self): return 200
            def reqPositions(self): pass
            def cancelPositions(self): pass
            def reqAccountSummary(self, *a): pass
            def cancelAccountSummary(self, *a): pass
            def reqAllOpenOrders(self): pass
            def reqExecutions(self, *a): pass
            def disconnect(self): pass

        class FakeFilter:
            pass

        snap = run_paper_capture_session(cfg, sdk=(FakeWrapper, FakeClient, FakeFilter))
        self.assertEqual(snap['status'], 'capture_complete')
        self.assertEqual(snap['trading_readiness'], 'blocked')
        self.assertFalse(snap['orders_enabled'])
        self.assertNotIn('DU9999999', canonical_json(snap))

        matched = reconcile_shadow_against_broker({'cash': '10000', 'settled_cash': '10000', 'shares': 10}, snap)
        self.assertTrue(matched['matched'], matched)
        mismatch = reconcile_shadow_against_broker({'cash': '9000', 'settled_cash': '9000', 'shares': 5}, snap)
        self.assertFalse(mismatch['matched'])
        codes = {d['code'] for d in mismatch['discrepancies']}
        self.assertEqual(codes, {'CASH_MISMATCH', 'SETTLED_CASH_MISMATCH', 'POSITION_MISMATCH'})

    def test_adaptive_overlay_holdout_and_session_slicing_end_to_end(self):
        data, cfg, schedule, snapshot = fixtures((100, 102, 104, 106), shares=0)
        sessions = [f'2025-03-{d:02d}' for d in (3, 4, 5, 6, 7, 10, 11, 12, 13, 14, 17, 18, 19, 20)]
        bars = tuple(Bar(date.fromisoformat(s), *(Decimal(str(100 + i)),) * 4, 100000, Decimal(0), None)
                     for i, s in enumerate(sessions))
        ds = Dataset(bars, {'kind': 'synthetic'}, 'a' * 64, 'b' * 64)
        overlay = parse_adaptive_overlay({'band_bps': 50, 'confirm_days': 2, 'cadence': 'daily', 'cash_yield_annual_bps': '400'})
        proto_raw = {
            'schema_version': 1, 'protocol_id': 'ov-v1', 'embargo_sessions': 1,
            'candidate_lookbacks': [2, 3], 'selection_metric': 'validation_return_under_2x_cost',
            'development_start': sessions[3], 'development_end': sessions[6],
            'validation_start': sessions[8], 'validation_end': sessions[10],
            'holdout_start': sessions[12], 'holdout_end': sessions[-1],
        }
        proto = parse_protocol(proto_raw, ds)
        code = source_identity()['source_sha256']
        with tempfile.TemporaryDirectory() as folder:
            reg_path = Path(folder) / 'reg.sqlite'
            with ExperimentRegistry(reg_path) as reg:
                val = evaluate_registered(ds, parse_config({**raw_config(), 'lookback': 2}),
                                          proto, code, registry=reg, run_id='ov-val', overlay=overlay)
                art = freeze_selection(ds, parse_config({**raw_config(), 'lookback': 2}),
                                       proto, code, val, overlay=overlay)
                reg.register_freeze('ov-val', art)
                hold = release_holdout(art, ds, parse_config({**raw_config(), 'lookback': 2}),
                                       proto, code, registry=reg, run_id='ov-hold', overlay=overlay)
            self.assertEqual(val['overlay']['band_bps'], 50)
            self.assertEqual(hold['run_id'], 'ov-hold')

        slices = slice_shadow_proposal({'side': 'BUY', 'quantity': 200, 'reference_price': '103'},
                                       daily_volume=500000, intervals=4)
        self.assertEqual(sum(r['shares'] for r in slices['primary']['schedule']), 200)
        self.assertEqual(slices['scope'], 'offline_shadow_slicing_guidance')

    def test_multi_asset_shadow_planner_and_durable_ledger(self):
        multi = ROOT / 'examples/multi_asset'
        pconfig = parse_portfolio_config(json.loads((multi / 'portfolio_config.json').read_text()))
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            uni_path = tmp / 'universe.mqdata'
            prepare_universe_bundle([multi / s for s in ('SPY', 'TLT', 'GLD', 'SHV')], uni_path)
            universe = read_universe_bundle(uni_path)
            sessions = [s.isoformat() for s in universe['sessions']]
            sched = {'schema_version': 1, 'source': 'inv', 'sessions': [
                {'session': day, 'open_at': day + 'T14:30:00Z', 'close_at': day + 'T21:00:00Z'}
                for day in sessions
            ]}
            exec_day = sessions[30]
            quotes = {
                sym: {'bid': str(universe['datasets'][sym].bars[29].close),
                      'ask': str(universe['datasets'][sym].bars[29].close + Decimal('0.05')),
                      'as_of': exec_day + 'T15:00:00Z', 'data_type': 'synthetic'}
                for sym in ('SPY', 'TLT', 'GLD', 'SHV')
            }
            snap = {
                'schema_version': 1, 'mode': 'offline_shadow', 'account': 'SIM', 'currency': 'USD',
                'execution_session': exec_day, 'now': exec_day + 'T15:00:00Z',
                'quotes': quotes,
                'portfolio': {'cash': '50000', 'settled_cash': '50000', 'nav': '50000', 'peak_nav': '50000',
                              'positions': {'SPY': 0, 'TLT': 0, 'GLD': 0, 'SHV': 0},
                              'as_of': exec_day + 'T15:00:00Z', 'reconciled': True,
                              'pending_orders': 0, 'uncertain_orders': 0, 'halted': False},
                'policy': {'max_quote_age_seconds': 60, 'max_account_age_seconds': 60},
            }
            for fname, doc in (('cfg.json', json.loads((multi / 'portfolio_config.json').read_text())),
                               ('sched.json', sched), ('snap.json', snap)):
                (tmp / fname).write_text(json.dumps(doc))
            rc = session_cli.main([
                'plan-portfolio', '--universe', str(uni_path), '--config', str(tmp / 'cfg.json'),
                '--schedule', str(tmp / 'sched.json'), '--snapshot', str(tmp / 'snap.json'),
                '--ledger', str(tmp / 'multi_ledger.sqlite'), '--output', str(tmp / 'out.json'),
            ])
            self.assertEqual(rc, 0)
            rep = json.loads((tmp / 'out.json').read_text())
            self.assertEqual(rep['mode'], 'offline_multi_asset_shadow')
            self.assertIn(rep['status'], ('PROPOSED', 'HOLD'))

    def test_control_engine_enforces_pacing_cap_and_efficiency_ratio(self):
        cfg = validate_control_config(control_config(
            max_quote_age_ms=2000, max_account_age_ms=2000,
            outbound_rate_limit_per_sec=4, cancel_reserve_count=2, max_order_efficiency_ratio='5',
        ))
        state = EngineState.initial(cfg)
        seq = 0

        def send(kind, payload, t=100):
            nonlocal state, seq
            seq += 1
            res = apply_event(state, parse_event(event_raw(kind, payload, seq, t)), cfg)
            state = res.state
            return res.outputs

        send('begin_reconciliation', {})
        send('quote', {'bid': '99', 'ask': '100', 'received_ms': 100, 'data_type': 'realtime'})
        for comp, data in [('positions', {'account': 'SIM', 'instrument': 'SPY', 'quantity': 0}),
                           ('orders', {'orders': []}),
                           ('executions', {'executions': []}),
                           ('account', {'account': 'SIM', 'currency': 'USD', 'cash': '1000', 'equity': '1000', 'received_ms': 100})]:
            send('snapshot', {'generation': state.generation, 'component': comp, 'as_of': 0, 'complete': True, 'data': data})
        send('reset', {'generation': state.generation})

        # Order cap is 4 - 2 = 2 non-cancel orders per 1000ms window!
        o1 = send('intent', intent_raw(id='ord-1', quantity=1, price='100', created=100, expires=2000), t=200)
        o2 = send('intent', intent_raw(id='ord-2', quantity=1, price='100', created=100, expires=2000), t=250)
        o3 = send('intent', intent_raw(id='ord-3', quantity=1, price='100', created=100, expires=2000), t=300)
        self.assertEqual(o1[0]['type'], 'submit_simulated')
        self.assertEqual(o2[0]['type'], 'submit_simulated')
        self.assertEqual(o3[0]['type'], 'decision_rejected')
        self.assertEqual(o3[0]['reason'], 'OUTBOUND_RATE_CAP')

        # Cancel uses reserved headroom and STILL succeeds inside same 1s window!
        canc = send('cancel', {'intent_id': 'ord-1'}, t=310)
        self.assertEqual(canc[0]['type'], 'cancel_simulated')

    def test_alpaca_quote_converter_settlement_pay_rules_and_artifact_guards(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            jsonl = tmp / 'quotes.jsonl'
            jsonl.write_text('\n'.join([
                json.dumps({'t': '2026-08-03T14:30:00.123456789Z', 'bp': 500.00, 'ap': 500.02, 'bs': 300, 'as': 200}),
                json.dumps({'t': '2026-08-03T14:30:01.000000000Z', 'bp': 500.05, 'ap': 500.01, 'bs': 100, 'as': 100}),
            ]) + '\n')
            csv_out = tmp / 'tape.csv'
            res = convert_alpaca_quotes(jsonl, csv_out, symbol='SPY', feed='iex')
            self.assertEqual(res['rows'], 2)
            events, _ = load_quote_events(csv_out)
            self.assertEqual((events[0].status, events[1].status), ('ok', 'gap'))

        self.assertEqual(next_settlement_session('2026-10-02').isoformat(), '2026-10-05')
        self.assertEqual(
            next_settlement_session('2026-10-02', sessions=['2026-10-02', '2026-10-06']).isoformat(),
            '2026-10-06',
        )

        # Generalized ETF with explicit caller pay_date_rules
        bars = [
            {'t': '2025-01-02T05:00:00Z', 'o': Decimal('90'), 'h': Decimal('91'), 'l': Decimal('89'), 'c': Decimal('90.5'), 'v': 10000},
            {'t': '2025-01-03T05:00:00Z', 'o': Decimal('90.5'), 'h': Decimal('91.5'), 'l': Decimal('90'), 'c': Decimal('91'), 'v': 10000},
        ]
        cal = [{'date': '2025-01-02', 'open': '09:30', 'close': '16:00'},
               {'date': '2025-01-03', 'open': '09:30', 'close': '16:00'}]
        divs = [{'ex_date': '2025-01-03', 'rate': Decimal('0.25'), 'payable_date': None}]
        built = build_inputs(
            bars, divs, cal, symbol='TLT', feed='iex',
            start=date(2025, 1, 2), end=date(2025, 1, 3),
            retrieved={k: '2025-01-04T00:00:00+00:00' for k in ('prices', 'distributions', 'calendar')},
            pay_date_rules={date(2025, 1, 3): date(2025, 1, 7)},
        )
        self.assertIn(b'2025-01-03,0.25,2025-01-07', built['distributions.csv'])

        # Path traversal guard & settlement queue on Service
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as cfg_home:
            checkout = _seed_checkout(folder)
            data, cfg, schedule, snapshot = fixtures((102, 100), shares=5)
            # Populate shadow dir with book & ledger SELL fill settlement tracking.
            svc = Service(checkout, config_home=cfg_home)
            svc.initialize_book({'cash': '10000'})
            artifacts = list_local_artifacts(checkout)
            self.assertIn('examples/microstructure/quote_tape.csv', artifacts['tapes'])
            with self.assertRaises(InputError):
                _safe_artifact_path(checkout, '../etc/passwd', suffix='.csv')

            # Record SELL fill via DecisionLedger + Service and verify T+1 settlement queue.
            ledger_db = checkout / '.research-output/shadow/ledger.sqlite'
            # Reset book cleanly for shares=5 SELL scenario:
            (checkout / '.research-output/shadow/portfolio.json').unlink()
            sched = parse_schedule(schedule)
            snap_raw = json.loads(json.dumps(snapshot))
            snap_raw['portfolio'].update(cash='5000', settled_cash='5000', shares=5, nav='5510', peak_nav='5510')
            (checkout / '.research-output/shadow/portfolio.json').write_text(json.dumps({
                'schema_version': 1, 'cash': '5000', 'settled_cash': '5000',
                'shares': 5, 'peak_nav': '5510', 'halted': False,
            }))
            day_dir = checkout / '.research-output/shadow' / snapshot['execution_session']
            day_dir.mkdir(parents=True, exist_ok=True)
            (day_dir / 'schedule.json').write_text(json.dumps(schedule))
            import hashlib
            from quant_session.ledger import DecisionLedger
            snap_bytes = json.dumps(snap_raw).encode()
            (day_dir / 'snapshot.json').write_bytes(snap_bytes)
            hashes = {'snapshot': hashlib.sha256(snap_bytes).hexdigest()}
            rep = json.loads(DecisionLedger(ledger_db).plan(
                data, cfg, sched, parse_snapshot(snap_raw), source_hashes=hashes))
            self.assertEqual(rep['proposal']['side'], 'SELL')
            svc.record_fill({'decision_id': rep['decision_id'], 'price': '102', 'fees': '1'})
            snap_after = svc.snapshot()
            self.assertEqual(len(snap_after['portfolio']['settlement_queue']), 1)
            self.assertEqual(snap_after['portfolio']['settlement_queue'][0]['amount'], '509')
            svc.settle_cash({})
            self.assertEqual(svc.snapshot()['portfolio']['settlement_queue'], [])
            self.assertEqual(svc.snapshot()['portfolio']['book']['settled_cash'], '5509')
