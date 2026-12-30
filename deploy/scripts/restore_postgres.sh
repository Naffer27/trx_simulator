#!/bin/bash
# The old in-place restore has been retired. Never accept a dump, credentials or a target.
set -euo pipefail
if [[ $# != 1 || "$1" != "--exercise" ]]; then
  echo 'Restauración directa deshabilitada. Consulte deploy/RECOVERY.md. Solo se admite --exercise con datos ficticios.' >&2
  exit 2
fi
cd -P -- "$(dirname -- "$0")"
exec /usr/bin/python3 -IB ./disaster_lab.py exercise
