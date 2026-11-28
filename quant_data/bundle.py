"""Normalize declared local sources into bounded, reproducible research bundles."""

import csv
from datetime import datetime, timedelta
import hashlib
import io
import os
from pathlib import Path
import re
import tempfile
from zipfile import BadZipFile, ZipFile, ZipInfo, ZIP_DEFLATED, ZIP_STORED
import zlib

from quant_core.serde import (InputError, canonical_json, decimal_value, durable_sync,
                              iso_date, read_json_document, strict_keys)
from quant_research.data import COLUMNS, load_dataset

MAX_MEMBER = 32 * 1024 * 1024
MEMBERS = ('dataset.csv', 'manifest.json', 'intake.json')
INPUTS = ('prices', 'distributions', 'calendar', 'metadata')
METADATA_KEYS = ('schema_version', 'symbol', 'currency', 'kind', 'price_policy',
                 'corporate_actions', 'splits_in_interval', 'review_note', 'sources')
SYMBOL_PATTERN = re.compile(r'[A-Z0-9.-]{1,12}\Z')
LIMITATIONS = [
    'Source, license and corporate-action completeness are declarations, not independently verified facts.',
    'No historical profitability, calibrated execution costs or broker readiness established.',
    'Hashes detect accidental changes, not deliberate rewriting of all provenance declarations.',
]


def _read(path, limit=None):
    if limit is None:
        limit = MAX_MEMBER
    try:
        with Path(path).open('rb') as handle:
            content = handle.read(limit + 1)
    except OSError as error:
        raise InputError(f'cannot read input: {error}') from error
    if len(content) > limit:
        raise InputError('input exceeds size limit')
    return content


def _json(content):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'document.json'
        path.write_bytes(content)
        return read_json_document(path)[0]


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise InputError(f'{name}: nonempty bounded text required')


def _metadata(raw, *, allow_any_symbol=False):
    strict_keys(raw, METADATA_KEYS, 'intake metadata')
    if type(raw['schema_version']) is not int or raw['schema_version'] != 1:
        raise InputError('unsupported intake metadata version')
    symbol = raw['symbol']
    valid_symbol = (isinstance(symbol, str) and bool(SYMBOL_PATTERN.fullmatch(symbol))) if allow_any_symbol else symbol == 'SPY'
    if not valid_symbol or raw['currency'] != 'USD' or raw['kind'] not in ('synthetic', 'historical'):
        raise InputError('unsupported instrument/currency/kind')
    if (raw['price_policy'] != 'raw_unadjusted'
            or raw['corporate_actions'] != 'complete_dividends_no_splits'
            or raw['splits_in_interval'] is not False):
        raise InputError('raw prices, complete dividends and no splits required')
    _text(raw['review_note'], 'review_note')
    strict_keys(raw['sources'], INPUTS[:3], 'sources')
    instants = []
    for name, source in raw['sources'].items():
        strict_keys(source, ('name', 'reference', 'license_reference', 'retrieved_at'), name)
        for field in ('name', 'reference', 'license_reference'):
            _text(source[field], f'{name}.{field}')
        value = source['retrieved_at']
        try:
            instant = datetime.fromisoformat(value)
        except (TypeError, ValueError) as error:
            raise InputError('source retrieval date must be UTC') from error
        if not isinstance(value, str) or 'T' not in value or instant.utcoffset() != timedelta(0):
            raise InputError('source retrieval date must be UTC')
        instants.append(instant)
    return max(instants).isoformat()


def _rows(content, header, name):
    try:
        reader = csv.reader(io.StringIO(content.decode('utf-8')), strict=True)
        if tuple(next(reader, ())) != header:
            raise InputError(f'{name}: incorrect CSV header')
        rows = list(reader)
        if any(len(row) != len(header) for row in rows):
            raise InputError(f'{name}: incorrect CSV field count')
        return rows
    except (csv.Error, UnicodeError) as error:
        raise InputError(f'{name}: invalid UTF-8 CSV') from error


