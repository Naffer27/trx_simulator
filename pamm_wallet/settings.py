"""Isolated local rehearsal. Never load the broker's environment or database."""
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

_workspace = TemporaryDirectory(prefix="money-pamm-local-")
PAMM_LOCAL_DATABASE_DIR = Path(_workspace.name).resolve()
DATABASES = {"default": {
    "ENGINE": "django.db.backends.sqlite3",
    "NAME": str(Path(_workspace.name) / "pamm.sqlite3"),
    "TEST": {"NAME": str(Path(_workspace.name) / "test-pamm.sqlite3")},
    "OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": 10},
}}
APP_ENV = "development"
PAMM_ENABLED = False
PAMM_CERTIFICATION_ADAPTERS = {}
PAMM_REHEARSAL_ADAPTER_FACTORY = "pamm_wallet.fictitious_venue.make_venue"
SECRET_KEY = secrets.token_urlsafe(64)
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
INSTALLED_APPS = [
    "django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions",
    "django.contrib.staticfiles", "simulator", "pamm_wallet",
]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
]
ROOT_URLCONF = "pamm_wallet.urls"
TEMPLATES = [{"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True,
              "OPTIONS": {"context_processors": ["django.contrib.auth.context_processors.auth"]}}]
SESSION_COOKIE_NAME = "pamm_local_session"
CSRF_COOKIE_NAME = "pamm_local_csrf"
LOGIN_URL = "/ingresar/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = LOGIN_URL
STATIC_URL = "/static/"
USE_TZ = True
INTERACTIVE_SESSION_ENABLED = False
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"

# The broker's payout receipt handler queues notifications in this isolated process.
CELERY_BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = "cache+memory://"
