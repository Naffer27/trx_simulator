#!/usr/bin/env bash
# Prepare a private, immutable input for a selective release. Never update live in place.
set -euo pipefail
umask 077
here="$(cd -- "$(dirname -- "$0")" && pwd -P)"
python_bin="${MONEY_PYTHON:-/opt/trx_sim/venv-security-a9243aa/bin/python}"
case "${1:-}" in
  build|verify) exec "$python_bin" -B "$here/production.py" "$@" ;;
  *) echo "Usage: bash deploy/scripts/deploy.sh {build NEW_DIRECTORY|verify DIRECTORY} [--runtime]" >&2; exit 64 ;;
esac
