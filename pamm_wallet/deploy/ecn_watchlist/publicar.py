"""Apply the reviewed ECN patch to the isolated PAMM service on this host."""
import fcntl
import hashlib
import http.client
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

BASE = Path.home() / '.local/state/money-pamm-ensayos'
HERE = Path(__file__).resolve().parent
FILES = {
    'panel-nativo-visual-dic11/release/runtime.py': ('eaaebc1c701bba6599a2afbdf6e1f84dfe475563bfd1618edce54972b530bb75', '5fcefb6f805e7ba543dfa278db049822886127325457dc4b8c6677a4e71618ea'),
    'pamm-cuatro/native-src/simulator/watchlist_consumer.py': ('4b82e9db1e2f9af4186c3e0f1091b1d7170498e1c557705da83301e461613593', '311d161497af00d9f7e1f0e3a6e017704c902644e271b7744d4c2f0b0cce72d5'),
}
HOST = 'charts.moneybrokersglobal.com'
ADAPTER = '/pamm/adelanto/oferta/00000000-0000-0000-0000-000000000000/mb-charts/nativo/adapter.js'
MARK = b"if(url.pathname !== window.location.pathname + 'ws/trading/' + account.id + '/')return;"

def digest(data):
    return hashlib.sha256(data).hexdigest()

def healthy():
    try:
        conn = http.client.HTTPConnection('127.0.0.1', 18987, timeout=3)
        try:
            conn.request('GET', ADAPTER, headers={'Host': HOST})
            res = conn.getresponse()
            js = res.read()
            if res.status != 200 or MARK not in js:
                return False
        finally:
            conn.close()
        with urlopen('https://' + HOST + ADAPTER, timeout=4) as res:
            return res.status == 200 and js == res.read()
    except OSError:
        return False

def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            os.fchmod(file.fileno(), path.stat().st_mode & 0o777)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)

def publish(check_only):
    before = {name: (BASE / name).read_bytes() for name in FILES}
    if all(digest(data) == FILES[name][1] for name, data in before.items()) and healthy():
        print('COTIZACIONES PAMM PUBLICADAS')
        return
    with tempfile.TemporaryDirectory(dir=HERE) as folder:
        for name, data in before.items():
            if digest(data) != FILES[name][0]:
                raise RuntimeError('Versión instalada distinta de la probada: ' + name)
            source = Path(folder) / name
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(data)
        subprocess.run(['patch', '-s', '-p1', '-i', str(HERE/'ecn_watchlist.patch')], cwd=folder, check=True)
        after = {name: (Path(folder)/name).read_bytes() for name in FILES}
        for name, data in after.items():
            if digest(data) != FILES[name][1]:
                raise RuntimeError('El candidato difiere de la prueba: ' + name)
            compile(data, name, 'exec')
    if check_only:
        print('La versión instalada y el parche coinciden con la copia probada.')
        return
    subprocess.run(['sudo', '-v'], check=True)
    restart = ['sudo', '-n', 'systemctl', 'restart', 'money-pamm-ecn.service']
    changed = []
    try:
        for name, data in after.items():
            if (BASE / name).read_bytes() != before[name]:
                raise RuntimeError('El archivo cambió durante la publicación: ' + name)
            atomic_write(BASE/name, data)
            changed.append(name)
        subprocess.run(restart, check=True)
        for _ in range(30):
            if healthy():
                print('COTIZACIONES PAMM PUBLICADAS')
                return
            time.sleep(1)
        raise RuntimeError('El panel público no confirmó la versión probada.')
    except BaseException:
        for name in changed:
            atomic_write(BASE/name, before[name])
        if changed:
            subprocess.run(restart, check=True)
        raise

if __name__ == '__main__':
    if sys.argv[1:] not in (['verificar'], ['publicar']):
        raise SystemExit('Indica verificar o publicar.')
    with (HERE/'release.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        publish(sys.argv[1] == 'verificar')
