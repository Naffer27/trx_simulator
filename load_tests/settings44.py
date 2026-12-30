"""Settings for an empty database allocated by isolated.py. No external I/O."""
import os
import sys
import re
from pathlib import Path

sock = Path(os.environ['SOCKET_LAB'])
workspace = Path(os.environ['HOME'])
name = os.environ['LAB_DB']
if (not re.fullmatch('test_mb44_[a-f0-9]{24}',name) or sock != workspace/'private.sock'
        or workspace.parent != Path('/tmp').resolve() or not workspace.name.startswith('mb44lab_')
        or not sock.is_socket() or sock.stat().st_uid != os.getuid() or sys.flags.optimize
        or (Path.cwd()/'.env').exists() or os.getenv('APP_ENV') != 'development'):
    raise RuntimeError('Se requiere el laboratorio aislado')


def offline(event, args):
    if event == 'socket.sendmsg' and args[0].getpeername() == str(sock):
        return
    if event == 'socket.connect' and args[1] == str(sock):
        return
    if (event.startswith('socket.') and event not in {'socket.__new__','socket.gethostname'}) or event=='sqlite3.connect':
        raise RuntimeError('Conexión externa desactivada')


sys.addaudithook(offline)
from trx_simulator.settings import *  # noqa: E402,F403

assert BASE_DIR == Path.cwd() and APP_ENV == 'development' and not LOAD_TEST_MODE
DATABASES = {'default': {'ENGINE':'django.db.backends.postgresql','NAME':name,
             'HOST':str(Path('/tmp').resolve()),'PORT':'5432',
             'OPTIONS':{'options':'-c lock_timeout=8000 -c statement_timeout=15000'}}}
ALLOWED_HOSTS = ['testserver']
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
MEDIA_ROOT = workspace/'media'
STATIC_ROOT = workspace/'static'
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']  # disposable credentials only
REDIS_URL = 'unix://' + str(sock) + '?db=0'
CHANNEL_LAYERS = {'default':{'BACKEND':'channels_redis.core.RedisChannelLayer',
                   'CONFIG':{'hosts':[REDIS_URL],'capacity':1500}}}
CACHES = {'default':{'BACKEND':'django.core.cache.backends.locmem.LocMemCache'}}
CELERY_BROKER_URL = 'memory://'
CELERY_RESULT_BACKEND = 'cache+memory://'
from django.core.mail.utils import DNS_NAME
DNS_NAME._fqdn = 'lab.invalid'