def _dataset(members, *, allow_any_symbol=False):
    audit = _json(members['intake.json'])
    strict_keys(audit, ('schema_version', 'metadata', 'input_sha256', 'limitations'), 'intake audit')
    if type(audit['schema_version']) is not int or audit['schema_version'] != 1:
        raise InputError('unsupported audit version')
    _metadata(audit['metadata'], allow_any_symbol=allow_any_symbol)
    strict_keys(audit['input_sha256'], INPUTS, 'input hashes')
    for value in audit['input_sha256'].values():
        if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
            raise InputError('invalid input hash')
    if audit['limitations'] != LIMITATIONS:
        raise InputError('missing intake limitations')
    with tempfile.TemporaryDirectory() as folder:
        csv_path, manifest_path = [Path(folder) / name for name in MEMBERS[:2]]
        csv_path.write_bytes(members['dataset.csv'])
        manifest_path.write_bytes(members['manifest.json'])
        dataset = load_dataset(csv_path, manifest_path, allow_any_symbol=allow_any_symbol)
    metadata = audit['metadata']
    if (dataset.manifest['source'] != 'Offline intake v1: ' + canonical_json(audit)
            or dataset.manifest['kind'] != metadata['kind']
            or dataset.manifest['retrieved_at'] != _metadata(metadata, allow_any_symbol=allow_any_symbol)
            or dataset.manifest['calendar_source'] != metadata['sources']['calendar']['reference']):
        raise InputError('intake audit does not match bound manifest')
    return dataset


def _publish(destination, content):
    destination = Path(destination)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.intake-', delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            durable_sync(handle.fileno())
        os.link(temporary, destination)
    except OSError as error:
        raise InputError(f'cannot publish bundle: {error}') from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _build_members(prices, distributions, calendar, metadata, *, allow_any_symbol=False):
    contents = {name: _read(path) for name, path in zip(INPUTS, (prices, distributions, calendar, metadata))}
    raw = _json(contents['metadata'])
    retrieved_at = _metadata(raw, allow_any_symbol=allow_any_symbol)
    price_rows = _rows(contents['prices'], COLUMNS[:6], 'prices')
    calendar_rows = _rows(contents['calendar'], ('session',), 'calendar')
    sessions = [row[0] for row in calendar_rows]
    session_set = set(sessions)
    dividends = {}
    for ex_date, amount, pay_date in _rows(contents['distributions'], ('ex_date', 'amount', 'pay_date'), 'distributions'):
        ex = iso_date(ex_date, 'ex date')
        pay = iso_date(pay_date, 'pay date')
        decimal_value(amount, 'distribution amount', positive=True)
        if ex_date not in session_set or ex_date in dividends or pay <= ex:
            raise InputError('duplicate/out-of-interval distribution or invalid pay date')
        dividends[ex_date] = (amount, pay_date)
    normalized = io.StringIO(newline='')
    writer = csv.writer(normalized, lineterminator='\n')
    writer.writerow(COLUMNS)
    for row in price_rows:
        writer.writerow([*row, *dividends.get(row[0], ('0', ''))])
    csv_bytes = normalized.getvalue().encode('utf-8')
    audit = {'schema_version': 1, 'metadata': raw,
             'input_sha256': {name: hashlib.sha256(value).hexdigest() for name, value in contents.items()},
             'limitations': LIMITATIONS}
    manifest = {'schema_version': 1, 'symbol': raw['symbol'], 'currency': raw['currency'],
                'kind': raw['kind'], 'source': 'Offline intake v1: ' + canonical_json(audit),
                'retrieved_at': retrieved_at, 'price_policy': raw['price_policy'],
                'corporate_actions': raw['corporate_actions'], 'splits_in_interval': False,
                'sha256': hashlib.sha256(csv_bytes).hexdigest(),
                'calendar_source': raw['sources']['calendar']['reference'], 'expected_sessions': sessions}
    members = {'dataset.csv': csv_bytes, 'manifest.json': canonical_json(manifest).encode(),
               'intake.json': canonical_json(audit).encode()}
    if any(len(value) > MAX_MEMBER for value in members.values()):
        raise InputError('normalized member exceeds size limit')
    dataset = _dataset(members, allow_any_symbol=allow_any_symbol)
    return members, dataset


