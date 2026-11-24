#!/usr/bin/env bash

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

cd "$ROOT"

unset PYTHONPATH
unset PYTHONHOME

export ROBOTS_CONFIG="${ROBOTS_CONFIG:-$ROOT/robots.local.yaml}"

if [[ ! -f "$ROBOTS_CONFIG" ]]; then
    echo "Missing configuration: $ROBOTS_CONFIG" >&2
    exit 1
fi

exec "$ROOT/.venv/bin/python" -m uvicorn \
    app.main:app \
    --host 127.0.0.1 \
    --port 8080
