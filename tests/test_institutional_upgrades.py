"""Tests for volatility targeting, correlation risk parity, impact calibration, and closed-loop paper OMS."""

import csv
from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

from quant_app.workbench import run_workbench
from quant_core.serde import canonical_json
from quant_data.bundle import prepare_bundle, prepare_universe_bundle, read_bundle, read_universe_bundle
from quant_execution.almgren_chriss import calibrate_execution_model
from quant_research.backtest import run_research
from quant_research.config import parse_config
from quant_research.portfolio import parse_portfolio_config, simulate_portfolio
from quant_research.strategy import vol_target_fractions
from quant_session.paper_loop import run_closed_loop_paper_session

ROOT = Path(__file__).resolve().parents[1]


def _weekdays(start, count):
    out, cur = [], start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _write_intake(folder, symbol, sessions, step_bps):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    px = Decimal('100.00')
    with (folder / 'prices.csv').open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f, lineterminator='\n')
        w.writerow(['session', 'open', 'high', 'low', 'close', 'volume'])
        for day, bps in zip(sessions, step_bps):
            op = px
            cl = (op * (Decimal(10000 + bps) / Decimal(10000))).quantize(Decimal('0.01'))
            hi = (max(op, cl) * Decimal('1.005')).quantize(Decimal('0.01'))
            lo = (min(op, cl) * Decimal('0.995')).quantize(Decimal('0.01'))
            w.writerow([day.isoformat(), str(op), str(hi), str(lo), str(cl), '3000000'])
            px = cl
    with (folder / 'distributions.csv').open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f, lineterminator='\n')
        w.writerow(['ex_date', 'amount', 'pay_date'])
        if len(sessions) > 40:
            w.writerow([sessions[30].isoformat(), '0.50', sessions[33].isoformat()])
    with (folder / 'calendar.csv').open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f, lineterminator='\n')
        w.writerow(['session'])
        for d in sessions:
            w.writerow([d.isoformat()])
    meta = {
        'schema_version': 1, 'symbol': symbol, 'currency': 'USD', 'kind': 'synthetic',
        'price_policy': 'raw_unadjusted', 'corporate_actions': 'complete_dividends_no_splits',
        'splits_in_interval': False, 'review_note': 'test synthetic fixture',
        'sources': {
            'prices': {'name': 'syn', 'reference': 'test', 'license_reference': 'test', 'retrieved_at': '2026-11-29T00:00:00Z'},
            'distributions': {'name': 'syn', 'reference': 'test', 'license_reference': 'test', 'retrieved_at': '2026-11-29T00:00:00Z'},
            'calendar': {'name': 'syn', 'reference': 'test', 'license_reference': 'test', 'retrieved_at': '2026-11-29T00:00:00Z'},
        },
    }
    (folder / 'metadata.json').write_text(canonical_json(meta), encoding='utf-8')
    return folder


