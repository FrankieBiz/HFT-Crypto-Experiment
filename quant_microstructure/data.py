"""Streaming L1 quote-event reader with strict clock, sequence, and gap semantics."""

from dataclasses import dataclass
from decimal import Decimal
import re

from quant_core.serde import InputError, decimal_value, iso_date, whole
from quant_core.streaming import stream_csv_rows

COLUMNS = ('session', 'ts_exchange_ns', 'ts_recv_ns', 'symbol', 'feed_scope',
           'sequence', 'bid', 'ask', 'bid_size', 'ask_size', 'status')
FEED_SCOPES = ('consolidated_sip_proxy', 'single_venue_iex', 'exchange_mbo', 'synthetic')
STATUSES = ('ok', 'gap', 'disconnect', 'halt')
SYMBOL_RE = re.compile(r'[A-Z0-9.-]{1,12}\Z')


@dataclass(frozen=True)
class QuoteEvent:
    session: str
    ts_exchange_ns: int
    ts_recv_ns: int
    symbol: str
    feed_scope: str
    sequence: int
    bid: Decimal | None
    ask: Decimal | None
    bid_size: int
    ask_size: int
    status: str


def parse_event_row(row):
    if len(row) != len(COLUMNS):
        raise InputError('quote event CSV row has wrong field count')
    session = iso_date(row[0], 'session').isoformat()
    ts_ex = whole(int(row[1]), 'ts_exchange_ns', minimum=0, maximum=10**19)
    ts_recv = whole(int(row[2]), 'ts_recv_ns', minimum=0, maximum=10**19)
    symbol = row[3]
    if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol):
        raise InputError(f'invalid symbol in quote tape: {symbol!r}')
    scope = row[4]
    if scope not in FEED_SCOPES:
        raise InputError(f'unsupported feed_scope: {scope!r}')
    seq = whole(int(row[5]), 'sequence', minimum=0, maximum=10**15)
    status = row[10]
    if status not in STATUSES:
        raise InputError(f'unsupported event status: {status!r}')
    if status == 'ok':
        bid = decimal_value(row[6], 'bid', positive=True)
        ask = decimal_value(row[7], 'ask', positive=True)
        if bid >= ask:
            raise InputError('crossed or locked ok quote event')
        bid_size = whole(int(row[8]), 'bid_size', minimum=0, maximum=10**12)
        ask_size = whole(int(row[9]), 'ask_size', minimum=0, maximum=10**12)
    else:
        bid = decimal_value(row[6], 'bid', positive=True) if row[6] else None
        ask = decimal_value(row[7], 'ask', positive=True) if row[7] else None
        bid_size = whole(int(row[8]), 'bid_size', minimum=0, maximum=10**12) if row[8] else 0
        ask_size = whole(int(row[9]), 'ask_size', minimum=0, maximum=10**12) if row[9] else 0
    return QuoteEvent(session, ts_ex, ts_recv, symbol, scope, seq, bid, ask, bid_size, ask_size, status)


def stream_quote_events(path, *, digest_out=None):
    """Stream quote events lazily with monotonic receive-time and sequence checks."""
    prev_recv = None
    prev_seq = None
    prev_session = None
    scopes = set()
    for row in stream_csv_rows(path, COLUMNS, digest_out=digest_out):
        try:
            event = parse_event_row(row)
        except ValueError as error:
            if isinstance(error, InputError):
                raise
            raise InputError(f'malformed quote event field: {error}') from error
        scopes.add(event.feed_scope)
        if len(scopes) > 1:
            raise InputError('mixed feed scopes inside one event stream are forbidden')
        if prev_session is not None and event.session < prev_session:
            raise InputError('quote stream session regression')
        if prev_recv is not None:
            if event.ts_recv_ns < prev_recv:
                raise InputError('quote stream receive timestamp regression')
            if event.ts_recv_ns == prev_recv and event.sequence <= prev_seq:
                raise InputError('equal-timestamp quote events must have strictly increasing sequence')
        prev_recv = event.ts_recv_ns
        prev_seq = event.sequence
        prev_session = event.session
        yield event


def load_quote_events(path):
    """Materialize validated quote events along with stream SHA-256."""
    digest_box = {}
    events = tuple(stream_quote_events(path, digest_out=digest_box))
    if not events:
        raise InputError('quote event stream cannot be empty')
    return events, digest_box['sha256']
