#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

SERVER_PID=""
WEB_PID=""

cleanup() {
  trap - EXIT INT TERM
  if [[ -n "${WEB_PID}" ]] && kill -0 "${WEB_PID}" 2>/dev/null; then
    kill "${WEB_PID}" 2>/dev/null || true
  fi
  if [[ -n "${SERVER_PID}" ]] && kill -0 "${SERVER_PID}" 2>/dev/null; then
    kill "${SERVER_PID}" 2>/dev/null || true
  fi
  wait "${WEB_PID}" "${SERVER_PID}" 2>/dev/null || true
}

trap cleanup EXIT INT TERM

"${SCRIPT_DIR}/start_server.sh" &
SERVER_PID=$!

"${SCRIPT_DIR}/start_web.sh" &
WEB_PID=$!

echo
echo "Open http://${FASTSIM_WEB_HOST:-127.0.0.1}:${FASTSIM_WEB_PORT:-8090}"
echo "The UI connects to http://${FASTSIM_SERVER_HOST:-127.0.0.1}:${FASTSIM_SERVER_PORT:-8010}"
echo "Press Ctrl+C to stop both processes."
echo

wait -n "${SERVER_PID}" "${WEB_PID}"
