"""Strict boundaries and deterministic, bounded decimal arithmetic."""

import os

try:
    import fcntl
except ImportError:  # Non-POSIX hosts; the control journal already requires POSIX.
    fcntl = None

from quant_core.serde import (  # noqa: F401
    InputError,
    _pairs,
    canonical_json,
    decimal_value,
    fixed_decimal,
    iso_date,
    publish_report,
    read_json,
    read_json_document,
    source_identity,
    strict_keys,
    whole,
)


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
