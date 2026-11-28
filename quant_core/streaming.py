"""Bounded streaming file readers to avoid materializing large event tapes in RAM."""

import csv
import hashlib
import json
from pathlib import Path

from .serde import InputError, _pairs

DEFAULT_MAX_LINE_BYTES = 1024 * 1024
DEFAULT_MAX_RECORDS = 5_000_000


def _bounded_lines(path, *, max_line_bytes=DEFAULT_MAX_LINE_BYTES, hasher=None):
    try:
        with Path(path).open('rb') as handle:
            while True:
                raw = handle.readline(max_line_bytes + 1)
                if not raw:
                    break
                if len(raw) > max_line_bytes:
                    raise InputError(f'line exceeds {max_line_bytes} byte limit in {path}')
                if hasher is not None:
                    hasher.update(raw)
                yield raw.decode('utf-8')
    except (OSError, UnicodeError) as error:
        raise InputError(f'cannot stream file {path}: {error}') from error


def stream_csv_rows(path, expected_header, *, max_line_bytes=DEFAULT_MAX_LINE_BYTES,
                    max_rows=DEFAULT_MAX_RECORDS, digest_out=None):
    """Yield validated CSV data rows lazily while optionally updating a SHA-256 hash."""
    hasher = hashlib.sha256() if digest_out is not None else None
    lines = _bounded_lines(path, max_line_bytes=max_line_bytes, hasher=hasher)
    reader = csv.reader(lines, strict=True)
    try:
        header = tuple(next(reader, ()))
        if header != tuple(expected_header):
            raise InputError('CSV header does not match schema')
        count = 0
        for row in reader:
            count += 1
            if count > max_rows:
                raise InputError(f'CSV row count exceeds limit ({max_rows})')
            if len(row) != len(expected_header):
                raise InputError('CSV row has wrong field count')
            yield row
    except csv.Error as error:
        raise InputError(f'invalid CSV: {error}') from error
    if digest_out is not None:
        digest_out['sha256'] = hasher.hexdigest()


def stream_jsonl_records(path, *, max_line_bytes=DEFAULT_MAX_LINE_BYTES,
                         max_records=DEFAULT_MAX_RECORDS, digest_out=None):
    """Yield parsed JSON objects from a newline-delimited stream with strict limits."""
    hasher = hashlib.sha256() if digest_out is not None else None
    def reject(constant):
        raise InputError(f'nonfinite JSON constant: {constant}')
    count = 0
    for line_no, text in enumerate(_bounded_lines(path, max_line_bytes=max_line_bytes, hasher=hasher), start=1):
        stripped = text.strip()
        if not stripped:
            continue
        count += 1
        if count > max_records:
            raise InputError(f'JSONL record count exceeds limit ({max_records})')
        try:
            record = json.loads(stripped, object_pairs_hook=_pairs, parse_constant=reject)
        except ValueError as error:
            raise InputError(f'invalid JSONL line {line_no}: {error}') from error
        if not isinstance(record, dict):
            raise InputError(f'JSONL line {line_no}: object required')
        yield record
    if digest_out is not None:
        digest_out['sha256'] = hasher.hexdigest()
