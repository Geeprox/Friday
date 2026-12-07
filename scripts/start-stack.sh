#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export FRIDAY_CONFIG="${FRIDAY_CONFIG:-$PWD/friday.home.json}"
if [ ! -f "$FRIDAY_CONFIG" ]; then
  echo 'Copy friday.live.example.json to friday.home.json and configure your home first.' >&2
  exit 1
fi
if [ -x .venv/bin/python ]; then
  exec .venv/bin/python -m friday.stack
fi
exec ./scripts/start-legacy.sh
