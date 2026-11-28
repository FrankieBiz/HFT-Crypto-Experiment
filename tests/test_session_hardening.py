import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest

from quant_core.serde import InputError, canonical_json, source_identity
from quant_data.alpaca import build_inputs, write_inputs
from quant_data.bundle import prepare_bundle, read_bundle
from quant_research.config import parse_config
from quant_research.evaluation import evaluate_registered, freeze_selection, parse_protocol, release_holdout
from quant_research.experiments import ExperimentRegistry
from quant_session.health import check_health, write_heartbeat
from quant_session.inputs import parse_schedule, parse_snapshot
from quant_session.ledger import DecisionLedger
from quant_session.readiness import verify_readiness
from quant_session.recovery import recover_decision
from quant_session.study_recovery import recover_study
from quant_app.locking import operator_lock
from test_inputs import raw_config
from test_shadow_session import fixtures


def _make_historical_iex_bundle(folder, feed='iex', total_days=30):
    calendar = []
    bars = []
    d = date(2025, 1, 2)
    while len(days := [c['date'] for c in calendar]) < total_days:
        if d.weekday() < 5:
            ds = d.isoformat()
            calendar.append({'date': ds, 'open': '09:30', 'close': '16:00'})
            idx = len(days)
            if idx <= 20:
                o = c = Decimal('100') + Decimal(idx) * Decimal('2')
            else:
                path = {
                    21: (Decimal('142'), Decimal('143')),
                    22: (Decimal('144'), Decimal('146')),
                    23: (Decimal('147'), Decimal('152')),
                    24: (Decimal('151'), Decimal('146')),
                    25: (Decimal('149'), Decimal('144')),
                    26: (Decimal('125'), Decimal('116')),
                    27: (Decimal('115'), Decimal('115')),
                }
                o, c = path[idx]
            hi = max(o, c) + Decimal('0.5')
            lo = min(o, c) - Decimal('0.5')
            bars.append({'t': f'{ds}T05:00:00Z', 'o': o, 'h': hi, 'l': lo, 'c': c, 'v': 1000000})
        d += timedelta(days=1)
    start = date.fromisoformat(calendar[0]['date'])
    end = date.fromisoformat(calendar[-1]['date'])
    # Bypass dividend completeness failure for non-Mar/Jun/Sep/Dec short fixture by keeping days in Jan-Feb 2025.
    retrieved = {k: '2025-03-01T00:00:00+00:00' for k in ('prices', 'distributions', 'calendar')}
    files = build_inputs(bars, [], calendar, symbol='SPY', feed=feed,
                         start=start, end=end, retrieved=retrieved)
    intake = Path(folder) / f'intake_{feed}'
    write_inputs(intake, files)
    out = Path(folder) / f'spy_{feed}.qdata'
    prepare_bundle(intake / 'prices.csv', intake / 'distributions.csv',
                   intake / 'calendar.csv', intake / 'metadata.json', out)
    return out, [c['date'] for c in calendar]


