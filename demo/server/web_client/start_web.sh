#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

WEB_HOST="${FASTSIM_WEB_HOST:-127.0.0.1}"
WEB_PORT="${FASTSIM_WEB_PORT:-8090}"
PYTHON_COMMAND="${PYTHON_COMMAND:-python3}"

if ! command -v "${PYTHON_COMMAND}" >/dev/null 2>&1; then
  echo "Python executable '${PYTHON_COMMAND}' was not found." >&2
  exit 127
fi

echo "FastSim Web Client: http://${WEB_HOST}:${WEB_PORT}"

exec "${PYTHON_COMMAND}" -m http.server "${WEB_PORT}" \
  --bind "${WEB_HOST}" \
  --directory "${SCRIPT_DIR}/static"
