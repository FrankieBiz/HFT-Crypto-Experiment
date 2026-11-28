"""Offline Alpaca historical quote JSON/JSONL -> strict causal quote_tape.csv converter."""

import csv
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from quant_core.serde import InputError, decimal_value, read_json_document, whole
from .data import COLUMNS

NY = ZoneInfo('America/New_York')
FEED_MAP = {'iex': 'single_venue_iex', 'sip': 'consolidated_sip_proxy', 'synthetic': 'synthetic'}


def _parse_ns_timestamp(stamp):
    if not isinstance(stamp, str) or 'T' not in stamp:
        raise InputError('quote timestamp must be ISO-8601 string')
    clean = stamp.replace('Z', '+00:00')
    head, _, rest = clean.partition('.')
    if rest:
        frac = rest[:rest.index('+')] if '+' in rest else rest
        if not frac.isdigit() or len(frac) > 9:
            raise InputError(f'invalid nanosecond fraction: {stamp}')
        sub_ns = int(frac.ljust(9, '0'))
        base = datetime.fromisoformat(head + '+00:00')
    else:
        sub_ns = 0
        base = datetime.fromisoformat(clean)
    if base.utcoffset() is None:
        raise InputError('quote timestamp requires timezone')
    epoch_s = int(base.timestamp())
    return epoch_s * 1_000_000_000 + sub_ns, base.astimezone(NY).date().isoformat()


def convert_alpaca_quotes(input_path, output_csv, *, symbol='SPY', feed='iex'):
    """Normalize local exported Alpaca quote records (JSON object or JSONL lines) into strict CSV."""
    if feed not in FEED_MAP:
        raise InputError(f'unsupported feed for quote conversion: {feed!r}')
    scope = FEED_MAP[feed]
    path = Path(input_path)
    text = path.read_text(encoding='utf-8').strip()
    if not text:
        raise InputError('empty Alpaca quotes file')

    records = []
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    is_jsonl = len(lines) > 1 and all(ln.startswith('{') and ln.endswith('}') for ln in lines)
    if is_jsonl:
        for line in lines:
            records.append(json.loads(line))
    elif text.startswith('{') or text.startswith('['):
        raw, _ = read_json_document(path)
        if isinstance(raw, list):
            records = raw
        elif isinstance(raw, dict):
            quotes = raw.get('quotes')
            if isinstance(quotes, dict):
                records = quotes.get(symbol, [])
            elif isinstance(quotes, list):
                records = quotes
            else:
                raise InputError('expected quotes array or map in JSON document')
    else:
        raise InputError('expected JSON or JSONL quote records')

    if not records:
        raise InputError(f'no quote records found for {symbol}')

    rows = []
    last_ts = -1
    for seq, q in enumerate(records, start=1):
        if not isinstance(q, dict) or not isinstance(q.get('t'), str):
            raise InputError('malformed quote object')
        ts_recv_ns, ny_session = _parse_ns_timestamp(q['t'])
        if ts_recv_ns < last_ts:
            raise InputError('quote timestamps regressed in offline file')
        last_ts = ts_recv_ns
        bid = decimal_value(str(q.get('bp', 0)), 'bp')
        ask = decimal_value(str(q.get('ap', 0)), 'ap')
        bsize = whole(int(q.get('bs', 0)), 'bs', minimum=0)
        asize = whole(int(q.get('as', 0)), 'as', minimum=0)
        if bid <= 0 or ask <= 0 or bid >= ask or (bsize == 0 and asize == 0):
            status = 'gap'
            bid_s = format(bid, 'f') if bid > 0 else ''
            ask_s = format(ask, 'f') if ask > 0 else ''
        else:
            status = 'ok'
            bid_s = format(bid, 'f')
            ask_s = format(ask, 'f')
        rows.append([ny_session, ts_recv_ns, ts_recv_ns, symbol, scope, seq,
                     bid_s, ask_s, bsize, asize, status])

    out = Path(output_csv)
    with out.open('w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle, lineterminator='\n')
        writer.writerow(COLUMNS)
        writer.writerows(rows)
    return {'rows': len(rows), 'symbol': symbol, 'feed_scope': scope, 'output': str(out)}
