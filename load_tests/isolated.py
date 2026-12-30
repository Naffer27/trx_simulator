"""Disposable PostgreSQL database + private, non-listening Redis for MB44."""
import argparse
import fcntl
import stat
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SOCKET = Path('/tmp').resolve()
PG = ['-w', '-h', str(SOCKET), '-p', '5432']


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def options(args):
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument('--levels', default='10,25,50')
    p.add_argument('--hold', default=30, type=int)
    p.add_argument('--p95-ms', type=int, default=0)
    opts = p.parse_args(args)
    levels = [int(v) for v in opts.levels.split(',')]
    require(1 <= len(levels) <= 3 and sorted(set(levels)) == levels and
            1 <= min(levels) and max(levels) <= 50 and 1 <= opts.hold <= 1800
            and 0 <= opts.p95_ms <= 30000, 'Perfil fuera de límites')
    return levels, opts.hold, opts.p95_ms


def exercise(levels, hold, goal):
    """Only one drill per local PostgreSQL owner, across working copies."""
    require(os.getuid() != 0 and os.getenv("APP_ENV", "development") == "development"
            and not ROOT.is_relative_to("/opt"), "Entorno de prueba requerido")
    private = SOCKET / ("mb44-" + str(os.getuid()) + ".lock")
    fd = os.open(private, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR | os.O_CREAT, 0o600)
    try:
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid()
                and not st.st_mode & 0o077, "Bloqueo de pruebas sin protección")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return isolated(levels, hold, goal)
    finally:
        os.close(fd)


def isolated(levels, hold, goal):
    require(not sys.flags.optimize and os.getuid() != 0 and ROOT == Path.cwd() and
            not ROOT.is_relative_to('/opt') and not (ROOT/'.env').exists() and
            not (ROOT/'db.sqlite3').exists() and not (ROOT/'.git').exists() and
            os.getenv('APP_ENV', 'development') == 'development', 'Se necesita una copia de pruebas')
    require((SOCKET/'.s.PGSQL.5432').stat().st_uid == os.getuid(), 'PostgreSQL local de laboratorio requerido')
    name = 'test_mb44_' + secrets.token_hex(12)
    env = dict(PATH=os.environ['PATH'], LC_ALL='C', PYTHONDONTWRITEBYTECODE='1',
               PGCONNECT_TIMEOUT='4', PGAPPNAME='mb44_lab')
    def run(*args):
        return subprocess.check_output(args, text=True, stdin=subprocess.DEVNULL, env=env, timeout=45).strip()

    def query(sql):
        return run('psql', '-XqAt', *PG, '-d', 'postgres', '-v', 'ON_ERROR_STOP=1', '-c', sql)

    def oid():
        return query("SELECT oid FROM pg_database WHERE datname='" + name + "'")

    with tempfile.TemporaryDirectory(dir=SOCKET, prefix='mb44lab_') as tmp:
        work = Path(tmp)
        sock = work/'private.sock'
        env.update(HOME=tmp, TMPDIR=tmp)
        require(query("SELECT inet_server_addr() IS NULL AND current_setting('server_version_num')::int "
                      "BETWEEN 160000 AND 169999") == 't' and not oid(), 'Servidor de pruebas incorrecto')
        capacity = query("SELECT current_setting('max_connections')::int - "
                         "current_setting('superuser_reserved_connections')::int - "
                         "count(*) FROM pg_stat_activity WHERE backend_type='client backend'")
        require(int(capacity) >= max(levels) + 10, 'Faltan conexiones locales libres para la prueba')
        server = subprocess.Popen(['redis-server','--port','0','--unixsocket',str(sock),
            '--unixsocketperm','700','--dir',tmp,'--save','','--appendonly','no','--daemonize','no'],
            env=env, cwd=tmp, stdout=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if sock.is_socket():
                    break
                time.sleep(.05)
            require(sock.is_socket() and server.poll() is None, 'Redis privado no disponible')
            run('createdb', *PG, '--maintenance-db=postgres', '-T', 'template0', name)
            created = oid()
            try:
                require(created.isdigit(), 'Base temporal no identificada')
                # Only pass the installed Django package path, never deployment env vars.
                import django
                lab = dict(env, APP_ENV='development', DEBUG='True', DJANGO_SECRET_KEY=secrets.token_urlsafe(50),
                           PYTHONPATH=os.pathsep.join([str(ROOT/'load_tests'), str(ROOT), str(Path(django.__file__).resolve().parents[1])]),
                           DJANGO_SETTINGS_MODULE='settings44', LAB_DB=name, LAB_OID=created,
                           LAB_LEVELS=json.dumps(levels), LAB_HOLD=str(hold), LAB_GOAL=str(goal),
                           SOCKET_LAB=str(sock), STAFF_ACCESS_ENFORCED='1')
                subprocess.run([sys.executable, '-B', ROOT/'load_tests'/'scenario.py'], env=lab, check=True,
                               timeout=hold+360, stdin=subprocess.DEVNULL)
                data = (work/'measurements.json').read_bytes()
            finally:
                require(created.isdigit() and oid()==created, 'Base temporal distinta, no se retira')
                run('dropdb', *PG, '--maintenance-db=postgres', name)
                require(not oid(), 'No se confirmó la retirada')
        finally:
            if server.poll() is None:
                server.terminate()
            server.wait(timeout=10)
    report = ROOT/'load_tests'/('result-'+hashlib.sha256(data).hexdigest()[:16]+'.json')
    with report.open('xb') as f:
        f.write(data)
    print('Ensayo completado. Base temporal y Redis retirados.', report.name)


if __name__ == '__main__':
    os.umask(0o077)
    exercise(*options(sys.argv[1:]))
