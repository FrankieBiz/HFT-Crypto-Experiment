"""Review a prospective IEX capture cohort against a sealed historical release."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
from statistics import median

from quant_common.serde import InputError
from .data import NY, timestamp
from .strategy import BAR, SECOND, entry_window


@dataclass(frozen=True, slots=True)
class CaptureReview:
    day: str
    quotes: int
    signals: int
    delay_p95_ms: int
    valid_bar_fraction: float
    sha256: str


def review_capture(path):
    digest = hashlib.sha256()
    delays = Counter()
    signals = set()
    fresh_bars = set()
    with path.open('rb') as handle:
        def records():
            for line in handle:
                digest.update(line)
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise InputError('capture rows must be JSON objects')
                yield row

        rows = records()
        opening_row = next(rows, {})
        if (opening_row.get('event'), opening_row.get('symbol'), opening_row.get('feed')) != ('start', 'NVDA', 'iex'):
            raise InputError('expected an NVDA IEX capture header')
        opening, closing = timestamp(opening_row['open']), timestamp(opening_row['close'])
        opening_local = datetime.fromtimestamp(opening // SECOND, NY)
        closing_local = datetime.fromtimestamp(closing // SECOND, NY)
        if (opening_local.date() != closing_local.date() or opening_local.weekday() > 4
                or opening_local.strftime('%H:%M:%S') != '09:30:00'
                or closing_local.strftime('%H:%M:%S') not in ('13:00:00', '16:00:00')):
            raise InputError('capture session boundaries are invalid')
        complete = False
        previous = opening
        for row in rows:
            kind = row['event']
            if complete or kind not in ('complete', 'quote', 'signal', 'status'):
                raise InputError('incomplete capture or invalid event order')
            if kind == 'complete':
                complete = row.get('full_session') is True and row.get('quotes') == sum(delays.values())
                if not complete:
                    raise InputError('capture footer does not match the quote count')
            elif kind == 'quote':
                received = timestamp(row['received'])
                exchange = timestamp(row['data']['t'])
                if not opening <= exchange <= received < closing or received < previous:
                    raise InputError('capture quote order or lag is invalid')
                previous = received
                lag_ms = (received - exchange + 999_999) // 1_000_000
                delays[lag_ms] += 1
                boundary = opening + ((received - opening) // BAR + 1) * BAR
                if boundary - exchange <= SECOND and entry_window(boundary, opening, closing):
                    fresh_bars.add(boundary)
            elif kind == 'signal':
                at = timestamp(row['at'])
                if ((at - opening) % BAR or not entry_window(at, opening, closing)
                        or at in signals or row.get('mode') != 'shadow'):
                    raise InputError('invalid capture signal')
                signals.add(at)
    count = sum(delays.values())
    if not complete or not count:
        raise InputError('capture ended without a valid complete-session footer')
    cumulative = 0
    for delay in sorted(delays):
        cumulative += delays[delay]
        if 20 * cumulative >= 19 * count:
            break
    possible = sum(entry_window(at, opening, closing) for at in range(opening, closing, BAR))
    return CaptureReview(opening_local.date().isoformat(), count, len(signals), delay,
                         len(fresh_bars) / possible, digest.hexdigest())


def compare_prospective(paths, sealed):
    if sealed.get('verdict') != 'REVIEW_FOR_PROSPECTIVE_SHADOW' or sealed.get('cohort') != 'sealed':
        raise InputError('a sealed release permitting prospective review is required')
    base = sealed['scenarios']['base']['days']
    captures = sorted((review_capture(Path(path)) for path in paths), key=lambda item: item.day)
    dates = {capture.day for capture in captures}
    if len(captures) != 20 or len(dates) != 20 or min(dates) <= base[-1]['date']:
        raise InputError('use 20 distinct prospective sessions after the sealed cohort')
    return {'mode': 'prospective_observation', 'sealed_manifest_sha256': sealed['manifest_sha256'],
            'sealed_median_unique_signals': median(day['unique_signals'] for day in base),
            'prospective_median_unique_signals': median(item.signals for item in captures),
            'maximum_session_p95_delay_ms': max(item.delay_p95_ms for item in captures),
            'minimum_session_fresh_quote_bar_fraction': min(item.valid_bar_fraction for item in captures),
            'sessions': [{field: getattr(item, field) for field in item.__dataclass_fields__} for item in captures],
            'execution_scope': 'feed and signal comparison; broker timing and fills are outside this report'}
