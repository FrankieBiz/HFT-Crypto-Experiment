"""Read-only Alpaca IEX capture with a receipt-time shadow signal observer."""

from contextlib import contextmanager
from dataclasses import asdict
from decimal import Decimal
import json
import os
import time
from uuid import uuid4

from quant_common.artifacts import source_identity
from quant_common.serde import InputError, canonical_json, durable_sync
from .alpaca import tls_context
from .data import format_time, timestamp
from .intake import normalize
from .strategy import BAR, SECOND, Bars, Quote, entry_window, find_setup, fresh

ENDPOINT = 'wss://stream.data.alpaca.markets/v2/iex'


def receive_messages(socket, timeout):
    batch = json.loads(socket.recv(timeout=timeout), parse_float=Decimal)
    if not isinstance(batch, list) or not all(isinstance(row, dict) for row in batch):
        raise InputError('invalid Alpaca stream frame')
    for row in batch:
        if row.get('T') == 'error':
            code = row.get('code')
            detail = f' ({code})' if type(code) is int else ''
            raise InputError(f'Alpaca stream reported an error{detail}')
    return batch


def subscribe_nvda(socket):
    batch = receive_messages(socket, 5)
    if not any(row.get('T') == 'success' and row.get('msg') == 'connected' for row in batch):
        raise InputError('Alpaca stream did not report connected')
    socket.send(json.dumps({'action': 'auth', 'key': os.environ['APCA_API_KEY_ID'],
                            'secret': os.environ['APCA_API_SECRET_KEY']}))
    if not any(row.get('T') == 'success' and row.get('msg') == 'authenticated'
               for row in receive_messages(socket, 5)):
        raise InputError('Alpaca stream authentication failed')
    socket.send(json.dumps({'action': 'subscribe', 'quotes': ['NVDA'], 'statuses': ['NVDA']}))
    batch = receive_messages(socket, 5)
    if not any(row.get('T') == 'subscription' and 'NVDA' in row.get('quotes', [])
               and 'NVDA' in row.get('statuses', []) for row in batch):
        raise InputError('Alpaca stream subscription failed')
    return batch


def nvda_quote(row, lot, allowed):
    stamp, bid, ask, bid_size, ask_size = normalize(row, lot, allowed)
    return Quote(timestamp(stamp), Decimal(bid), Decimal(ask), bid_size, ask_size)


def observe(socket, write, opening, closing, policy, lot, allowed, now=time.time_ns, on_tick=None):
    subscribe_nvda(socket)
    bars = Bars()
    initial = now()
    boundary = max(opening, initial - (initial - opening) % BAR) + BAR
    previous_receipt = initial
    previous_quote = opening
    sequence = set()
    quotes = eligible = boundaries = 0
    while previous_receipt < closing:
        candidate = None
        try:
            batch = receive_messages(socket, min(1 if on_tick else 5,
                                                max(0.001, (boundary - previous_receipt) / SECOND)))
        except TimeoutError:
            batch = []
        received = now()
        if received < previous_receipt:
            raise InputError('local wall clock moved backward; observation halted')
        if received - previous_receipt > 8 * SECOND:
            raise InputError('observer stalled or local wall clock jumped')
        previous_receipt = received
        # Frames arriving exactly on a boundary are only eligible for the next bar.
        while boundary <= min(received, closing):
            bars.close(boundary)
            quote = bars.last
            in_window = entry_window(boundary, opening, closing)
            boundaries += in_window
            if fresh(quote, boundary) and in_window:
                eligible += len(bars.history) == bars.history.maxlen
                extra = 2 * (policy.fee_per_order + Decimal('0.005'))
                setup = find_setup(bars.history, quote, policy.tick, extra)
                if setup is not None and setup.impulse not in sequence:
                    sequence.add(setup.impulse)
                    write({'event': 'signal', 'at': format_time(boundary), 'limit': setup.limit,
                           'target': setup.target, 'stop': setup.stop,
                           'mode': 'paper' if on_tick else 'shadow'})
                    candidate = setup
            boundary += BAR
        if received >= closing:
            break
        for row in batch:
            if row.get('S') != 'NVDA':
                continue
            if row.get('T') == 's':
                write({'event': 'status', 'received': format_time(received), 'data': row})
                if (row.get('z'), row.get('sc')) in (('C', 'T'), ('A', '3'), ('B', '3')):
                    bars = Bars()
                    continue
                raise InputError('trading status changed; observation halted pending review')
            if row.get('T') == 'q' and received >= opening:
                write({'event': 'quote', 'received': format_time(received), 'data': row})
                quote = nvda_quote(row, lot, allowed)
                if not previous_quote <= quote.time <= received:
                    raise InputError('out-of-order or future provider quote')
                previous_quote = quote.time
                bars.observe(quote, received)
                quotes += 1
        if on_tick is not None and received >= opening:
            on_tick(received, bars.last, candidate)
    return {'quotes': quotes, 'full_session': initial <= opening and quotes > 0,
            'eligible_bars': eligible, 'window_bars': boundaries}


@contextmanager
def connection():
    try:
        from websockets.sync.client import connect
        from websockets.exceptions import WebSocketException
    except ImportError:
        raise InputError('live capture requires websockets==15.0.1') from None
    if not all(os.environ.get(key) for key in ('APCA_API_KEY_ID', 'APCA_API_SECRET_KEY')):
        raise InputError('Alpaca paper API keys must be present in the environment')
    try:
        with connect(ENDPOINT, ssl=tls_context(), proxy=None, open_timeout=10, close_timeout=3,
                     max_size=2**20, max_queue=16) as socket:
            yield socket
    except WebSocketException as error:
        raise InputError(f'IEX WebSocket interrupted ({type(error).__name__})') from None


def capture(output, opening, closing, policy, lot, allowed, *, on_tick=None):
    if time.time_ns() >= closing:
        raise InputError('session is already closed')
    with output.open('x', encoding='utf-8') as handle:
        def write(row):
            handle.write(json.dumps(json.loads(canonical_json(row)), separators=(',', ':')) + '\n')
            handle.flush()

        write({'event': 'start', 'symbol': 'NVDA', 'feed': 'iex', 'capture_id': str(uuid4()),
               'open': format_time(opening), 'close': format_time(closing),
               'mode': 'paper' if on_tick else 'shadow', 'policy': asdict(policy),
               'lot_shares': lot, 'conditions': sorted(allowed),
               'strategy_source': source_identity(package='quant_intraday')['source_sha256']})
        try:
            with connection() as socket:
                summary = observe(socket, write, opening, closing, policy, lot, allowed, on_tick=on_tick)
        except InputError as error:
            write({'event': 'incomplete', 'category': type(error).__name__})
            raise
        except (OSError, TimeoutError, ValueError, KeyError) as error:
            write({'event': 'incomplete', 'category': type(error).__name__})
            raise InputError('IEX observation stopped; capture marked incomplete') from None
        else:
            write({'event': 'complete' if summary['full_session'] else 'partial', **summary})
        finally:
            durable_sync(handle.fileno())
