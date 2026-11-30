"""Read-only checks of the paper account, exchange clock, and real IEX stream."""

from datetime import datetime, time, timezone
from time import monotonic, time_ns

from quant_common.serde import InputError
from .broker import AlpacaPaper
from .capture import connection, nvda_quote, receive_messages, subscribe_nvda
from .data import NY, format_time
from .paper_cli import session_bounds
from .strategy import SECOND, fresh


def verify_quote(socket, initial, opening, closing, lot, allowed, now, *, wait=20):
    expires = monotonic() + wait
    batch = initial
    while True:
        received = now()
        # A non-resumption status in the same frame invalidates any quoted prices.
        if any(row.get('T') == 's' and row.get('S') == 'NVDA'
               and (row.get('z'), row.get('sc')) not in (('C', 'T'), ('A', '3'), ('B', '3'))
               for row in batch):
            raise InputError('NVDA trading status interrupted the quote verification')
        for row in reversed(batch):
            if row.get('T') != 'q' or row.get('S') != 'NVDA':
                continue
            quote = nvda_quote(row, lot, allowed)
            if opening <= quote.time <= received < closing and fresh(quote, received):
                return {'status': 'verified', 'quote_time_utc': format_time(quote.time),
                        'age_ms': round((received - quote.time) / 1_000_000, 2)}
            break
        remaining = expires - monotonic()
        if remaining <= 0:
            raise InputError('no fresh, valid NVDA quote arrived within 20 seconds')
        try:
            batch = receive_messages(socket, remaining)
        except TimeoutError:
            raise InputError('no fresh, valid NVDA quote arrived within 20 seconds') from None


def preflight(get, *, require_quote=False, expected_day=None, lot=1, allowed=frozenset({'R'}),
              connect=connection, now=time_ns):
    # This instance has a read transport only. It cannot transmit orders.
    broker = AlpacaPaper(get, None)
    clock = broker.clock()
    clock_time = datetime.fromisoformat(clock['timestamp'])
    checked = now()
    if (clock_time.utcoffset() is None or type(clock['is_open']) is not bool
            or abs(clock_time.timestamp() - checked / SECOND) > 2):
        raise InputError('paper broker and local clocks disagree')
    market_open = clock['is_open']
    local_date = clock_time.astimezone(NY).date()
    next_open = datetime.fromisoformat(clock['next_open'])
    if next_open.utcoffset() is None:
        raise InputError('broker next open timestamp lacks a time zone')
    session = local_date if market_open else next_open.astimezone(NY).date()
    if require_quote and not market_open:
        raise InputError('regular market must be open for a fresh-quote preflight')
    if expected_day is not None and session != expected_day:
        raise InputError('broker calendar session differs from the requested date')
    opening, closing = session_bounds(get, session.isoformat())
    if (market_open and not opening <= checked < closing
            or not market_open and abs(next_open.timestamp() - opening / SECOND) > 1):
        raise InputError('broker calendar and session clock disagree')
    broker.verify_nvda()
    midnight = datetime.combine(local_date, time(), tzinfo=NY).astimezone(timezone.utc)
    snapshot = broker.snapshot(midnight.isoformat())
    with connect() as socket:
        initial = subscribe_nvda(socket)
        quote_status = (verify_quote(socket, initial, opening, closing, lot, allowed, now)
                        if require_quote else {'status': 'not_requested'})
    return {'mode': 'read_only_open_preflight', 'checked_at_utc': format_time(checked),
            'paper_account': 'authenticated_and_active', 'nvda_asset': 'active_and_tradable',
            'initial_account_flat_and_idle': snapshot.shares == 0 and not snapshot.order_ids,
            'market_open': market_open, 'session': session.isoformat(),
            'opening_utc': format_time(opening), 'closing_utc': format_time(closing),
            'iex_subscription': 'confirmed', 'open_quote': quote_status}