class InstitutionalUpgradesTests(unittest.TestCase):
    def _research_cfg(self):
        return parse_config({
            'schema_version': 1, 'mode': 'simulation', 'symbol': 'SPY', 'initial_cash': '100000.00',
            'lookback': 20, 'target_fraction': '0.95', 'max_position_fraction': '0.98',
            'max_shares': 5000, 'max_order_notional': '200000.00', 'max_drawdown': '0.35',
            'participation_limit': '0.10',
            'costs': {'half_spread_bps': '1.0', 'slippage_bps': '2.0', 'impact_bps': '1.0',
                      'commission_per_share': '0.005', 'minimum_commission': '1.00',
                      'exchange_fee_bps': '0.2', 'sell_fee_bps': '0.3'},
        })

    def test_vol_targeting_de_risks_volatile_entry_and_preserves_legacy_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            days = _weekdays(date(2025, 1, 2), 90)
            # Volatile choppy wave followed by crash so high trailing vol scales initial BUY fraction down
            steps = [((-320 if i % 2 == 0 else 335) if 15 <= i < 40 else (20 if i < 65 else -120)) for i in range(90)]
            d_in = _write_intake(t / 'spy_in', 'SPY', days, steps)
            bpath = t / 'spy.qdata'
            prepare_bundle(d_in / 'prices.csv', d_in / 'distributions.csv', d_in / 'calendar.csv', d_in / 'metadata.json', bpath)
            ds = read_bundle(bpath)
            cfg = self._research_cfg()

            fracs = vol_target_fractions(ds.bars, vol_lookback=20, target_vol_annual=Decimal('0.12'), base_fraction=cfg.target_fraction)
            self.assertEqual(len(fracs), 90)
            self.assertLess(min(fracs[25:55]), cfg.target_fraction)

            plain = run_research(ds, cfg, days[42])
            vol_tgt = run_research(ds, cfg, days[42], target_vol_annual=Decimal('0.12'), vol_lookback=20)
            p2 = next(s['trend'] for s in plain['scenarios'] if s['cost_multiplier'] == 2)
            v2 = next(s['trend'] for s in vol_tgt['scenarios'] if s['cost_multiplier'] == 2)
            self.assertEqual(v2['target_vol_annual'], Decimal('0.12'))
            self.assertLess(v2['maximum_drawdown'], p2['maximum_drawdown'])

    def test_correlation_adjusted_risk_parity_prefers_uncorrelated_sleeve(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            days = _weekdays(date(2025, 1, 2), 90)
            rng = random.Random(77)
            common = [18 + (i % 5) * 4 - 8 for i in range(90)]
            # SPY and QQQ strongly positively correlated; GLD uncorrelated/counter-phase; SHV flat cash proxy
            steps_map = {
                'SPY': [r + rng.randint(-5, 5) for r in common],
                'QQQ': [r + rng.randint(-5, 5) for r in common],
                'GLD': [24 - (i % 7) * 3 + rng.randint(-6, 6) for i in range(90)],
                'SHV': [2 for _ in range(90)],
            }
            dirs = [_write_intake(t / f'in_{s}', s, days, v) for s, v in steps_map.items()]
            upath = t / 'u.mqdata'
            prepare_universe_bundle(dirs, upath)
            univ = read_universe_bundle(upath)

            base_raw = {
                'schema_version': 1, 'mode': 'simulation', 'symbols': ['SPY', 'QQQ', 'GLD'],
                'defensive_symbol': 'SHV', 'initial_cash': '200000.00', 'lookback': 20, 'vol_lookback': 20,
                'band_bps': 0, 'confirm_days': 1, 'cadence': 'weekly_end', 'weighting': 'inverse_volatility',
                'target_gross_fraction': '0.96', 'max_asset_fraction': '0.60', 'max_shares_per_asset': 5000,
                'max_order_notional': '200000.00', 'max_drawdown': '0.25', 'participation_limit': '0.10',
                'rebalance_band_bps': 50, 'settlement_days': 1, 'cash_yield_annual_bps': '300',
                'costs': {'half_spread_bps': '1.0', 'slippage_bps': '2.0', 'impact_bps': '1.0',
                          'commission_per_share': '0.005', 'minimum_commission': '1.00',
                          'exchange_fee_bps': '0.2', 'sell_fee_bps': '0.3'},
            }
            inv_res = simulate_portfolio(univ['datasets'], parse_portfolio_config(base_raw), days[30], strategy='trend', multiplier=2)
            corr_res = simulate_portfolio(
                univ['datasets'], parse_portfolio_config({**base_raw, 'weighting': 'risk_parity_corr'}),
                days[30], strategy='trend', multiplier=2,
            )
            gld_inv = inv_res['final']['positions']['GLD']
            gld_corr = corr_res['final']['positions']['GLD']
            self.assertGreater(gld_corr, gld_inv)

    def test_calibrate_execution_model_and_cli(self):
        orders = [
            {'side': 'BUY', 'arrival_price': '500.00', 'decision_shares': 1000, 'horizon_seconds': 1800,
             'benchmark_close': '500.80',
             'fills': [{'quantity': 600, 'price': '500.12', 'fees': '3.00'},
                       {'quantity': 400, 'price': '500.20', 'fees': '2.00'}]},
            {'side': 'SELL', 'arrival_price': '505.00', 'decision_shares': 800, 'horizon_seconds': 1800,
             'benchmark_close': '504.20',
             'fills': [{'quantity': 800, 'price': '504.88', 'fees': '4.00'}]},
        ]
        rep = calibrate_execution_model(orders)
        self.assertEqual(rep['sample_count'], 2)
        self.assertEqual(rep['fill_rate'], Decimal('1'))
        self.assertGreater(rep['calibrated_temporary_impact_eta'], Decimal(0))

        with tempfile.TemporaryDirectory() as tmp:
            in_p = Path(tmp) / 'in.json'
            out_p = Path(tmp) / 'out.json'
            in_p.write_text(canonical_json({
                'schema_version': 1, 'daily_volatility': '0.015', 'adv_shares': 4000000, 'executed_orders': orders,
            }), encoding='utf-8')
            proc = subprocess.run(
                [sys.executable, '-m', 'quant_execution', 'calibrate', '--input', str(in_p), '--output', str(out_p)],
                cwd=str(ROOT), capture_output=True, text=True, check=True,
            )
            self.assertIn('Wrote offline execution report', proc.stdout)
            cli_out = json.loads(out_p.read_text(encoding='utf-8'))
            self.assertEqual(cli_out['sample_count'], 2)

    def test_closed_loop_paper_oms_t1_crash_recovery_and_workbench(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            days = _weekdays(date(2026, 5, 1), 65)
            # Clear trend up -> SELL exit -> re-BUY so both BUY, SELL (T+1 unsettled cash!), and crash drill occur
            steps = [18 if i < 38 else (-95 if i < 48 else 65) for i in range(65)]
            d_in = _write_intake(t / 'spy_in', 'SPY', days, steps)
            bpath = t / 'spy.qdata'
            prepare_bundle(d_in / 'prices.csv', d_in / 'distributions.csv', d_in / 'calendar.csv', d_in / 'metadata.json', bpath)
            ds = read_bundle(bpath)
            cfg = self._research_cfg()

            # Trigger crash recovery mid-BUY on days[25]
            report = run_closed_loop_paper_session(
                ds, cfg, start_session=days[25], end_session=days[60],
                workdir=t / 'paper_work', crash_on_session=days[25],
            )
            self.assertEqual(report['sessions_evaluated'], 36)
            self.assertEqual(report['reconciled_sessions'], 36)
            self.assertEqual(report['mismatch_count'], 0)
            self.assertFalse(report['orders_enabled'])
            self.assertEqual(report['trading_readiness'], 'blocked')
            self.assertTrue(report['crash_restart_reconciled'])
            self.assertGreaterEqual(report['executed_parent_orders'], 2)
            self.assertGreater(report['executed_child_fills'], 0)
            self.assertIsNotNone(report['execution_calibration'])

            # Also verify CLI subcommand `paper-rehearse` & workbench runners
            cfg_p = t / 'cfg.json'
            out_p = t / 'paper_cli.json'
            cfg_p.write_text(canonical_json({
                'schema_version': 1, 'mode': 'simulation', 'symbol': 'SPY', 'initial_cash': '100000.00',
                'lookback': 20, 'target_fraction': '0.95', 'max_position_fraction': '0.98',
                'max_shares': 5000, 'max_order_notional': '200000.00', 'max_drawdown': '0.35',
                'participation_limit': '0.10',
                'costs': {'half_spread_bps': '1.0', 'slippage_bps': '2.0', 'impact_bps': '1.0',
                          'commission_per_share': '0.005', 'minimum_commission': '1.00',
                          'exchange_fee_bps': '0.2', 'sell_fee_bps': '0.3'},
            }), encoding='utf-8')
            subprocess.run([
                sys.executable, '-m', 'quant_session', 'paper-rehearse',
                '--bundle', str(bpath), '--config', str(cfg_p),
                '--start-session', days[25].isoformat(), '--end-session', days[60].isoformat(),
                '--crash-session', days[25].isoformat(),
                '--workdir', str(t / 'cli_work'), '--output', str(out_p),
            ], cwd=str(ROOT), check=True, capture_output=True)
            cli_rep = json.loads(out_p.read_text(encoding='utf-8'))
            self.assertEqual(cli_rep['mismatch_count'], 0)

            wb_paper = run_workbench(ROOT, {'tool': 'paper_rehearse', 'params': {'lookback': 30, 'session_count': 20}})
            self.assertEqual(wb_paper['tool'], 'paper_rehearse')
            self.assertEqual(wb_paper['report']['mismatch_count'], 0)

            wb_rp = run_workbench(ROOT, {'tool': 'portfolio_research', 'params': {'lookback': 20, 'weighting': 'risk_parity_corr'}})
            self.assertEqual(wb_rp['config']['weighting'], 'risk_parity_corr')

            wb_vt = run_workbench(ROOT, {'tool': 'single_research', 'params': {'lookback': 30, 'target_vol_annual': '0.12'}})
            self.assertEqual(wb_vt['tool'], 'single_research')
