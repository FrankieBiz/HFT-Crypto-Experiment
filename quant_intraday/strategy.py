"""Causal bar construction and the fixed NVDA continuation rule."""

from collections import deque
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from statistics import median

SECOND = 1_000_000_000
BAR = 15 * SECOND
FRESH = SECOND
WINDOW = 27


@dataclass(frozen=True, slots=True)
class Quote:
    time: int
    bid: Decimal
    ask: Decimal
    bid_size: int
    ask_size: int

    @property
    def valid(self):
        return 0 < self.bid < self.ask and self.bid_size > 0 and self.ask_size > 0

    @property
    def locked_or_crossed(self):
        return 0 < self.ask <= self.bid and self.bid_size > 0 and self.ask_size > 0

    @property
    def mid(self):
        return (self.bid + self.ask) / 2


@dataclass(frozen=True, slots=True)
class Bar:
    time: int
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True, slots=True)
class Setup:
    impulse: int
    limit: Decimal
    target: Decimal
    stop: Decimal


def fresh(quote, time):
    return quote is not None and quote.valid and 0 <= time - quote.time <= FRESH


def snap(price, tick, rounding=ROUND_FLOOR):
    return (price / tick).to_integral_value(rounding=rounding) * tick


class Bars:
    def __init__(self):
        self.history = deque(maxlen=WINDOW)
        self.last = self.high = self.low = None
        self.last_valid = None
        self.interrupted_at = None
        self.invalid = False

    def observe(self, quote, received):
        if quote.locked_or_crossed and 0 <= received - quote.time <= FRESH:
            if self.interrupted_at is None:
                self.interrupted_at = received
        elif not fresh(quote, received):
            self.invalid = True
        else:
            if self.interrupted_at is not None:
                self.invalid |= received - self.interrupted_at >= FRESH
                self.interrupted_at = None
            self.high = quote.mid if self.high is None else max(self.high, quote.mid)
            self.low = quote.mid if self.low is None else min(self.low, quote.mid)
            self.last_valid = quote
        self.last = quote

    def close(self, time):
        valid = self.last_valid
        if (self.invalid or not fresh(valid, time)
                or (self.interrupted_at is not None and time - self.interrupted_at >= FRESH)):
            self.history.clear()
        else:
            self.history.append(Bar(time, valid.mid if self.high is None else self.high,
                                    valid.mid if self.low is None else self.low, valid.mid))
        self.high = self.low = None
        self.invalid = False


def entry_window(time, opening, closing):
    minute = 60 * SECOND
    return (opening + 10 * minute <= time <= closing - 10 * minute
            and (time <= opening + 120 * minute or time >= closing - 120 * minute))


def find_setup(history, quote, tick, extra_cost):
    if len(history) != WINDOW or quote.ask - quote.bid > Decimal('0.02'):
        return None
    bars = list(history)
    context, impulse, pullback, trigger = bars[:20], bars[20:24], bars[24:26], bars[26]
    origin = context[-1].close
    peak = max(impulse, key=lambda bar: bar.high)
    rise = peak.high - origin
    noise = max(tick, median(bar.high - bar.low for bar in context))
    if (rise < 4 * noise or peak.high <= max(bar.high for bar in context)
            or impulse[-1].close - origin < rise * Decimal('0.75')):
        return None
    low = min(bar.low for bar in pullback)
    high = max(bar.high for bar in pullback)
    if not (rise * Decimal('0.30') <= peak.high - low <= rise * Decimal('0.65')
            and high < trigger.close <= trigger.high < peak.high):
        return None
    limit = snap(quote.ask, tick, ROUND_CEILING)
    target, stop = snap(peak.high, tick), snap(low - tick, tick)
    reward, risk = target - limit - extra_cost, limit - stop + extra_cost
    if not (stop > 0 and reward >= risk > 0):
        return None
    return Setup(peak.time, limit, target, stop)
