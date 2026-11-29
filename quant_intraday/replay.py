"""Offline quote replay, order admission, and delayed IOC execution."""

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from heapq import merge, heappop, heappush
from itertools import count
import random

from quant_common.serde import fixed_decimal
from .data import format_time, read_quotes, timestamp
from .strategy import BAR, SECOND, Bars, Setup, entry_window, find_setup, fresh, snap


@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    signal_feed: str = 'iex'
    execution_feed: str = 'sip'
    feed_ms: int = 500
    arrival_ms: int = 500
    report_ms: int = 500
    depth: Decimal = Decimal('0.10')
    friction: Decimal = Decimal('0.005')


BASE = Scenario('base')
SCENARIOS = (
    BASE,
    Scenario('lower_delay', feed_ms=100, arrival_ms=250, report_ms=250),
    Scenario('tail_delay', arrival_ms=1000, report_ms=1000),
    Scenario('double_friction', friction=Decimal('0.010')),
    Scenario('thin_depth', depth=Decimal('0.05')),
    Scenario('iex_only', execution_feed='iex'),
    Scenario('sip_signal', signal_feed='sip'),
)


class Simulation:
    def __init__(self, session, policy, scenario, cash, comparison=None):
        self.session, self.policy, self.scenario = session, policy, scenario
        self.bars = Bars()
        self.events = []
        self.sequence = count()
        self.cash = cash
        self.net = -policy.overhead_per_day
        self.quote = None
        self.position = None
        self.pending = False
        self.halted = False
        self.cooldown = session.opening
        self.seen = set()
        self.detected = set()
        self.orders = []
        self.attempts = self.round_trips = self.valid_bars = self.eligible_bars = 0
        self.blocked_risk = self.signals = 0
        self.window_bars = 0
        self.execution_fresh_bars = 0
        self.extra = policy.fee_per_order + scenario.friction
        self.comparison = comparison
        self.schedule(session.closing - 5 * 60 * SECOND, 'flatten')

    def schedule(self, time, event, data=None):
        heappush(self.events, (time, next(self.sequence), event, data))

    def order(self, time, side, limit, context, retry=0):
        self.pending = True
        arrival = time + self.scenario.arrival_ms * 1_000_000
        row = {'side': side, 'submitted': format_time(time), 'limit': limit, 'retry': retry}
        if side == 'SELL':
            row['reason'] = context
        else:
            row.update(target=context.target, stop=context.stop)
        self.orders.append(row)
        self.schedule(arrival, 'arrive', (row, context))

    def exit(self, time, reason, retry=0):
        if self.position is None or self.pending or self.halted:
            return
        bid = self.bars.last
        if not fresh(bid, time):
            self.halted = True
            return
        limit = snap(bid.bid - 2 * self.policy.tick, self.policy.tick, ROUND_CEILING)
        if limit <= 0:
            self.halted = True
            return
        self.order(time, 'SELL', limit, reason, retry)

    def decide(self, time):
        self.bars.close(time)
        if self.bars.history:
            self.valid_bars += 1
        if not entry_window(time, self.session.opening, self.session.closing):
            return
        self.window_bars += 1
        self.execution_fresh_bars += fresh(self.quote, time)
        self.eligible_bars += len(self.bars.history) == self.bars.history.maxlen
        if not self.bars.history or not fresh(self.bars.last, time):
            return
        quote = self.bars.last
        if self.comparison is None:
            setup = find_setup(self.bars.history, quote, self.policy.tick, 2 * self.extra)
        else:
            distances = self.comparison.get(time)
            setup = None
            if (distances and len(self.bars.history) == self.bars.history.maxlen
                    and quote.ask - quote.bid <= Decimal('0.02')):
                limit = snap(quote.ask, self.policy.tick, ROUND_CEILING)
                if limit > distances[1]:
                    setup = Setup(time, limit, limit + distances[0], limit - distances[1])
        if setup is None:
            return
        self.signals += 1
        self.detected.add(setup.impulse)
        if (self.pending or self.position or self.halted or time < self.cooldown
                or setup.impulse in self.seen or self.attempts >= 20):
            return
        reserve = setup.limit + self.extra
        if (reserve > self.cash or setup.limit > self.policy.max_notional
                or self.net - (setup.limit - setup.stop + 2 * self.extra) <= -self.policy.loss_limit):
            self.blocked_risk += 1
            return
        self.seen.add(setup.impulse)
        self.attempts += 1
        self.order(time, 'BUY', setup.limit, setup)

    def receive(self, time, quote):
        self.bars.observe(quote, time)
        if not self.position or self.pending or not fresh(quote, time):
            return
        setup = self.position[0]
        if quote.bid <= setup.stop:
            self.exit(time, 'stop')
        elif quote.bid >= setup.target:
            self.exit(time, 'target')
        if quote.bid + self.net - self.extra <= -self.policy.loss_limit:
            self.exit(time, 'loss_limit')

    def arrive(self, time, payload):
        row, context = payload
        side = row['side']
        quote = self.quote
        fill = None
        if time < self.session.closing and fresh(quote, time):
            price, depth = ((quote.ask, quote.ask_size) if side == 'BUY' else (quote.bid, quote.bid_size))
            within_limit = price <= row['limit'] if side == 'BUY' else price >= row['limit']
            if within_limit and depth * self.scenario.depth >= 1:
                fill = price
        status = 'filled' if fill is not None else 'unfilled'
        row.update(arrival=format_time(time), status=status, fill=fill)
        self.schedule(time + self.scenario.report_ms * 1_000_000, 'report', (row, context))

    def report(self, time, payload):
        row, context = payload
        self.pending = False
        row['reported'] = format_time(time)
        price = row['fill']
        if row['side'] == 'BUY':
            if price is None:
                self.cooldown = time + 120 * SECOND
                return
            self.cash -= price + self.extra
            self.net -= price + self.extra
            self.position = (context, self.attempts)
            self.schedule(time + 180 * SECOND, 'timeout', data=self.attempts)
            return
        if price is not None:
            self.net += price - self.extra
            self.position = None
            self.cooldown = time + 120 * SECOND
            self.round_trips += 1
        elif row['retry'] < 2:
            self.pending = True  # Reserve the retry so a quote cannot reset its attempt count.
            self.schedule(time + SECOND, 'retry', (context, row['retry'] + 1))
        else:
            self.halted = True

    def handle(self, time, kind, payload):
        if kind == 'bar':
            self.decide(time)
        elif kind == 'market':
            self.quote = payload
        elif kind == 'signal':
            self.receive(time, payload)
        elif kind == 'arrive':
            self.arrive(time, payload)
        elif kind == 'report':
            self.report(time, payload)
        elif kind == 'retry':
            self.pending = False
            self.exit(time, *payload)
        elif kind == 'flatten' or (kind == 'timeout' and self.position and self.position[1] == payload):
            self.exit(time, kind)

    def run(self):
        signal = getattr(self.session, self.scenario.signal_feed)
        execution = getattr(self.session, self.scenario.execution_feed)
        args = self.session.opening, self.session.closing
        lag = self.scenario.feed_ms * 1_000_000
        market = ((q.time, 1, 'market', q) for q in read_quotes(execution, *args))
        signal = ((q.time + lag, 2, 'signal', q) for q in read_quotes(signal, *args))
        bars = ((t, 0, 'bar', None) for t in range(self.session.opening + BAR, self.session.closing + 1, BAR))
        for time, priority, event, data in merge(market, signal, bars, key=lambda item: item[:2]):
            while self.events and self.events[0][0] <= time and self.events[0][0] < self.session.closing:
                stamp, _, kind, payload = heappop(self.events)
                self.handle(stamp, kind, payload)
            if time <= self.session.closing:
                self.handle(time, event, data)
        residual = self.position is not None or self.pending
        mark = None
        if self.position and fresh(self.quote, self.session.closing):
            mark = max(Decimal(0), self.quote.bid - self.extra)
        return {'date': self.session.day, 'orders': self.orders, 'signals': self.signals,
                'unique_signals': len(self.detected),
                'valid_bars': self.valid_bars, 'eligible_bars': self.eligible_bars,
                'window_bars': self.window_bars, 'execution_fresh_bars': self.execution_fresh_bars,
                'entry_attempts': self.attempts, 'risk_rejections': self.blocked_risk,
                'round_trips': self.round_trips, 'recovery_latched': self.halted,
                'unresolved_exposure': residual, 'residual_mark': mark,
                'net_pnl': None if residual else self.net, 'cash_spendable_at_close': self.cash,
                'daily_loss_limit_breached': not residual and self.net < -self.policy.loss_limit}


