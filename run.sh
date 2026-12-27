#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x ".venv/bin/python" ]; then
  echo "[*] Creating isolated .venv with uv..."
  uv sync
fi

exec ".venv/bin/python" -m cadence_gateway "$@"
