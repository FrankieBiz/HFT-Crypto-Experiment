"""A durable paper-only order loop. Restart and reconcile by client order ID."""

from contextlib import contextmanager
from dataclasses import asdict
from decimal import Decimal, ROUND_CEILING
import fcntl
import os
from pathlib import Path
import sqlite3
from time import time_ns
from uuid import uuid4

from quant_common.serde import InputError, canonical_json
from .broker import terminal_fill
from .data import format_time
from .strategy import SECOND, entry_window, fresh, snap

EXTRA_FRICTION = Decimal('0.005')


@contextmanager
def paper_journal(path):
    path = path.resolve()
    # Lock the separate inode for the entire process, including network requests and commits.
    lock_path = path.with_name(path.name + '.lock')
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), 'rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InputError('another process owns this paper journal') from None
        if not path.exists():
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb'):
                pass
        with closing_database(path) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS configuration (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (
                    day TEXT PRIMARY KEY, policy TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS orders (
                    sequence INTEGER PRIMARY KEY,
                    day TEXT NOT NULL REFERENCES sessions(day),
                    client TEXT UNIQUE NOT NULL,
                    side TEXT NOT NULL CHECK(side IN ('buy', 'sell')),
                    price TEXT NOT NULL,
                    submitted INTEGER NOT NULL,
                    impulse INTEGER,
                    target TEXT,
                    stop TEXT,
                    status TEXT,
                    fill TEXT,
                    completed INTEGER
                );
            ''')
            yield db


@contextmanager
def closing_database(path):
    db = sqlite3.connect(path)
    try:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA foreign_keys=ON')
        yield db
    finally:
        db.close()


class PaperSession:
    def __init__(self, db, broker, day, opening, closing, policy, halt_file, *, now=time_ns):
        self.db, self.broker, self.day, self.policy = db, broker, day, policy
        self.opening, self.closing = opening, closing
        self.halt_file, self.now = Path(halt_file), now
        self.last_poll = 0
        self.last_usable_quote = None
        self.extra = policy.fee_per_order + EXTRA_FRICTION

        past_days = [row[0] for row in db.execute('SELECT day FROM sessions WHERE day != ?', (day,))]
        if any(previous > day or self.pending(previous) is not None or self.inventory(previous)[0]
               for previous in past_days):
            raise InputError('earlier exposure or disputed orders remain in the paper journal')
        current = db.execute('SELECT policy FROM sessions WHERE day=?', (day,)).fetchone()
        signature = canonical_json(asdict(policy))
        if current is not None and current['policy'] != signature:
            raise InputError('the policy for an existing paper session cannot change')
        with db:
            db.execute('INSERT OR IGNORE INTO sessions VALUES (?, ?)', (day, signature))
        self.recovery_only = self.pending(day) is not None or bool(self.inventory(day)[0])
        self.busy = self.recovery_only

    def rows(self, day=None):
        return self.db.execute('SELECT * FROM orders WHERE day=? ORDER BY sequence',
                               (day or self.day,)).fetchall()

    def pending(self, day=None):
        orders = [row for row in self.rows(day) if row['status'] is None]
        if len(orders) > 1:
            raise InputError('paper journal has multiple unresolved orders')
        return orders[0] if orders else None

    def inventory(self, day=None):
        position = None
        exit_attempts = 0
        for row in self.rows(day):
            if row['side'] == 'sell':
                if position is None:
                    raise InputError('paper journal exit exists without a confirmed entry')
                exit_attempts += 1
            if row['fill'] is None:
                continue
            if row['side'] == 'buy':
                if position is not None:
                    raise InputError('paper journal has duplicate long exposure')
                position, exit_attempts = row, 0
            else:
                position, exit_attempts = None, 0
        return position, exit_attempts

    def reconcile_positions(self):
        if self.pending() is not None:
            raise InputError('paper order is unresolved')
        # Account reconciliation includes pre-market intrusions on the same day.
        midnight = self.opening - (9 * 60 + 30) * 60 * SECOND
        snapshot = self.broker.snapshot(format_time(midnight))
        pin = self.db.execute("SELECT value FROM configuration WHERE key='account'").fetchone()
        if pin is not None and snapshot.account != pin['value']:
            raise InputError('paper account changed for this journal')
        position, _ = self.inventory()
        known = {row['client'] for row in self.rows()}
        if snapshot.shares != int(position is not None) or snapshot.order_ids != known:
            raise InputError('paper positions or broker order history disagree with the journal')
        if pin is None:
            with self.db:
                self.db.execute("INSERT INTO configuration VALUES ('account', ?)", (snapshot.account,))
        return snapshot

    def resolve(self, order, response):
        fill = terminal_fill(order, response)
        if fill is None:
            return False
        status, price = fill
        with self.db:
            self.db.execute('UPDATE orders SET status=?, fill=?, completed=? WHERE client=? AND status IS NULL',
                            (status, str(price) if price is not None else None, self.now(), order['client']))
        self.busy = bool(self.inventory()[0])
        return True

    def verify_account(self):
        if self.pending() is None:
            return self.reconcile_positions()
        pin = self.db.execute("SELECT value FROM configuration WHERE key='account'").fetchone()
        if pin is None or self.broker.account()[0] != pin['value']:
            raise InputError('paper account changed for this journal')
        order = self.pending()
        if not self.resolve(order, self.broker.lookup(order['client'])):
            raise InputError('order remains open or pending; review Alpaca Paper before restarting')
        return self.reconcile_positions()

    def submit(self, side, price, setup=None):
        client = 'nvda-paper-' + uuid4().hex
        with self.db:
            self.db.execute('''INSERT INTO orders (day, client, side, price, submitted, impulse, target, stop)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                            (self.day, client, side, format(price, 'f'), self.now(),
                             setup.impulse if setup else None, str(setup.target) if setup else None,
                             str(setup.stop) if setup else None))
        self.busy = True
        order = self.pending()
        try:
            response = self.broker.send(order)
            terminal = self.resolve(order, response)
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            raise InputError(f'paper order needs reconciliation by client ID {client}') from None
        if terminal and response['status'] == 'rejected':
            raise InputError(f'paper broker rejected order {client}; review in Alpaca Paper')

    def bank(self):
        spent = received = Decimal(0)
        for order in self.rows():
            if order['fill'] is None:
                continue
            fill = Decimal(order['fill'])
            if order['side'] == 'buy':
                spent += fill + self.extra
            else:
                received += fill - self.extra
        return self.policy.starting_cash - spent, received - spent - self.policy.overhead_per_day

    def tick(self, received, quote, setup=None):
        if setup is None and not self.busy:
            return
        now = self.now()
        if now < received or now >= self.closing:
            return
        valid = fresh(quote, now)
        if valid:
            self.last_usable_quote = quote.time
        pending = self.pending()
        if pending is not None:
            if now - self.last_poll >= SECOND:
                self.last_poll = now
                response = self.broker.lookup(pending['client'])
                if self.resolve(pending, response):
                    self.reconcile_positions()
                    if response['status'] == 'rejected':
                        raise InputError(f"paper broker rejected order {pending['client']}; review in Alpaca Paper")
                elif now - pending['submitted'] >= 8 * SECOND:
                    raise InputError(f"IOC still unresolved; review paper order {pending['client']}")
            return
        position, exits = self.inventory()
        last = self.db.execute('SELECT completed, status FROM orders WHERE day=? ORDER BY sequence DESC LIMIT 1',
                               (self.day,)).fetchone()
        if last is not None and last['status'] == 'rejected':
            raise InputError('the paper broker rejected the last order; review in Alpaca Paper')
        cash, net = self.bank()
        kill = self.halt_file.exists()
        if position is not None:
            if exits >= 3:
                raise InputError('paper liquidation attempts exhausted; review residual inventory')
            if exits and now - last['completed'] < SECOND:
                return
            mandatory = (kill or now >= position['completed'] + 180 * SECOND
                         or now >= self.closing - 300 * SECOND or exits > 0 or self.recovery_only)
            if not valid:
                last_usable = self.last_usable_quote or position['completed']
                if mandatory or now - last_usable > SECOND:
                    raise InputError('paper exit required and the quote is stale; review open inventory')
                return
            if not (mandatory or quote.bid >= Decimal(position['target'])
                    or quote.bid <= Decimal(position['stop'])
                    or net + quote.bid - self.extra <= -self.policy.loss_limit):
                return
            self.reconcile_positions()
            verified = self.now()
            if verified < now or not fresh(quote, verified) or verified >= self.closing:
                raise InputError('paper exit quote expired during reconciliation; review open inventory')
            price = snap(quote.bid - 2 * self.policy.tick, self.policy.tick, ROUND_CEILING)
            if price <= 0:
                raise InputError('paper liquidation limit invalid')
            self.submit('sell', price)
            return
        if (setup is None or kill or self.recovery_only or not fresh(quote, now)
                or not entry_window(now, self.opening, self.closing)
                or (last is not None and now - last['completed'] < 120 * SECOND)):
            return
        buys = [row for row in self.rows() if row['side'] == 'buy']
        if len(buys) >= 20 or any(row['impulse'] == setup.impulse for row in buys):
            return
        price = setup.limit
        if (quote.ask - quote.bid > Decimal('0.02') or quote.ask > price
                or not (0 < setup.stop < price < setup.target)
                or price % self.policy.tick):
            return
        reserve = price + self.extra
        if (price > self.policy.max_notional or reserve > cash
                or net - (price - setup.stop + 2 * self.extra) <= -self.policy.loss_limit):
            return
        snapshot = self.reconcile_positions()
        verified = self.now()
        if (verified >= now and reserve <= snapshot.cash and fresh(quote, verified)
                and not self.halt_file.exists() and entry_window(verified, self.opening, self.closing)):
            self.submit('buy', price, setup)

    def finish(self):
        self.verify_account()
        if self.inventory()[0] is not None:
            raise InputError('paper session ended with residual NVDA inventory')
