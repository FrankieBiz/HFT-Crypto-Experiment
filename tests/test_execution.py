from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from quant_execution.almgren_chriss import almgren_chriss_schedule, analyze_shortfall
from quant_research.serde import InputError

ROOT = Path(__file__).resolve().parents[1]


class ExecutionTests(unittest.TestCase):
    def test_almgren_chriss_twap_and_front_loaded_frontier(self):
        twap = almgren_chriss_schedule(
            total_shares=1000, horizon_seconds=600, intervals=10,
            arrival_price=Decimal('500'), daily_volatility=Decimal('0.015'),
            adv_shares=50_000_000, temporary_impact_eta=Decimal('0.0005'),
            permanent_impact_gamma=Decimal('0.00001'), risk_aversion=Decimal('0'),
        )
        self.assertEqual(sum(r['shares'] for r in twap['primary']['schedule']), 1000)
        self.assertTrue(all(r['shares'] == 100 for r in twap['primary']['schedule']))

        urgent = almgren_chriss_schedule(
            total_shares=1000, horizon_seconds=600, intervals=10,
            arrival_price=Decimal('500'), daily_volatility=Decimal('0.015'),
            adv_shares=50_000_000, temporary_impact_eta=Decimal('0.0005'),
            permanent_impact_gamma=Decimal('0.00001'), risk_aversion=Decimal('0.01'),
        )
        self.assertEqual(sum(r['shares'] for r in urgent['primary']['schedule']), 1000)
        # Higher risk aversion front-loads early slices and lowers shortfall variance.
        self.assertGreater(urgent['primary']['schedule'][0]['shares'], urgent['primary']['schedule'][-1]['shares'])
        self.assertLess(urgent['primary']['shortfall_std_dollars'], twap['primary']['shortfall_std_dollars'])
        self.assertGreater(urgent['primary']['expected_cost_dollars'], twap['primary']['expected_cost_dollars'])

    def test_implementation_shortfall_attribution_math(self):
        report = analyze_shortfall(
            side='BUY', arrival_price=Decimal('100'), decision_shares=100,
            fills=[{'quantity': 60, 'price': '100.10', 'fees': '0.35'},
                   {'quantity': 20, 'price': '100.20', 'fees': '0.35'}],
            benchmark_close=Decimal('101.00'),
        )
        # Filled 80: VWAP=(6006+2004)/80=100.125 -> exec slippage = 0.125 * 80 = $10.
        # Unfilled 20 * (101 - 100) = $20 opportunity. Fees = $0.70. Total = $30.70.
        self.assertEqual(report['filled_shares'], 80)
        self.assertEqual(report['execution_slippage_dollars'], Decimal('10'))
        self.assertEqual(report['opportunity_cost_dollars'], Decimal('20'))
        self.assertEqual(report['explicit_fees_dollars'], Decimal('0.70'))
        self.assertEqual(report['total_implementation_shortfall_dollars'], Decimal('30.70'))

    def test_cli_plan_and_analyze(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = Path(folder) / 'plan_cfg.json'
            cfg.write_text(json.dumps({
                'schema_version': 1, 'total_shares': 500, 'horizon_seconds': 300, 'intervals': 5,
                'arrival_price': '500', 'daily_volatility': '0.012', 'adv_shares': 10000000,
                'temporary_impact_eta': '0.0005', 'permanent_impact_gamma': '0.00001', 'risk_aversion': '0.001',
            }))
            out = Path(folder) / 'plan.json'
            res = subprocess.run([sys.executable, '-m', 'quant_execution', 'plan',
                                  '--config', str(cfg), '--output', str(out)],
                                 cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(json.loads(out.read_text())['mode'], 'offline_execution_plan')


if __name__ == '__main__':
    unittest.main()
