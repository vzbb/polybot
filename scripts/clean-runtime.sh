#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [[ "${1:-}" != "--yes" ]]; then
  echo "This removes local runtime state only. Re-run with --yes to continue." >&2
  exit 2
fi

rm -rf logs sessions signals_out trade_commands data .dashboard_state.json .bot_pid
mkdir -p logs sessions signals_out trade_commands data
echo "Runtime state cleared."
