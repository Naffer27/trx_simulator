#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ ! -f load_tests/isolated.py ] || [ -e .env ] || [ -e db.sqlite3 ]; then
  echo 'El laboratorio solo funciona con una copia limpia y separada de Money.' >&2
  exit 2
fi
exec python3 -B load_tests/isolated.py "$@"
