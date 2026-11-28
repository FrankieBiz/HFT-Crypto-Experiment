from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
import unittest

from quant_research.backtest import simulate
from quant_research.config import parse_config
from quant_research.data import Bar
from quant_research.strategy import (
    TrendSignal,
    adaptive_trend_signals,
    calendar_period_ends,
    trailing_volatility,
    trend_signals,
)
from test_inputs import raw_config

D = Decimal


def _bars(closes, start=date(2025, 1, 2)):
    bars = []
    cur = start
    for c in closes:
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        p = D(str(c))
        bars.append(Bar(cur, p, p, p, p, 100000, D('0'), None))
        cur += timedelta(days=1)
    return tuple(bars)


class AdaptiveStrategyTests(unittest.TestCase):
    def test_zero_band_daily_matches_legacy_trend_signals(self):
        bars = _bars([100, 101, 99, 102, 100, 103, 98, 105])
        self.assertEqual(
            adaptive_trend_signals(bars, 3, band_bps=0, confirm_days=1, cadence='daily'),
            trend_signals(bars, 3),
        )

    def test_hysteresis_band_eliminates_tiny_sma_cross_whipsaws(self):
        # Crosses near SMA: without band flips CASH -> LONG -> CASH -> LONG -> CASH;
        # with 100 bps (1%) band, stays LONG across index 5 before exiting on drop to 95.
        bars = _bars([100, 100, 100, 103, 100.5, 100.4, 101.2, 95])
        no_band = trend_signals(bars, 3)
        with_band = adaptive_trend_signals(bars, 3, band_bps=100)
        self.assertEqual(with_band[3], TrendSignal.LONG)
        self.assertEqual(with_band[5], TrendSignal.LONG)
        self.assertEqual(with_band[7], TrendSignal.CASH)
        self.assertGreater(
            sum(a != b for a, b in zip(no_band[3:], no_band[4:])),
            sum(a != b for a, b in zip(with_band[3:], with_band[4:])),
        )

    def test_confirm_days_requires_consecutive_bars_to_flip(self):
        bars = _bars([100, 100, 100, 110, 90, 110, 112])
        sig = adaptive_trend_signals(bars, 3, confirm_days=2)
        # Index 3 breaks up (streak 1 -> still CASH), index 4 dips (resets), index 5 (streak 1), index 6 (streak 2 -> LONG).
        self.assertEqual(sig[3], TrendSignal.CASH)
        self.assertEqual(sig[4], TrendSignal.CASH)
        self.assertEqual(sig[5], TrendSignal.CASH)
        self.assertEqual(sig[6], TrendSignal.LONG)

    def test_weekly_cadence_is_strictly_causal_when_using_calendar(self):
        bars = _bars([100, 100, 100, 110, 112, 114, 90, 91, 92, 93])
        sessions = tuple(b.session for b in bars)
        ends = calendar_period_ends(sessions, 'weekly_end')
        sig_full = adaptive_trend_signals(bars, 3, cadence='weekly_end', period_ends=ends)
        sig_prefix = adaptive_trend_signals(bars[:6], 3, cadence='weekly_end', period_ends=ends)
        self.assertEqual(sig_prefix, sig_full[:6])

    def test_trailing_volatility_is_causal_and_positive(self):
        bars = _bars([100, 102, 99, 103, 101, 105])
        vols = trailing_volatility(bars, lookback=3)
        self.assertEqual(vols[:3], (None, None, None))
        self.assertTrue(all(v > 0 for v in vols[3:]))
        self.assertEqual(vols[:5], trailing_volatility(bars[:5], lookback=3))

    def test_cash_yield_accrues_only_on_cash_and_reports_benchmark(self):
        bars = _bars([100, 100, 100, 100, 100])
        cfg = parse_config(raw_config(target_fraction='1', max_position_fraction='1', max_drawdown='1'))
        res = simulate(bars, cfg, bars[3].session, strategy='trend', multiplier=1,
                       cash_yield_annual_bps=D('504'))  # 2 bps/day (504 / 252 = 2 bps)
        # 2 evaluated sessions holding 100% cash -> (1.0002)^2 * 1000
        self.assertGreater(res['cash_yield_earned'], D('0.4'))
        self.assertEqual(res['final']['nav'], D('1000') + res['cash_yield_earned'])


if __name__ == '__main__':
    unittest.main()
