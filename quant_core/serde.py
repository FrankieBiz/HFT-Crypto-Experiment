"""Strict boundaries, deterministic serialization, atomic output, and bounded Decimal arithmetic."""

from datetime import date, datetime, timedelta
from decimal import (Context, Decimal, DivisionByZero, InvalidOperation, Overflow,
                     ROUND_HALF_EVEN, localcontext)
from functools import wraps
import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path
import tempfile

try:
    import fcntl
except ImportError:  # Non-POSIX hosts; the control journal and locks require POSIX.
    fcntl = None


class InputError(ValueError):
    """A supplied dataset, configuration, state, or output destination is invalid."""


def durable_sync(descriptor):
    """Flush a file descriptor to stable storage, not just to the drive cache."""
    full = getattr(fcntl, 'F_FULLFSYNC', None) if fcntl is not None else None
    if full is not None:
        try:
            fcntl.fcntl(descriptor, full)
            return
        except OSError:
            pass
    os.fsync(descriptor)


def strict_keys(raw, keys, name):
    if not isinstance(raw, dict) or set(raw) != set(keys):
        raise InputError(f'{name}: missing or unknown fields')


def decimal_value(value, name, *, positive=False, signed=False, max_exponent=-12, max_digits=28):
    if not isinstance(value, str) or len(value) > 64 or value.strip() != value:
        raise InputError(f'{name}: expected a decimal string')
    try:
        number = Decimal(value)
    except InvalidOperation as error:
        raise InputError(f'{name}: invalid decimal') from error
    if not number.is_finite() or number.copy_abs() > Decimal('1e18') or (not signed and number < 0):
        raise InputError(f'{name}: nonfinite, negative or out of range')
    if number != 0 and number.copy_abs() < Decimal('1e-12'):
        raise InputError(f'{name}: magnitude below supported precision')
    if len(number.as_tuple().digits) > max_digits or number.as_tuple().exponent < max_exponent:
        raise InputError(f'{name}: unsupported decimal precision')
    if positive and number == 0:
        raise InputError(f'{name}: must be positive')
    return number


def whole(value, name, *, minimum=1, maximum=10**12):
    if type(value) is not int or not minimum <= value <= maximum:
        raise InputError(f'{name}: expected a bounded whole number >= {minimum}')
    return value


def iso_date(value, name):
    if not isinstance(value, str):
        raise InputError(f'{name}: expected ISO date')
    try:
        result = date.fromisoformat(value)
    except ValueError as error:
        raise InputError(f'{name}: invalid ISO date') from error
    if result.isoformat() != value:
        raise InputError(f'{name}: expected YYYY-MM-DD')
    return result


def utc_timestamp(value, name):
    """Parse an explicit UTC ISO-8601 timestamp."""
    if not isinstance(value, str) or len(value) > 64 or 'T' not in value:
        raise InputError(f'{name}: explicit UTC timestamp required')
    try:
        instant = datetime.fromisoformat(value)
    except ValueError as error:
        raise InputError(f'{name}: explicit UTC timestamp required') from error
    if instant.utcoffset() != timedelta(0):
        raise InputError(f'{name}: explicit UTC timestamp required')
    return instant


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InputError(f'duplicate JSON key: {key}')
        result[key] = value
    return result


def read_json_document(path, *, max_bytes=32 * 1024 * 1024):
    """Return the parsed object and exactly the bytes consumed, read once."""
    try:
        with Path(path).open('rb') as handle:
            content = handle.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise InputError(f'JSON document exceeds {max_bytes} byte limit: {path}')
        def reject(constant):
            raise InputError(f'nonfinite JSON constant: {constant}')
        return json.loads(content.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=reject), content
    except (OSError, UnicodeError, ValueError, RecursionError) as error:
        if isinstance(error, InputError):
            raise
        raise InputError(f'cannot read JSON: {path}: {error}') from error


def read_json(path, *, max_bytes=32 * 1024 * 1024):
    return read_json_document(path, max_bytes=max_bytes)[0]


def canonical_json(value):
    def encode(item):
        if isinstance(item, Decimal):
            return format(item, 'f')
        if isinstance(item, date):
            return item.isoformat()
        raise TypeError(f'unsupported report type: {type(item)}')
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=True,
                      allow_nan=False, default=encode) + '\n'


def sha256_bytes(content):
    return hashlib.sha256(content).hexdigest()


def sha256_file(path, *, chunk_size=1024 * 1024):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def fixed_decimal(function):
    """Prevent callers' ambient Decimal precision/rounding changing a replay."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        context = Context(prec=28, rounding=ROUND_HALF_EVEN, Emin=-999999,
                          Emax=999999, capitals=1, clamp=0,
                          traps=[InvalidOperation, DivisionByZero, Overflow])
        with localcontext(context):
            return function(*args, **kwargs)
    return wrapped


def publish_report(destination, content):
    """Publish a fully written same-filesystem file without replacing any target."""
    destination = Path(destination)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n',
                                         dir=destination.parent, prefix='.research-',
                                         delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            durable_sync(handle.fileno())
        os.link(temporary, destination)
    except OSError as error:
        raise InputError(f'cannot publish output (existing file or storage error): {error}') from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def atomic_replace(destination, content, *, mode=0o600):
    """Atomically write bytes or UTF-8 text and sync file + parent directory."""
    destination = Path(destination)
    data = content.encode('utf-8') if isinstance(content, str) else content
    temporary = None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.atomic-', delete=False) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            durable_sync(handle.fileno())
        os.replace(temporary, destination)
        directory = os.open(destination.parent, os.O_RDONLY)
        try:
            durable_sync(directory)
        finally:
            os.close(directory)
    except OSError as error:
        raise InputError(f'storage error: {error}') from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def source_identity(folder=None, *, package='quant_research', version='0.1.0'):
    root = folder or files(package)
    digest = hashlib.sha256()
    for path in sorted((item for item in root.iterdir() if item.is_file() and item.name.endswith('.py')),
                       key=lambda item: item.name):
        digest.update(path.name.encode('utf-8') + b'\0' + path.read_bytes() + b'\0')
    return {'version': version, 'source_sha256': digest.hexdigest()}