def prepare_bundle(prices, distributions, calendar, metadata, destination, *, allow_any_symbol=False):
    destination = Path(destination)
    if os.path.lexists(destination) or not destination.parent.is_dir():
        raise InputError('bundle exists or output parent missing')
    members, _ = _build_members(prices, distributions, calendar, metadata, allow_any_symbol=allow_any_symbol)
    output = io.BytesIO()
    with ZipFile(output, 'w', compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for name, content in sorted(members.items()):
            info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content, compresslevel=9)
    _publish(destination, output.getvalue())


def read_bundle(path, *, allow_any_symbol=False):
    content = _read(path, 3 * MAX_MEMBER + 1024 * 1024)
    try:
        with ZipFile(io.BytesIO(content)) as archive:
            names = archive.namelist()
            if len(names) != len(MEMBERS) or set(names) != set(MEMBERS):
                raise InputError('bundle requires exactly three unique fixed members')
            members = {}
            for name in MEMBERS:
                info = archive.getinfo(name)
                if info.compress_type not in (ZIP_DEFLATED, ZIP_STORED) or info.flag_bits & 1:
                    raise InputError('unsupported compression or encrypted member')
                if info.file_size > MAX_MEMBER:
                    raise InputError('bundle member exceeds size limit')
                with archive.open(name) as handle:
                    members[name] = handle.read(MAX_MEMBER + 1)
                if len(members[name]) > MAX_MEMBER:
                    raise InputError('decompressed member exceeds size limit')
        return _dataset(members, allow_any_symbol=allow_any_symbol)
    except (BadZipFile, RuntimeError, NotImplementedError, OSError, EOFError,
            zlib.error, UnicodeError, ValueError) as error:
        if isinstance(error, InputError):
            raise
        raise InputError(f'invalid bundle: {error}') from error


def inspect_bundle(path, *, allow_any_symbol=False):
    dataset = read_bundle(path, allow_any_symbol=allow_any_symbol)
    return {'schema_version': 1, 'status': 'input_valid', 'independently_verified': False,
            'kind': dataset.manifest['kind'], 'symbol': dataset.manifest['symbol'],
            'sessions': len(dataset.bars), 'start': dataset.bars[0].session,
            'end': dataset.bars[-1].session,
            'distribution_events': sum(bar.dividend > 0 for bar in dataset.bars),
            'data_sha256': dataset.data_sha256, 'manifest_sha256': dataset.manifest_sha256,
            'provenance': dataset.manifest, 'limitations': LIMITATIONS}


def prepare_universe_bundle(input_dirs, destination):
    """Build an aligned multi-asset .mqdata archive from per-symbol intake directories."""
    destination = Path(destination)
    if os.path.lexists(destination) or not destination.parent.is_dir():
        raise InputError('universe bundle exists or output parent missing')
    if not input_dirs:
        raise InputError('at least one symbol intake directory is required')
    all_members = {}
    symbols = []
    expected_sessions = None
    kinds = set()
    for folder in input_dirs:
        folder = Path(folder)
        members, dataset = _build_members(
            folder / 'prices.csv', folder / 'distributions.csv',
            folder / 'calendar.csv', folder / 'metadata.json',
            allow_any_symbol=True,
        )
        sym = dataset.manifest['symbol']
        if sym in symbols:
            raise InputError(f'duplicate symbol in universe bundle: {sym}')
        sessions = tuple(bar.session for bar in dataset.bars)
        if expected_sessions is None:
            expected_sessions = sessions
        elif sessions != expected_sessions:
            raise InputError(f'calendar sessions for {sym} do not match universe calendar')
        kinds.add(dataset.manifest['kind'])
        if len(kinds) > 1:
            raise InputError('universe bundle cannot mix synthetic and historical provenance')
        symbols.append(sym)
        for name, content in members.items():
            all_members[f'{sym}/{name}'] = content
    universe_meta = {
        'schema_version': 1,
        'kind': next(iter(kinds)),
        'symbols': sorted(symbols),
        'session_count': len(expected_sessions),
        'start': expected_sessions[0].isoformat(),
        'end': expected_sessions[-1].isoformat(),
        'symbol_digests': {
            sym: hashlib.sha256(all_members[f'{sym}/dataset.csv']).hexdigest()
            for sym in sorted(symbols)
        },
        'limitations': LIMITATIONS,
    }
    all_members['universe.json'] = canonical_json(universe_meta).encode('utf-8')
    output = io.BytesIO()
    with ZipFile(output, 'w', compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for name, content in sorted(all_members.items()):
            info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content, compresslevel=9)
    _publish(destination, output.getvalue())