class SessionHardeningTests(unittest.TestCase):
    def test_risk_memory_latches_drawdown_across_ledger_restarts(self):
        data, config, schedule, base_snap = fixtures((100, 102, 104, 106), shares=0)
        sessions = ['2025-03-07', '2025-03-10', '2025-03-11', '2025-03-12']
        from quant_research.data import Bar, Dataset
        bars = tuple(Bar(date.fromisoformat(s), *(Decimal(str(100 + i * 2)),) * 4, 10000, Decimal(0), None)
                     for i, s in enumerate(sessions))
        dataset = Dataset(bars, {'kind': 'synthetic'}, 'a' * 64, 'b' * 64)
        sched = parse_schedule({'schema_version': 1, 'source': 'inv', 'sessions': [
            {'session': s, 'open_at': s + 'T14:30:00Z', 'close_at': s + 'T21:00:00Z'} for s in sessions]})
        cfg = parse_config({**raw_config(), 'lookback': 2, 'max_drawdown': '0.10'})

        def snap_for(day, *, cash='10000', peak='10000', halted=False, bid='104'):
            return parse_snapshot({
                'schema_version': 1, 'mode': 'offline_shadow', 'account': 'SIM', 'symbol': 'SPY',
                'currency': 'USD', 'execution_session': day, 'now': day + 'T15:00:00Z',
                'quote': {'bid': bid, 'ask': str(Decimal(bid) + 1), 'as_of': day + 'T15:00:00Z', 'data_type': 'synthetic'},
                'portfolio': {'cash': cash, 'settled_cash': cash, 'nav': cash, 'peak_nav': peak,
                              'shares': 0, 'as_of': day + 'T15:00:00Z', 'reconciled': True,
                              'pending_orders': 0, 'uncertain_orders': 0, 'halted': halted},
                'policy': {'max_quote_age_seconds': 60, 'max_account_age_seconds': 60},
            })

        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / 'ledger.sqlite'
            # Day 3: manual halt is True, valid mark suffers 15% drawdown vs peak 10000 -> must latch entry_halted.
            r1 = json.loads(DecisionLedger(db).plan(
                dataset, cfg, sched, snap_for('2025-03-11', cash='8500', peak='10000', halted=True)))
            self.assertTrue(r1['risk_memory']['mark_valid'])
            self.assertTrue(r1['risk_memory']['entry_halted'])
            self.assertIn('HALTED', r1['blockers'])

            # Fresh ledger instance on Day 4: even if portfolio declares peak_nav='8500' and halted=False,
            # ledger memory preserves 10000 peak & latched entry_halted -> blocks BUY with DRAWDOWN_LIMIT.
            r2 = json.loads(DecisionLedger(db).plan(
                dataset, cfg, sched, snap_for('2025-03-12', cash='8500', peak='8500', halted=False)))
            self.assertFalse(r2['blockers'] == [])
            self.assertIn('DRAWDOWN_LIMIT', r2['blockers'])
            self.assertEqual(Decimal(r2['risk_memory']['peak_nav']), Decimal('10000'))
            rows, total = DecisionLedger(db).history()
            self.assertEqual(total, 2)
            self.assertEqual(rows[0]['execution_session'], '2025-03-12')

    def test_invalid_mark_does_not_poison_risk_memory(self):
        data, config, schedule, base_snap = fixtures((100, 102), shares=0)
        sched = parse_schedule(schedule)
        bad_snap = json.loads(json.dumps(base_snap))
        bad_snap['portfolio']['reconciled'] = False
        bad_snap['portfolio']['peak_nav'] = '999999'
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / 'ledger.sqlite'
            report = json.loads(DecisionLedger(db).plan(data, config, sched, parse_snapshot(bad_snap)))
            self.assertFalse(report['risk_memory']['mark_valid'])
            self.assertEqual(Decimal(report['risk_memory']['peak_nav']), Decimal(0))
            self.assertFalse(report['risk_memory']['entry_halted'])

    def test_heartbeat_and_deadline_health_check(self):
        with tempfile.TemporaryDirectory() as folder:
            hb = Path(folder) / 'heartbeat.json'
            ledger = Path(folder) / 'ledger.sqlite'
            t0 = datetime(2025, 3, 11, 14, 0, tzinfo=timezone.utc)
            write_heartbeat(hb, 'waiting', now=t0, expected_session='2025-03-11',
                            expected_deadline='2025-03-11T14:40:00+00:00')
            before = check_health(hb, ledger, now=datetime(2025, 3, 11, 14, 1, tzinfo=timezone.utc))
            self.assertTrue(before['healthy'])
            after = check_health(hb, ledger, now=datetime(2025, 3, 11, 14, 41, tzinfo=timezone.utc),
                                 max_age_seconds=3600)
            self.assertFalse(after['healthy'])
            self.assertTrue(any('expected decision 2025-03-11 missing' in i for i in after['issues']))

            # Record decision into ledger -> now healthy!
            data, config, schedule, snap = fixtures((100, 102), shares=0)
            DecisionLedger(ledger).plan(data, config, parse_schedule(schedule), parse_snapshot(snap))
            healed = check_health(hb, ledger, now=datetime(2025, 3, 11, 14, 41, tzinfo=timezone.utc),
                                  max_age_seconds=3600)
            self.assertTrue(healed['healthy'], healed)

    def test_readiness_study_recovery_and_feed_mismatch(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            iex_bundle, days = _make_historical_iex_bundle(tmp, 'iex', total_days=28)
            sip_bundle, _ = _make_historical_iex_bundle(tmp, 'sip', total_days=28)
            dataset = read_bundle(iex_bundle)
            cfg = parse_config({**raw_config(), 'lookback': 2})
            cfg_path = tmp / 'config.json'
            cfg_path.write_text(canonical_json({**raw_config(), 'lookback': 2}))
            proto_raw = {
                'schema_version': 1, 'protocol_id': 'test-hist-v1', 'embargo_sessions': 1,
                'candidate_lookbacks': [2, 3], 'selection_metric': 'validation_return_under_2x_cost',
                'development_start': days[3], 'development_end': days[10],
                'validation_start': days[12], 'validation_end': days[19],
                'holdout_start': days[21], 'holdout_end': days[-1],
            }
            proto_path = tmp / 'protocol.json'
            proto_path.write_text(canonical_json(proto_raw))
            proto = parse_protocol(proto_raw, dataset)
            code = source_identity()['source_sha256']
            reg_path = tmp / 'experiments.sqlite'
            with ExperimentRegistry(reg_path) as reg:
                val = evaluate_registered(dataset, cfg, proto, code, registry=reg, run_id='spy-trend-v2-validation-1')
                art = freeze_selection(dataset, cfg, proto, code, val)
                reg.register_freeze('spy-trend-v2-validation-1', art)
                hold = release_holdout(art, dataset, cfg, proto, code, registry=reg, run_id='spy-trend-v2-holdout-1')

            out_dir = tmp / 'out'
            out_dir.mkdir()
            sel_path = out_dir / 'selection.json'
            hold_path = out_dir / 'holdout.json'
            # Test study_recovery restores all three files identically from registry!
            recovered = recover_study(bundle=iex_bundle, config=cfg_path, protocol=proto_path,
                                      registry=reg_path, output=out_dir)
            self.assertEqual(set(recovered), {'validation.json', 'selection.json', 'holdout.json'})
            self.assertEqual(hold_path.read_text(), canonical_json(hold))

            verdict = verify_readiness(bundle=iex_bundle, config=cfg_path, protocol=proto_path,
                                       selection=sel_path, holdout=hold_path, registry=reg_path,
                                       require_alpaca_feed=True)
            self.assertTrue(verdict['proceed_to_shadow'])
            self.assertEqual(verdict['price_feed'], 'iex')

            with self.assertRaisesRegex(InputError, 'feed mismatch'):
                verify_readiness(bundle=iex_bundle, config=cfg_path, protocol=proto_path,
                                 selection=sel_path, holdout=hold_path, registry=reg_path,
                                 daily_bundle=sip_bundle)

    def test_operator_lock_rejects_reentrant_contention(self):
        with tempfile.TemporaryDirectory() as folder:
            with operator_lock(folder):
                with self.assertRaises(InputError):
                    with operator_lock(folder):
                        pass
