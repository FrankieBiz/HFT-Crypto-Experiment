from pathlib import Path
from decimal import Decimal
import json
import tempfile
import unittest

from quant_data.bundle import prepare_universe_bundle, read_universe_bundle
from quant_research.portfolio import parse_portfolio_config, run_multi_asset_research, simulate_portfolio
from quant_research.serde import InputError

ROOT = Path(__file__).resolve().parents[1]


class MultiAssetPortfolioTests(unittest.TestCase):
    def _build_universe(self, folder):
        src = ROOT / 'examples/multi_asset'
        bundle = Path(folder) / 'universe.mqdata'
        prepare_universe_bundle([src / sym for sym in ('SPY', 'TLT', 'GLD', 'SHV')], bundle)
        return read_universe_bundle(bundle)

    def test_multi_asset_universe_bundle_and_simulation_run_deterministically(self):
        with tempfile.TemporaryDirectory() as folder:
            universe = self._build_universe(folder)
            cfg = parse_portfolio_config(json.loads((ROOT / 'examples/multi_asset/portfolio_config.json').read_text()))
            start = universe['sessions'][max(cfg.lookback, cfg.vol_lookback)]
            first = run_multi_asset_research(universe, cfg, start)
            second = run_multi_asset_research(universe, cfg, start)
            self.assertEqual(first, second)
            self.assertEqual([s['cost_multiplier'] for s in first['scenarios']], [1, 2, 5])
            p1 = first['scenarios'][0]['portfolio']
            self.assertEqual(set(p1['symbols']), {'SPY', 'TLT', 'GLD', 'SHV'})
            self.assertGreater(p1['trade_count'], 0)
            self.assertGreater(p1['final']['nav'], Decimal('0'))

    def test_t_plus_one_settlement_prevents_same_day_proceeds_recycling(self):
        with tempfile.TemporaryDirectory() as folder:
            universe = self._build_universe(folder)
            raw = json.loads((ROOT / 'examples/multi_asset/portfolio_config.json').read_text())
            raw['settlement_days'] = 1
            cfg = parse_portfolio_config(raw)
            start = universe['sessions'][25]
            res = simulate_portfolio(universe['datasets'], cfg, start, strategy='trend', multiplier=1)
            # Every curve point preserves nonnegative settled and unsettled cash.
            for row in res['equity_curve']:
                self.assertGreaterEqual(row['settled_cash'], Decimal('0'))
                self.assertGreaterEqual(row['unsettled_cash'], Decimal('0'))
                self.assertGreaterEqual(row['receivables'], Decimal('0'))

    def test_portfolio_config_rejects_invalid_fields(self):
        raw = json.loads((ROOT / 'examples/multi_asset/portfolio_config.json').read_text())
        for bad in (
            dict(raw, mode='live'),
            dict(raw, symbols=[]),
            dict(raw, defensive_symbol='SPY'),
            dict(raw, weighting='magic'),
            dict(raw, target_gross_fraction='1.5'),
        ):
            with self.subTest(bad=bad), self.assertRaises(InputError):
                parse_portfolio_config(bad)


if __name__ == '__main__':
    unittest.main()
