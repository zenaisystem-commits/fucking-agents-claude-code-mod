#!/bin/bash
set -euo pipefail
umask 077
ROOT="$(cd "$(dirname "$0")" && pwd)"
PYTHON="$(command -v python3 || true)"
if [ -z "$PYTHON" ] || ! "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3,8))'; then
    echo 'Python 3.8 oder neuer erforderlich.' >&2; exit 1
fi
"$PYTHON" "$ROOT/install.py" "$ROOT" "$PYTHON"