def read_universe_bundle(path):
    """Read and strictly validate a multi-asset .mqdata archive."""
    content = _read(path, 16 * MAX_MEMBER)
    try:
        with ZipFile(io.BytesIO(content)) as archive:
            names = archive.namelist()
            if len(set(names)) != len(names) or 'universe.json' not in names:
                raise InputError('universe bundle missing universe.json or contains duplicates')
            def read_member(name):
                info = archive.getinfo(name)
                if info.compress_type not in (ZIP_DEFLATED, ZIP_STORED) or info.flag_bits & 1:
                    raise InputError('unsupported compression or encrypted member')
                if info.file_size > MAX_MEMBER:
                    raise InputError('universe member exceeds size limit')
                with archive.open(name) as handle:
                    data = handle.read(MAX_MEMBER + 1)
                if len(data) > MAX_MEMBER:
                    raise InputError('decompressed member exceeds size limit')
                return data
            meta = _json(read_member('universe.json'))
            strict_keys(meta, ('schema_version', 'kind', 'symbols', 'session_count', 'start',
                               'end', 'symbol_digests', 'limitations'), 'universe metadata')
            symbols = meta['symbols']
            if not isinstance(symbols, list) or not symbols or symbols != sorted(set(symbols)):
                raise InputError('invalid universe symbol list')
            expected_names = {'universe.json'}
            for sym in symbols:
                if not isinstance(sym, str) or not SYMBOL_PATTERN.fullmatch(sym):
                    raise InputError('invalid universe symbol')
                for member in MEMBERS:
                    expected_names.add(f'{sym}/{member}')
            if set(names) != expected_names:
                raise InputError('universe archive contains unexpected or missing members')
            datasets = {}
            sessions_ref = None
            for sym in symbols:
                members = {member: read_member(f'{sym}/{member}') for member in MEMBERS}
                dataset = _dataset(members, allow_any_symbol=True)
                if dataset.manifest['symbol'] != sym or dataset.manifest['kind'] != meta['kind']:
                    raise InputError(f'universe member symbol/kind mismatch for {sym}')
                if dataset.data_sha256 != meta['symbol_digests'].get(sym):
                    raise InputError(f'universe dataset digest mismatch for {sym}')
                sessions = tuple(bar.session for bar in dataset.bars)
                if sessions_ref is None:
                    sessions_ref = sessions
                elif sessions != sessions_ref:
                    raise InputError(f'universe calendar mismatch for {sym}')
                datasets[sym] = dataset
            if (len(sessions_ref) != meta['session_count']
                    or sessions_ref[0].isoformat() != meta['start']
                    or sessions_ref[-1].isoformat() != meta['end']):
                raise InputError('universe date summary mismatch')
            return {'metadata': meta, 'datasets': datasets, 'sessions': sessions_ref}
    except (BadZipFile, RuntimeError, NotImplementedError, OSError, EOFError,
            zlib.error, UnicodeError, ValueError) as error:
        if isinstance(error, InputError):
            raise
        raise InputError(f'invalid universe bundle: {error}') from error
