"""Strict session manifest and immutable hash-verified streamed quote input."""

import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from quant_common.artifacts import publish_report
from quant_common.serde import InputError, canonical_json, decimal_value, iso_date, read_json_document, strict_keys, whole
from .strategy import Quote, SECOND

NY = ZoneInfo('America/New_York')
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
TIMESTAMP = re.compile(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z')
COLUMNS = ('timestamp', 'bid', 'ask', 'bid_size', 'ask_size')


def timestamp(value):
    match = TIMESTAMP.fullmatch(value or '')
    if not match:
        raise InputError('expected UTC RFC3339 timestamp')
    base = datetime.fromisoformat(match[1]).replace(tzinfo=timezone.utc) - EPOCH
    return (base.days * 86400 + base.seconds) * SECOND + int((match[2] or '').ljust(9, '0'))


def format_time(ns):
    seconds, fraction = divmod(ns, SECOND)
    return f'{EPOCH + timedelta(seconds=seconds):%Y-%m-%dT%H:%M:%S}.{fraction:09d}Z'


@dataclass(frozen=True, slots=True)
class Policy:
    starting_cash: Decimal
    max_notional: Decimal
    loss_limit: Decimal
    tick: Decimal
    fee_per_order: Decimal
    overhead_per_day: Decimal

    @classmethod
    def parse(cls, raw):
        fields = cls.__dataclass_fields__
        strict_keys(raw, fields, 'policy')
        values = {key: decimal_value(raw[key], key, positive=key not in
                  ('fee_per_order', 'overhead_per_day')) for key in fields}
        if values['max_notional'] > values['starting_cash'] or values['loss_limit'] > values['starting_cash']:
            raise InputError('risk limits must fit starting cash')
        return cls(**values)


@dataclass(frozen=True, slots=True)
class Source:
    path: Path
    digest: str


@dataclass(frozen=True, slots=True)
class Session:
    day: str
    opening: int
    closing: int
    iex: Source
    sip: Source


def source(raw, folder):
    strict_keys(raw, ('path', 'sha256'), 'quote source')
    if not isinstance(raw['path'], str) or not re.fullmatch('[a-f0-9]{64}', str(raw['sha256'])):
        raise InputError('quote path and SHA-256 required')
    path = (folder / raw['path']).resolve()
    if not path.is_relative_to(folder):
        raise InputError('quote file must be inside the manifest directory')
    return Source(path, raw['sha256'])


def load_manifest(path):
    raw, content = read_json_document(path)
    return (*parse_manifest(raw, path), hashlib.sha256(content).hexdigest())


def parse_manifest(raw, path):
    strict_keys(raw, ('schema_version','symbol','kind','provenance','policy','sessions'), 'manifest')
    if (type(raw['schema_version']) is not int or raw['schema_version'] != 1
            or raw['symbol'] != 'NVDA' or raw['kind'] not in ('synthetic', 'historical')
            or not isinstance(raw['provenance'], str) or not raw['provenance'].strip()
            or not isinstance(raw['sessions'], list) or not raw['sessions']):
        raise InputError('invalid manifest version, instrument, provenance or sessions')
    sessions = []
    previous = ''
    for row in raw['sessions']:
        strict_keys(row, ('date', 'open', 'close', 'iex', 'sip'), 'session')
        day = iso_date(row['date'], 'session date')
        beginning, end = timestamp(row['open']), timestamp(row['close'])
        local_open = datetime.fromtimestamp(beginning // SECOND, NY)
        local_close = datetime.fromtimestamp(end // SECOND, NY)
        if (row['date'] <= previous or day.weekday() > 4 or row['date'] == '2025-09-16'
                or local_open.date() != day or local_close.date() != day
                or local_open.strftime('%H:%M:%S') != '09:30:00'
                or local_close.strftime('%H:%M:%S') not in ('13:00:00', '16:00:00')
                or beginning % SECOND or end % SECOND):
            raise InputError('invalid, duplicate, unordered or excluded session')
        folder = path.resolve().parent
        sessions.append(Session(row['date'], beginning, end, source(row['iex'], folder),
                                source(row['sip'], folder)))
        previous = row['date']
    return raw['kind'], Policy.parse(raw['policy']), sessions


def read_quotes(source, opening, closing):
    digest = hashlib.sha256()

    def lines(handle):
        for line in handle:
            digest.update(line)
            yield line.decode('ascii')

    with source.path.open('rb') as handle:
        reader = csv.DictReader(lines(handle))
        if tuple(reader.fieldnames or ()) != COLUMNS:
            raise InputError('invalid quote CSV header')
        previous = opening
        count = 0
        for row in reader:
            strict_keys(row, COLUMNS, 'quote row')
            time = timestamp(row['timestamp'])
            if time < previous or time >= closing:
                raise InputError('quote timestamps must be ordered inside the session')
            previous = time
            sizes = [whole(int(row[key]), key, minimum=0) for key in COLUMNS[-2:]]
            count += 1
            yield Quote(time, decimal_value(row['bid'], 'bid'), decimal_value(row['ask'], 'ask'), *sizes)
        if not count or digest.hexdigest() != source.digest:
            raise InputError(f'empty quote stream or digest mismatch: {source.path.name}')


def assemble(paths, output):
    sessions = []
    template = None
    directory = output.resolve().parent
    for path in paths:
        raw, _ = read_json_document(path)
        kind, _, parsed = parse_manifest(raw, path)
        if kind != 'historical' or len(parsed) != 1:
            raise InputError('assemble requires individual historical session manifests')
        header = {key: value for key, value in raw.items() if key != 'sessions'}
        if template is None:
            template = header
        elif template != header:
            raise InputError('session policies and provenance must match')
        session = raw['sessions'][0]
        for feed in ('iex', 'sip'):
            entry = getattr(parsed[0], feed)
            if not entry.path.is_relative_to(directory):
                raise InputError('session inputs must be below the combined manifest directory')
            session[feed]['path'] = str(entry.path.relative_to(directory))
        sessions.append(session)
    sessions.sort(key=lambda row: row['date'])
    if len({row['date'] for row in sessions}) != len(sessions):
        raise InputError('duplicate session')
    publish_report(output, canonical_json({**template, 'sessions': sessions}))
