"""Deterministic report publishing and source identity."""

import hashlib
from importlib.resources import files
import os
from pathlib import Path
import tempfile

from .serde import InputError, durable_sync


def source_identity(*, package):
    root = files(package)
    digest = hashlib.sha256()
    for path in sorted((path for path in root.iterdir() if path.is_file() and path.name.endswith('.py')),key=lambda path:path.name):
        digest.update(path.name.encode('utf-8') + b'\0' + path.read_bytes() + b'\0')
    return {'version': '1', 'source_sha256': digest.hexdigest()}


def publish_report(destination, content):
    """Publish a fully written same-filesystem file without replacing any target."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n',
                                         dir=destination.parent, prefix='.research-',
                                         delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            durable_sync(handle.fileno())
        # A hard link atomically creates the target and fails if any target exists.
        os.link(temporary, destination)
    except OSError as error:
        raise InputError(f'cannot publish output (existing file or storage error): {error}') from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
