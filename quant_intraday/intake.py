"""Import one verified Alpaca calendar session into replay quote files."""

import csv
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import shutil
from pathlib import Path
import tempfile

from quant_common.artifacts import publish_report
from quant_common.serde import InputError, canonical_json, decimal_value, iso_date, whole
from .alpaca import calendar_day, historical_quotes
from .data import COLUMNS, NY, Policy, timestamp


def normalize(row, lot, allowed):
    flags = row['c']
    if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
        raise InputError('quote conditions missing')
    if not flags or not set(flags) <= allowed:
        return row['t'], '0', '0', 0, 0
    prices = []
    for field in ('bp', 'ap'):
        number = row[field]
        if type(number) not in (int, Decimal):
            raise InputError('quote prices must be numeric')
        text = format(number, 'f')
        decimal_value(text, field)
        prices.append(text)
    sizes = [whole(whole(row[key], key, minimum=0) * lot, key, minimum=0) for key in ('bs', 'as')]
    return row['t'], *prices, *sizes


def download(get, day, policy, output, lot, allowed):
    iso_date(day, 'session')
    if day == '2025-09-16':
        raise InputError('excluded exploratory session')
    Policy.parse(policy)
    if output.exists() or not output.parent.is_dir():
        raise InputError('output directory must be new, with an existing parent')
    row = calendar_day(get, day)

    def boundary(key):
        return (datetime.fromisoformat(f'{day}T{row[key]}').replace(tzinfo=NY)
                .astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))

    opening, closing = boundary('open'), boundary('close')
    start, end = timestamp(opening), timestamp(closing)
    if (datetime.fromisoformat(f"{day}T{row['open']}").strftime('%H:%M:%S') != '09:30:00'
            or datetime.fromisoformat(f"{day}T{row['close']}").strftime('%H:%M:%S') not in
            ('13:00:00', '16:00:00') or datetime.now(timezone.utc).timestamp() - end / 1e9 < 900):
        raise InputError('session calendar is invalid or SIP data is still within the last 15 minutes')
    session = {'date': day, 'open': opening, 'close': closing}
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        folder = Path(temp)
        for feed in ('iex', 'sip'):
            path = folder / f'{feed}.csv'
            previous = start
            count = 0
            with path.open('w', encoding='ascii', newline='') as handle:
                writer = csv.writer(handle, lineterminator='\n')
                writer.writerow(COLUMNS)
                for quote in historical_quotes(get, opening, closing, feed):
                    at = timestamp(quote['t'])
                    if at == end:
                        continue  # Alpaca inclusive end; regular session is half open.
                    if not previous <= at < end:
                        raise InputError('provider returned unordered or out-of-session data')
                    previous = at
                    writer.writerow(normalize(quote, lot, allowed))
                    count += 1
            if count == 0:
                raise InputError(f'{feed} returned no quotes')
            with path.open('rb') as handle:
                session[feed] = {'path': path.name, 'sha256': hashlib.file_digest(handle, 'sha256').hexdigest()}
        manifest = {'schema_version': 1, 'kind': 'historical', 'symbol': 'NVDA', 'policy': policy,
                    'provenance': f'Alpaca historical IEX/SIP; lot shares={lot}; eligible conditions={sorted(allowed)}',
                    'sessions': [session]}
        # Publish the manifest last. On a partial write, remove only our own new folder.
        output.mkdir(mode=0o700)
        try:
            for feed in ('iex', 'sip'):
                (folder / f'{feed}.csv').rename(output / f'{feed}.csv')
            publish_report(output / 'manifest.json', canonical_json(manifest))
        except OSError:
            shutil.rmtree(output)
            raise
        except InputError:
            shutil.rmtree(output)
            raise
    return output / 'manifest.json'
