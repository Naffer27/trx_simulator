#!/bin/bash
# Install the loopback-only rehearsal. Run as root with the reviewed archive and its SHA-256.
set -euo pipefail
test "$EUID" = 0
archive=$1
digest=$2
commit=$3
[[ "$digest" =~ ^[a-f0-9]{64}$ && "$commit" =~ ^[a-f0-9]{40}$ ]]
base=/opt/money-pamm-pruebas
unit=money-pamm-pruebas.service
unitfile=/etc/systemd/system/$unit
state=/var/lib/money-pamm-pruebas
release=$base/releases/$commit
if [[ -e "$base" && ! -f "$base/.installed-by-pamm-trial" ]]; then
  echo 'La ruta de instalación ya pertenece a otra aplicación.' >&2; exit 1
fi
if [[ -e "$unitfile" ]] && ! head -1 "$unitfile" | grep -Fxq '# Money Broker isolated PAMM rehearsal'; then
  echo 'El nombre de servicio ya está ocupado.' >&2; exit 1
fi
if [[ ! -e "$unitfile" ]] && { [[ -e "$state" ]] || ss -H -ltn 'sport = :18765' | grep -q .; }; then
  echo 'La base de pruebas o el puerto 18765 ya están ocupados.' >&2; exit 1
fi
install -d -m 0755 "$base" "$base/releases"
touch "$base/.installed-by-pamm-trial"
exec 9>"$base/install.lock"
flock -n 9 || { echo 'Otra instalación del ensayo está en curso.' >&2; exit 1; }
if [[ -f "$unitfile" && -f "$release/READY" ]] && grep -Fxq "WorkingDirectory=$release/app" "$unitfile"; then
  systemctl enable --now "$unit"; exit 0
fi
if [[ -f "$unitfile" ]]; then
  echo 'Hay otra versión del ensayo instalada. Se requiere actualizarla conservando su historial.' >&2; exit 1
fi
tmp=$(mktemp -d "$base/.install.XXXXXXXX")
chmod 0755 "$tmp"
trap 'rm -rf -- "$tmp"' EXIT
install -m 0600 "$archive" "$tmp/code.tgz"
printf '%s  %s\n' "$digest" "$tmp/code.tgz" | sha256sum -c -
mkdir "$tmp/app"
/usr/bin/python3 -I -B - "$tmp/code.tgz" "$tmp/app" <<'PY'
import sys, tarfile
from pathlib import PurePosixPath
with tarfile.open(sys.argv[1], "r:gz") as tar:
    for member in tar:
        path = PurePosixPath(member.name)
        if path.is_absolute() or ".." in path.parts or path.parts[0] not in {"pamm_wallet","simulator","market_data","trx_simulator"} or not (member.isfile() or member.isdir()):
            raise ValueError("Entrada inválida en el archivo del ensayo")
    tar.extractall(sys.argv[2],filter="data")
PY
# Copy installed third-party libraries into an independent environment. Do not invoke pip or write to the broker environment.
py=/usr/bin/python3
libs=$("$py" -I -c 'import sys; print("lib/python%d.%d/site-packages"%sys.version_info[:2])')
source_lib=/opt/trx_sim/venv/$libs
test -d "$source_lib/django"
test ! -e "$release"
mkdir -p "$release"
mv "$tmp/app" "$release/app"
prepare_release() {
  "$py" -m venv --without-pip "$release/venv" || return 1
  rsync -a --safe-links --exclude='__pycache__/' --exclude='*.pyc' "$source_lib/" "$release/venv/$libs/" || return 1
  chmod -R go-w "$release" || return 1
  chmod -R a+rX "$release" || return 1
  (cd "$release/app" && runuser -u nobody -- /usr/bin/env -i PATH=/usr/bin:/bin HOME=/tmp PYTHONDONTWRITEBYTECODE=1 DJANGO_SETTINGS_MODULE=pamm_wallet.settings "$release/venv/bin/python" -B -s -m django test pamm_wallet --noinput) || return 1
}
if ! prepare_release; then mv "$release" "$tmp/failed"; echo 'Fallaron las pruebas antes de instalar el servicio.' >&2; exit 1; fi
touch "$release/READY"
cat > "$tmp/unit" <<EOF
# Money Broker isolated PAMM rehearsal
[Unit]
Description=Money Broker - portal privado de pruebas PAMM
After=network.target
[Service]
Type=simple
DynamicUser=yes
StateDirectory=money-pamm-pruebas
StateDirectoryMode=0700
WorkingDirectory=$release/app
ExecStart=/usr/bin/env -i PATH=/usr/bin:/bin HOME=$state $release/venv/bin/python -B -s -m pamm_wallet.stage_server $state
UMask=0077
Restart=on-failure
RestartSec=4
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectHome=yes
ProtectSystem=strict
InaccessiblePaths=-/opt/trx_sim
IPAddressDeny=any
IPAddressAllow=localhost
RestrictAddressFamilies=AF_INET AF_UNIX
[Install]
WantedBy=multi-user.target
EOF
install -m 0644 "$tmp/unit" "$unitfile"
systemctl daemon-reload
systemctl enable --now "$unit"
for attempt in {1..30}; do
  if curl --noproxy '*' -fsS --max-time 2 http://127.0.0.1:18765/ingresar/ 2>/dev/null | grep -Fq 'Ingresar al PAMM local'; then
    systemctl is-active "$unit"; exit 0
  fi
  sleep 1
done
systemctl status "$unit" --no-pager -n 8
exit 1
