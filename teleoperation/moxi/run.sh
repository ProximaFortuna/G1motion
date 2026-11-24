#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

: "${MOXI_SDK_ROOT:?Set MOXI_SDK_ROOT to the MOXI Receiver SDK directory}"

if [[ ! -d "$MOXI_SDK_ROOT/moxi_bridge" ]]; then
    echo "ERROR: MOXI SDK package not found in $MOXI_SDK_ROOT" >&2
    exit 1
fi

export PYTHONPATH="$MOXI_SDK_ROOT${PYTHONPATH:+:$PYTHONPATH}"

exec /usr/bin/python3 "$SCRIPT_DIR/moxi_to_sonic.py" "$@"
