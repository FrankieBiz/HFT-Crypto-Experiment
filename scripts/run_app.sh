#!/usr/bin/env bash
# Start the local trading & research workbench; open the browser UI on loopback.
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON=${PYTHON:-python3}
if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo 'Python is missing. On Fedora run: sudo dnf install -y python3 git make' >&2
  exit 2
fi
if ! "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 2)'; then
  echo 'This app requires Python 3.11 or later.' >&2
  exit 2
fi
exec "$PYTHON" -m quant_app "$@"
