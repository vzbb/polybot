#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

python3 -m py_compile src/polybot/*.py

if python3 -m pytest --version >/dev/null 2>&1; then
  python3 -m pytest
else
  echo "pytest is not installed; run: python3 -m pip install -e '.[dev]'" >&2
fi

git diff --check