def matched_times(session, day):
    """Move each base entry attempt to a random boundary in its half-hour bin."""
    randomizer = random.Random(f'20261129:{session.day}')
    selected = {}
    width = 30 * 60 * SECOND
    for order in day.get('orders', []):
        if order['side'] != 'BUY':
            continue
        original = timestamp(order['submitted'])
        lower = session.opening + (original - session.opening) // width * width
        available = [candidate for candidate in range(lower, lower + width, BAR)
                     if candidate not in selected
                     and entry_window(candidate, session.opening, session.closing)]
        if available:
            candidate = randomizer.choice(available)
            selected[candidate] = order['target'] - order['limit'], order['limit'] - order['stop']
    return selected


@fixed_decimal
def replay(sessions, policy, scenario, comparison=None):
    cash = policy.starting_cash
    reports = []
    blocked = False
    for index, session in enumerate(sessions):
        if blocked:
            # Continue auditing every file even though an unreconciled position blocks trading.
            for source in (session.iex, session.sip):
                for _ in read_quotes(source, session.opening, session.closing):
                    pass
            reports.append({'date': session.day, 'skipped': 'prior session exposure unreconciled'})
            continue
        times = matched_times(session, comparison[index]) if comparison is not None else None
        result = Simulation(session, policy, scenario, cash, times).run()
        reports.append(result)
        blocked = result['unresolved_exposure']
        if not blocked:
            cash += result['net_pnl']  # Same-symbol sale proceeds settle next business day.
    return reports
