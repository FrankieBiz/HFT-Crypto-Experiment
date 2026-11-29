"""Causal signals based only on completed sessions; no order or account authority."""

from collections import deque
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction

from .serde import InputError, fixed_decimal, whole


class TrendSignal(StrEnum):
    WARMUP = 'WARMUP'
    LONG = 'LONG'
    CASH = 'CASH'


def calendar_period_ends(sessions, cadence):
    """Return period-boundary dates from a predeclared session calendar without peeking at prices."""
    if cadence == 'daily':
        return frozenset(sessions)
    if cadence not in ('weekly_end', 'monthly_end'):
        raise InputError(f'unsupported signal cadence: {cadence!r}')
    ends = []
    for index, current in enumerate(sessions):
        is_last = index + 1 == len(sessions)
        if is_last:
            ends.append(current)
            continue
        nxt = sessions[index + 1]
        if cadence == 'weekly_end':
            if nxt.isocalendar()[:2] != current.isocalendar()[:2]:
                ends.append(current)
        elif (nxt.year, nxt.month) != (current.year, current.month):
            ends.append(current)
    return frozenset(ends)


@fixed_decimal
def total_return_index(bars):
    """Exact rational dividend-reinvested close index using only information up to each bar."""
    index = None
    previous_close = None
    series = []
    for bar in bars:
        index = Fraction(bar.close) if index is None else index * (Fraction(bar.close + bar.dividend) / Fraction(previous_close))
        previous_close = bar.close
        series.append(index)
    return tuple(series)


@fixed_decimal
def trend_signals(bars, lookback):
    whole(lookback, 'lookback', minimum=2)
    window = deque()
    total = Fraction(0)
    index = None
    previous_close = None
    signals = []
    for bar in bars:
        # Calculate the ratio first: a flat ex-dividend-free session is exactly 1.
        index = bar.close if index is None else index * ((bar.close + bar.dividend) / previous_close)
        previous_close = bar.close
        exact_index = Fraction(index)
        window.append(exact_index)
        total += exact_index
        if len(window) > lookback:
            total -= window.popleft()
        if len(window) < lookback:
            signals.append(TrendSignal.WARMUP)
        else:
            # Exact arithmetic over the represented indices preserves equality and
            # removes rounding drift when expired observations leave the window.
            signals.append(TrendSignal.LONG if exact_index * lookback > total else TrendSignal.CASH)
    return tuple(signals)


@fixed_decimal
def adaptive_trend_signals(bars, lookback, *, band_bps=0, confirm_days=1,
                           cadence='daily', period_ends=None):
    """Anti-whipsaw causal trend signals supporting Siegel bands, confirmation, and cadence."""
    whole(lookback, 'lookback', minimum=2)
    whole(band_bps, 'band_bps', minimum=0, maximum=5000)
    whole(confirm_days, 'confirm_days', minimum=1, maximum=60)
    if cadence not in ('daily', 'weekly_end', 'monthly_end'):
        raise InputError(f'unsupported cadence: {cadence!r}')
    if band_bps == 0 and confirm_days == 1 and cadence == 'daily':
        return trend_signals(bars, lookback)
    if cadence != 'daily' and period_ends is None:
        period_ends = calendar_period_ends(tuple(bar.session for bar in bars), cadence)

    window = deque()
    total = Fraction(0)
    index = None
    previous_close = None
    state = TrendSignal.CASH
    streak_signal = None
    streak_count = 0
    signals = []

    upper_mult = Fraction(10000 + band_bps, 10000)
    lower_mult = Fraction(10000 - band_bps, 10000)

    for bar in bars:
        index = Fraction(bar.close) if index is None else index * (Fraction(bar.close + bar.dividend) / Fraction(previous_close))
        previous_close = bar.close
        window.append(index)
        total += index
        if len(window) > lookback:
            total -= window.popleft()
        if len(window) < lookback:
            signals.append(TrendSignal.WARMUP)
            continue

        sma = total / lookback
        in_eval = cadence == 'daily' or bar.session in period_ends
        if not in_eval:
            signals.append(state)
            continue

        # Hysteresis thresholds around the exact SMA.
        above_enter = index > sma * upper_mult
        below_exit = index < sma * lower_mult if band_bps > 0 else index <= sma
        raw = TrendSignal.LONG if (above_enter or (state == TrendSignal.LONG and not below_exit)) else TrendSignal.CASH

        if raw == state:
            streak_signal = None
            streak_count = 0
        else:
            if streak_signal == raw:
                streak_count += 1
            else:
                streak_signal = raw
                streak_count = 1
            if streak_count >= confirm_days:
                state = raw
                streak_signal = None
                streak_count = 0
        signals.append(state)
    return tuple(signals)


@fixed_decimal
def trailing_volatility(bars, lookback=20):
    """Causal trailing annualized volatility (Decimal) of total-return daily changes."""
    whole(lookback, 'vol lookback', minimum=2, maximum=2520)
    returns = deque(maxlen=lookback)
    previous_close = None
    vols = []
    sqrt_252 = Decimal(252).sqrt()
    for bar in bars:
        if previous_close is None:
            previous_close = bar.close
            vols.append(None)
            continue
        ret = (bar.close + bar.dividend) / previous_close - Decimal(1)
        previous_close = bar.close
        returns.append(ret)
        if len(returns) < lookback:
            vols.append(None)
            continue
        mean = sum(returns, Decimal(0)) / lookback
        variance = sum(((r - mean) ** 2 for r in returns), Decimal(0)) / (lookback - 1)
        vol = variance.sqrt() * sqrt_252
        vols.append(vol)
    return tuple(vols)


@fixed_decimal
def vol_target_fractions(bars, *, vol_lookback=20, target_vol_annual=Decimal('0.12'),
                         base_fraction=Decimal('0.95'), min_fraction=Decimal('0.20')):
    """Causal per-bar target allocation fraction scaled inversely to trailing annualized volatility."""
    whole(vol_lookback, 'vol lookback', minimum=2, maximum=2520)
    if (not isinstance(target_vol_annual, Decimal) or not target_vol_annual.is_finite()
            or target_vol_annual <= 0 or target_vol_annual > Decimal(5)):
        raise InputError('target_vol_annual must be finite positive Decimal <= 5')
    if (not isinstance(base_fraction, Decimal) or not base_fraction.is_finite()
            or base_fraction <= 0 or base_fraction > Decimal(1)):
        raise InputError('base_fraction must be finite Decimal in (0, 1]')
    if (not isinstance(min_fraction, Decimal) or not min_fraction.is_finite()
            or min_fraction < 0 or min_fraction > base_fraction):
        raise InputError('min_fraction must lie in [0, base_fraction]')
    vols = trailing_volatility(bars, vol_lookback)
    fractions = []
    for vol in vols:
        if vol is None or vol <= 0:
            fractions.append(base_fraction)
        else:
            raw = base_fraction * (target_vol_annual / vol)
            fractions.append(max(min_fraction, min(base_fraction, raw)))
    return tuple(fractions)
