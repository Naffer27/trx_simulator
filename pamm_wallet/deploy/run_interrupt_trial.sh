#!/bin/bash
# Run only the rehearsal worker, with the same private state and identity as the test portal.
set -euo pipefail
umask 077
unit=money-pamm-pruebas.service
state=money-pamm-pruebas
app=$(systemctl show "$unit" -p WorkingDirectory --value)
[[ "$app" =~ ^/opt/money-pamm-pruebas/releases/[0-9a-f]{40}/app$ ]]
systemctl is-active --quiet "$unit"
test "$(systemctl show "$unit" -p StateDirectory --value)" = "$state"
test "$(systemctl show "$unit" -p User --value)" = "$state"

worker=$(dirname -- "$0")/interrupt_close.py
reports="${XDG_STATE_HOME:-$HOME/.local/state}/money-pamm-ensayos"
mkdir -p "$reports"
log=$(mktemp "$reports/cierre-XXXXXXXX.log")
printf 'Informe privado del ensayo: %s\n' "$log"
sudo -v
sudo -n systemd-run --quiet --wait --pipe --collect \
    --description="Ensayo de interrupción del cierre PAMM" \
    --property="User=$state" --property=DynamicUser=yes \
    --property="StateDirectory=$state" --property=StateDirectoryMode=0700 \
    --property=ProtectSystem=strict --property=ProtectHome=yes \
    --property=PrivateTmp=yes --property=PrivateDevices=yes --property=NoNewPrivileges=yes \
    --property=IPAddressDeny=any --property=RestrictAddressFamilies=AF_UNIX \
    --property=InaccessiblePaths=-/opt/trx_sim --property=UMask=0077 \
    --working-directory="$app" \
    /usr/bin/env -i PATH=/usr/bin:/bin HOME="/var/lib/$state" PYTHONUNBUFFERED=1 \
    "${app%/app}/venv/bin/python" -B -s - "$@" --state "/var/lib/$state" \
    < "$worker" | tee "$log"
