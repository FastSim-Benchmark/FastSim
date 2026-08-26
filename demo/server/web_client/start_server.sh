#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
FASTSIM_ROOT="$(cd -- "${SCRIPT_DIR}/../../.." && pwd)"

SERVER_HOST="${FASTSIM_SERVER_HOST:-127.0.0.1}"
SERVER_PORT="${FASTSIM_SERVER_PORT:-8010}"
WEB_HOST="${FASTSIM_WEB_HOST:-127.0.0.1}"
WEB_PORT="${FASTSIM_WEB_PORT:-8090}"
CONDA_ENV="${FASTSIM_CONDA_ENV:-fastsim-next-isaaclab3}"
OUTPUT_ROOT="${FASTSIM_OUTPUT_ROOT:-${SCRIPT_DIR}/output}"

mkdir -p -- "${OUTPUT_ROOT}"

if command -v fastsim-server >/dev/null 2>&1; then
  SERVER_COMMAND=(fastsim-server)
elif command -v conda >/dev/null 2>&1; then
  SERVER_COMMAND=(conda run --no-capture-output -n "${CONDA_ENV}" fastsim-server)
else
  echo "fastsim-server was not found. Activate '${CONDA_ENV}' first." >&2
  exit 127
fi

echo "FastSim Server: http://${SERVER_HOST}:${SERVER_PORT}"
echo "Allowed Web UI: http://${WEB_HOST}:${WEB_PORT}"
echo "Launch root: demos=${FASTSIM_ROOT}/demo"

exec "${SERVER_COMMAND[@]}" \
  --launch-root "demos=${FASTSIM_ROOT}/demo" \
  --output-root "${OUTPUT_ROOT}" \
  --planning-reads \
  --media-mode webrtc \
  --host "${SERVER_HOST}" \
  --port "${SERVER_PORT}" \
  --browser-origin "http://${WEB_HOST}:${WEB_PORT}"
