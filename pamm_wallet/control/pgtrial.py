"""Only a database made in this process, on an isolated local Unix socket."""
import os
import pwd
import secrets
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from subprocess import DEVNULL, run

_active = None


def _identity(cursor):
    cursor.execute("""SELECT current_database(), oid, current_user, inet_server_addr() IS NULL
                      FROM pg_database WHERE datname=current_database()
                      AND datdba=(SELECT oid FROM pg_roles WHERE rolname=current_user)""")
    return cursor.fetchone()


def require_trial(connection):
    from django.core.exceptions import PermissionDenied
    from django.conf import settings
    denied = PermissionDenied("Se requiere la base temporal creada por este ensayo.")
    if (_active is None or os.environ.get('DJANGO_SETTINGS_MODULE') != 'pamm_wallet.settings'
            or settings.APP_ENV != 'development' or settings.PAMM_ENABLED
            or connection.vendor != 'postgresql' or connection.alias != 'default'):
        raise denied
    socket, name, owner, oid, directory = _active
    cfg = connection.settings_dict
    if (cfg['HOST'], cfg['NAME'], cfg['USER'], settings.PAMM_LOCAL_DATABASE_DIR) != (
            socket, name, owner, directory):
        raise denied
    with connection.cursor() as cursor:
        if _identity(cursor) != (name, oid, owner, True):
            raise denied


@contextmanager
def cluster():
    """Linux runs its own temporary instance. macOS can reuse a local developer socket."""
    if sys.argv[1:] == ['--mac-local'] and sys.platform == 'darwin':
        yield '/tmp'
        return
    if sys.argv[1:]:
        raise SystemExit("Uso · python -m pamm_wallet.control.postgres [--mac-local]")
    with tempfile.TemporaryDirectory(dir='/tmp', prefix='mb-pg-') as d:
        base = Path(d)
        data = str(base / 'db')
        run(['initdb', '-D', data, '--no-locale', '--encoding=UTF8',
             '--auth-host=reject', '--auth-local=trust'], check=True, stdout=DEVNULL)
        ctl = ['pg_ctl', '-D', data, '-w']
        run(ctl + ['-l', str(base/'log'), '-o',
                   f"-k {d} -c listen_addresses='' -c unix_socket_permissions=0700", 'start'],
            check=True, stdout=DEVNULL)
        try:
            yield d
        finally:
            run(ctl + ['-m', 'fast', 'stop'], check=True, stdout=DEVNULL)


@contextmanager
def temporary_database(socket):
    import psycopg2
    from psycopg2 import sql
    global _active
    user = pwd.getpwuid(os.getuid()).pw_name
    name = 'mb_pamm_trial_' + secrets.token_hex(16)
    server = psycopg2.connect(dbname='postgres', host=socket, port=5432, user=user, connect_timeout=4)
    try:
        server.autocommit = True
        with server.cursor() as cur:
            cur.execute("SELECT inet_server_addr() IS NULL, current_user, current_setting('server_version')")
            local, role, version = cur.fetchone()
            if not local or role != user or _active is not None:
                raise RuntimeError('Socket o propietario incorrecto.')
            print('PostgreSQL', version, '· ensayo local sin cuentas del bróker', flush=True)
            ref = sql.Identifier(name)
            cur.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(ref))
            def identity():
                cur.execute("""SELECT oid FROM pg_database WHERE datname=%s
                               AND datdba=(SELECT oid FROM pg_roles WHERE rolname=current_user)""", [name])
                return cur.fetchone()
            owned = identity()
            if not owned:
                raise RuntimeError('No se reconoció la base temporal.')
            try:
                from django.conf import settings
                from django.db import connections
                _active = (socket, name, user, owned[0], settings.PAMM_LOCAL_DATABASE_DIR)
                yield dict(ENGINE='django.db.backends.postgresql', NAME=name, USER=user, HOST=socket,
                           PORT=5432, TEST={'NAME': name}, OPTIONS={'connect_timeout': 5})
            finally:
                _active = None
                connections.close_all()
                if identity() != owned:
                    raise RuntimeError('La base de prueba cambió de propietario o identidad.')
                cur.execute(sql.SQL("DROP DATABASE {}").format(ref))
                print('Base temporal retirada.', flush=True)
    finally:
        server.close()


def main():
    import django
    from django.conf import settings
    if settings.configured or 'DJANGO_SETTINGS_MODULE' in os.environ or any(
            k.startswith('PG') or k in ('DATABASE_URL', 'DB_HOST') for k in os.environ):
        raise SystemExit('Ejecuta en un proceso limpio, sin configuración de base de datos.')
    os.environ['DJANGO_SETTINGS_MODULE'] = 'pamm_wallet.settings'
    with cluster() as socket, temporary_database(socket) as db:
        settings.DATABASES = {'default': db}
        django.setup()
        from django.db import connection
        from django.test.runner import DiscoverRunner
        require_trial(connection)
        failures = DiscoverRunner(interactive=False, keepdb=True, parallel=1).run_tests(['pamm_wallet'])
        if failures:
            raise SystemExit(1)
