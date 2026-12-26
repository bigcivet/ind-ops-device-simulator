#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

SIM_HOST="${SIM_HOST:-127.0.0.1}"
SIM_PORT="${SIM_PORT:-8090}"
SIM_STATE_FILE="${SIM_STATE_FILE:-data/device_simulator_fleet.json}"

VENV_DIR="$REPO_ROOT/.venv"
VENV_PYTHON="$VENV_DIR/bin/python"

if [ ! -x "$VENV_PYTHON" ]; then
  echo "[ind-ops-sim] Creating virtual environment in .venv..."
  python3 -m venv "$VENV_DIR"
  "$VENV_PYTHON" -m pip install --upgrade pip
  "$VENV_PYTHON" -m pip install -e .
fi

echo "[ind-ops-sim] Starting Industrial Device Simulator Studio at http://${SIM_HOST}:${SIM_PORT}"
exec "$VENV_PYTHON" -m device_simulator --host "$SIM_HOST" --port "$SIM_PORT" --state-file "$SIM_STATE_FILE" "$@"
