"""
Django settings for trx_simulator project.
"""

from pathlib import Path
import os
import sys
from dotenv import load_dotenv  # cargar secretos sin hardcodear
from django.core.exceptions import ImproperlyConfigured

# ===============================
# 🔑 Cargar variables de entorno
# ===============================
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")  # si no existe, no rompe

# Shared by every "raise ImproperlyConfigured unless we're inside
# `manage.py test`" guard in this file (O.4c-1 — previously each guard
# recomputed this identical expression under a locally-scoped name;
# centralized here so a new guard never needs to duplicate it again).
_IN_TEST_RUN = len(sys.argv) > 1 and sys.argv[1] == "test"

# Seguridad / Debug
_secret_key = os.getenv("DJANGO_SECRET_KEY", "").strip()
if not _secret_key:
    if _IN_TEST_RUN:
        # Fixed test-only secret. Never used outside `manage.py test`.
        _secret_key = "test-only-secret-key-not-for-production-use-ever"
    else:
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY environment variable is not set. "
            "Add it to your .env file. "
            "Generate one with: python -c \"from django.core.management.utils "
            "import get_random_secret_key; print(get_random_secret_key())\""
        )
SECRET_KEY = _secret_key
DEBUG = os.getenv("DEBUG", "False").strip().lower() in {"1", "true", "yes"}

# ===============================
# 🌎 Application environment — O.4c-1
# ===============================
# APP_ENV is the explicit, single source of truth for which deployment
# tier this process is running as. Deliberately independent of DEBUG
# (a misconfigured DEBUG alone must never silently define "is this
# production") and independent of SENTRY_ENVIRONMENT below (Sentry-only,
# cosmetic, never gates behavior — O.4c Fase 0 decision, Opción B).
# Unlike the guards above, an invalid value here is never exempted for
# `manage.py test` — no legitimate test scenario needs an invalid
# APP_ENV, and the existing suite never sets this var (default
# "development" is always valid), so this can never break the suite.
_VALID_APP_ENVS = {"development", "staging", "production"}
APP_ENV = os.getenv("APP_ENV", "development").strip().lower()
if APP_ENV not in _VALID_APP_ENVS:
    raise ImproperlyConfigured(
        f"APP_ENV={APP_ENV!r} is not valid. Must be one of: "
        + ", ".join(sorted(_VALID_APP_ENVS))
    )

# O.4c-2 — Guard: staging/production must never boot with DEBUG=True.
# APP_ENV (not DB_NAME, not SENTRY_ENVIRONMENT) is the sole source of
# truth for this — O.4c Fase 0 §6/§7. Skipped during `manage.py test`
# via the same centralized _IN_TEST_RUN flag as every other guard in
# this file, so the local suite (no PostgreSQL available here) keeps
# running unaffected regardless of which APP_ENV happens to be set.
if APP_ENV in {"staging", "production"} and DEBUG:
    if not _IN_TEST_RUN:
        raise ImproperlyConfigured(
            f"DEBUG=True is not allowed when APP_ENV={APP_ENV!r}. "
            "Set DEBUG=False in your .env file for staging/production — "
            "DEBUG=True leaks stack traces, SQL, and settings on every "
            "unhandled error."
        )

# O.4c-7 — Guard: staging/production must never boot with a placeholder
# or low-entropy DJANGO_SECRET_KEY. The presence/empty check above (L.24-36)
# already runs unconditionally in every real environment — this guard adds
# a *quality* check on top of it, scoped to staging/production only so a
# development .env copied straight from .env.example (whose own placeholder
# is non-empty but weak) keeps working — O.4c-7 Fase 0 §6/§7. The threshold
# is Django's own SECRET_KEY check (django/core/checks/security/base.py,
# security.W009: SECRET_KEY_MIN_LENGTH=50, SECRET_KEY_MIN_UNIQUE_CHARACTERS=5,
# rejecting the `startproject`-generated "django-insecure-" prefix) — not an
# arbitrary blocklist of known placeholder strings. Skipped during
# `manage.py test` via the same centralized _IN_TEST_RUN flag as every
# other guard in this file.
if APP_ENV in {"staging", "production"}:
    _sk_unique_chars = len(set(SECRET_KEY))
    if (
        len(SECRET_KEY) < 50
        or _sk_unique_chars < 5
        or SECRET_KEY.startswith("django-insecure-")
    ):
        if not _IN_TEST_RUN:
            raise ImproperlyConfigured(
                f"DJANGO_SECRET_KEY does not meet Django's minimum security "
                f"requirements for APP_ENV={APP_ENV!r} (needs >=50 characters, "
                f">=5 unique characters, and must not start with "
                f"'django-insecure-'). Generate a real one with: python -c "
                f"\"from django.core.management.utils import "
                f"get_random_secret_key; print(get_random_secret_key())\""
            )

# Legacy configuration, ignored by public registration and login.
BROKER_ACCESS_CODE = os.getenv("BROKER_ACCESS_CODE", "").strip()

_BASE_HOSTS = ["0.0.0.0", "127.0.0.1", "localhost", ".ngrok-free.dev", ".ngrok-free.app"]

# Primary production domain — set DOMAIN=yourdomain.com in prod .env
# Automatically includes the bare domain and the www. subdomain.
DOMAIN = os.getenv("DOMAIN", "").strip()
_domain_hosts = [DOMAIN, f"www.{DOMAIN}"] if DOMAIN else []
_extra_hosts  = [h.strip() for h in os.getenv("ALLOWED_HOSTS_EXTRA", "").split(",") if h.strip()]

# In DEBUG mode allow wildcard so ngrok subdomains don't cause 400s during development.
# In production, only the explicit list is used.
ALLOWED_HOSTS = (["*"] + _BASE_HOSTS) if DEBUG else (_BASE_HOSTS + _domain_hosts + _extra_hosts)

# Apps
INSTALLED_APPS = [
    # tiempo real/servidor asgi
    "daphne",      # runserver con ASGI/WS estable
    "channels",

    # Django
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    # Terceros
    "widget_tweaks",

    # Tu app
    "simulator",
    "pamm_config",
    "mt5_bridge",   # puente MT5 (apagado por defecto: MT5_ENABLED=false)
]

# Middleware
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "simulator.middleware.RequestIDMiddleware",   # injects X-Request-ID for log correlation
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "simulator.session_security.InteractiveSessionMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "trx_simulator.urls"

# Templates
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "simulator.session_security.context",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "simulator.context_processors.readiness_context",
            ],
        },
    },
]

# WSGI/ASGI
WSGI_APPLICATION = "trx_simulator.wsgi.application"
ASGI_APPLICATION = "trx_simulator.asgi.application"  # requerido por Channels

# Base de datos — PostgreSQL en producción, SQLite en dev sin DB_NAME
_db_name = os.getenv("DB_NAME", "")

# O.4c-1 — Guard: staging/production must never silently fall back to
# SQLite. APP_ENV (not DEBUG) is the source of truth for this — see the
# "Application environment" block above. Skipped during `manage.py
# test` via the shared _IN_TEST_RUN flag, same discipline as every
# other guard in this file — this project's test suite has no local
# PostgreSQL server available and must keep running on SQLite
# regardless of APP_ENV (O.4c Fase 0 §8/§TESTS).
if APP_ENV in {"staging", "production"} and not _db_name:
    if not _IN_TEST_RUN:
        raise ImproperlyConfigured(
            f"DB_NAME must be set when APP_ENV={APP_ENV!r} — SQLite is not "
            "permitted outside development. Add DB_NAME (and DB_USER/"
            "DB_PASSWORD/DB_HOST/DB_PORT as needed) to your .env file."
        )

if _db_name:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": _db_name,
            "USER": os.getenv("DB_USER", "postgres"),
            "PASSWORD": os.getenv("DB_PASSWORD", ""),
            "HOST": os.getenv("DB_HOST", "localhost"),
            "PORT": os.getenv("DB_PORT", "5432"),
            # Keep connections alive for 60 s — avoids per-request handshake.
            # Combined with CONN_HEALTH_CHECKS, stale connections are replaced
            # automatically instead of raising OperationalError.
            "CONN_MAX_AGE": 60,
            "CONN_HEALTH_CHECKS": True,
            "OPTIONS": {
                # Abort if Postgres is unreachable within 10 s (prevents silent hangs).
                "connect_timeout": 10,
                # Identifies this process in pg_stat_activity — useful for debugging.
                "application_name": os.getenv("APP_NAME", "trx_sim"),
            },
            "TEST": {
                # Separate DB name for test runs so prod data is never touched.
                "NAME": os.getenv("DB_TEST_NAME", f"{_db_name}_test"),
            },
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

# Password validators
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# i18n
LANGUAGE_CODE = "en-us"
LANGUAGES = [("es", "Español"), ("en", "English")]
# UI text uses a cookie without changing financial parsing/number formatting.
LANGUAGE_COOKIE_HTTPONLY = True
LANGUAGE_COOKIE_SAMESITE = "Lax"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# ===============================
# 📂 Archivos estáticos
# ===============================
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]

# WhiteNoise (gzip/br + manifest)
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}
# Comodidades en dev/prod
WHITENOISE_AUTOREFRESH = DEBUG
WHITENOISE_MAX_AGE = 0 if DEBUG else 60 * 60 * 24 * 30  # 30 días

# Media files (user uploads: broker documents, EA images)
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# Primary key
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ===============================
# 🔌 Channels (Redis opcional)
# ===============================
REDIS_URL = os.getenv("REDIS_URL", "").strip()

# O.4c-5 — Guard: staging/production must never boot with a missing or
# empty REDIS_URL. APP_ENV (not DEBUG) is the source of truth, same
# discipline as every other O.4c guard — same shape as the O.4c-1
# DB_NAME guard specifically (presence-only, no format/content
# validation — MED-3 Fase 0 §6/§12 concluded REDIS_URL's invalid-format
# case fails loudly at connection time, unlike TOTP_ENCRYPTION_KEY's
# silent insecure-fallback case, so format validation isn't needed to
# close the real risk here).
#
# Skipped during `manage.py test` via the shared _IN_TEST_RUN flag —
# same necessity already demonstrated for DB_NAME/TOTP_ENCRYPTION_KEY:
# the existing O.4c-1/O.4c-2/O.4c-3/O.4c-4 subprocess tests construct
# APP_ENV=staging/production environments to test THEIR OWN guards
# (MED-3 Fase 0 §7 confirmed none of them previously set REDIS_URL
# explicitly, relying on whatever the real .env happens to have).
#
# Deliberately does NOT attempt any Redis connectivity — no client is
# instantiated, no liveness probe, no network I/O of any kind. This
# guard validates configuration only; runtime availability is health/
# monitoring's concern (O.4e), not settings.py's.
if APP_ENV in {"staging", "production"} and not REDIS_URL:
    if not _IN_TEST_RUN:
        raise ImproperlyConfigured(
            f"REDIS_URL must be set when APP_ENV={APP_ENV!r} — without it, "
            "Django Channels silently falls back to InMemoryChannelLayer "
            "(broken across multiple processes/workers) and Celery/RedBeat "
            "silently default to redis://127.0.0.1:6379/0. Add REDIS_URL to "
            "your .env file (format: redis://[:password@]host:port/db)."
        )

if REDIS_URL:
    CHANNEL_LAYERS = {
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {
                # GOLDEN-INFRA-REDIS-01B — socket_timeout must exceed
                # channels_redis's own brpop_timeout (5s, RedisChannelLayer.
                # brpop_timeout in channels_redis/core.py) with margin.
                # redis-py 8.0.1's DEFAULT_SOCKET_TIMEOUT is also 5s, so
                # leaving this unset put the client-side socket read
                # timeout in an exact, marginless race against Redis's own
                # server-side BZPOPMIN(timeout=5) blocking reply — any
                # jitter made a routine "no message yet" wait raise
                # redis.exceptions.TimeoutError and kill the ASGI instance
                # (confirmed live: 28 crash/reconnect cycles in one
                # GOLDEN-UI-PRICESTATE-01C repro session). 10s gives a
                # comfortable margin above the 5s blocking call.
                "hosts": [{"address": REDIS_URL, "socket_timeout": 10}],
                "capacity": 1500,       # max msgs per channel before back-pressure
                "expiry": 10,           # msg TTL seconds (prevents stale price ticks)
                "group_expiry": 86400,  # group membership TTL (1 day)
            },
        }
    }
else:
    CHANNEL_LAYERS = {  # memoria (dev sin Redis)
        "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}
    }

# ===============================
# ⚙️  Celery
# ===============================
_CELERY_BROKER = REDIS_URL or "redis://127.0.0.1:6379/0"
CELERY_BROKER_URL              = _CELERY_BROKER
CELERY_RESULT_BACKEND          = _CELERY_BROKER
CELERY_TASK_SERIALIZER         = "json"
CELERY_RESULT_SERIALIZER       = "json"
CELERY_ACCEPT_CONTENT          = ["json"]
CELERY_TIMEZONE                = TIME_ZONE          # inherit Django TZ (UTC)
CELERY_TASK_TRACK_STARTED      = True
CELERY_TASK_TIME_LIMIT         = 30 * 60            # 30 min hard kill
CELERY_TASK_SOFT_TIME_LIMIT    = 5 * 60             # 5 min SoftTimeLimitExceeded
CELERY_WORKER_MAX_TASKS_PER_CHILD = 500             # restart worker after N tasks (memory safety)
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True    # don't crash if Redis momentarily down on start

# FIX-TEST-CELERY-EMAIL-QUEUE-ISOLATION-01 — authoritative, centralized
# override so `manage.py test` never enqueues a real message into the
# shared local Redis broker (confirmed empirically: unmocked .delay()
# calls during tests were landing in the same `celery` queue key a real
# dev worker reads from — e.g. simulator.send_email to unverified@test.com
# via test_email_verification.py, and to refund@test.com via
# test_withdrawals.py::PayoutCallbackRefundTests). Every @shared_task
# .delay()/.apply_async() call executes synchronously in-process instead
# — combined with FIX-TEST-EMAIL-BACKEND-ISOLATION-01's locmem override
# (same _IN_TEST_RUN flag), send_email_async's body lands in locmem, not
# a real broker or real SMTP. Mocked calls (patch("...delay")) are
# entirely unaffected either way — the mock replaces the method before
# Celery's eager-mode branch is ever reached. Production/non-test
# behavior (_IN_TEST_RUN=False) is completely untouched — the real
# broker continues to receive real async dispatches exactly as today.
#
# FIX-TEST-CELERY-EMAIL-QUEUE-ISOLATION-01 — FINAL CORRECTION:
# CELERY_TASK_EAGER_PROPAGATES is deliberately NOT set here (Celery's own
# default, False, applies). ALWAYS_EAGER alone is sufficient to keep
# .delay()/.apply_async() off the real broker — that guarantee comes
# from eager execution itself, not from exception propagation. Setting
# EAGER_PROPAGATES=True was tried and reverted: Task.apply()'s own
# `throw` parameter defaults to task_eager_propagates (celery/app/
# task.py) for EVERY .apply() call, not just email tasks — this broke 2
# genuine, pre-existing Treasury-monitoring tests
# (test_o3d3_treasury_stuck_execution_celery_monitor.py,
# test_o3d6_treasury_operational_hardening_end_to_end.py) that
# deliberately rely on .apply()'s default non-propagating contract
# (result.failed() / result.get() raises, not .apply() itself raising).
# Leaving EAGER_PROPAGATES unset preserves that contract exactly while
# still fully closing the queue-pollution vector.
if _IN_TEST_RUN:
    CELERY_TASK_ALWAYS_EAGER      = True

# ── Beat scheduler (redbeat — state in Redis, distributed-safe) ──
CELERY_BEAT_SCHEDULER            = "redbeat.RedBeatScheduler"
REDBEAT_REDIS_URL                = _CELERY_BROKER
REDBEAT_KEY_PREFIX               = "trx:beat:"     # namespace in Redis
REDBEAT_LOCK_TIMEOUT             = 60 * 5          # 5 min — beat must renew lock or release it
CELERY_BEAT_MAX_LOOP_INTERVAL    = 5               # seconds between schedule checks

# ── Scheduled tasks (READ-ONLY audit only) ──────────────────────
from celery.schedules import crontab, timedelta as celery_td  # noqa: E402

CELERY_BEAT_SCHEDULE = {
    "luma-deposit-confirmations": {
        "task": "simulator.send_pending_deposit_confirmations",
        "schedule": 60.0,
    },
    # Audit unconfirmed deposits every 15 min
    "reconcile-deposits-15m": {
        "task":     "simulator.reconcile_deposits",
        "schedule": crontab(minute="*/15"),
        "args":     (24,),   # hours_back=24
        "options":  {"expires": 14 * 60},  # drop if not picked up in 14 min
    },
    # Audit stuck withdrawals every 15 min
    "reconcile-withdrawals-15m": {
        "task":     "simulator.reconcile_withdrawals",
        "schedule": crontab(minute="*/15"),
        "args":     (48,),   # hours_back=48
        "options":  {"expires": 14 * 60},
    },
    # FIX-02A.4 — provider-agnostic UNKNOWN payout reconciliation, every
    # 15 min (same cadence as reconcile-withdrawals-15m above — no
    # commercial figure, matches the established pattern for this class
    # of read-mostly audit task).
    "reconcile-unknown-payouts-15m": {
        "task":     "simulator.reconcile_unknown_payouts",
        "schedule": crontab(minute="*/15"),
        "options":  {"expires": 14 * 60},
    },
    # FIX-02A.4 — durable payout webhook replay, every 5 min. More
    # frequent than reconciliation because it's cheap (local data only,
    # unless the provider adapter supports active lookup) — closes the
    # crash-recovery / late-correlation window quickly without hammering
    # any provider.
    "replay-payout-webhook-events-5m": {
        "task":     "simulator.replay_payout_webhook_events",
        "schedule": crontab(minute="*/5"),
        "options":  {"expires": 4 * 60},
    },
    # IB-COMMISSION-TRIGGERS-02A — durable-event commission sweep
    # (PER_LOT/CHALLENGE_PERCENT/DEPOSIT_PERCENT only). Same 5-min
    # cadence + expires convention as replay-payout-webhook-events-5m
    # above (the closest existing precedent: a cheap, local-data-only,
    # idempotent sweep). minutes_back=30 (6x the cadence) is a generous
    # overlap tolerant of a worker/beat outage of up to ~25 minutes
    # before the next successful run still catches every row — safe to
    # overlap because every generate_*_obligation() call is idempotent
    # via IBCommissionObligation's own DB uniqueness constraint, not
    # merely this window's tuning.
    "sweep-ib-commission-triggers-5m": {
        "task":     "simulator.sweep_ib_commission_triggers",
        "schedule": crontab(minute="*/5"),
        "args":     (30,),   # minutes_back=30
        "options":  {"expires": 4 * 60},
    },
    # IB-TREASURY-RECONCILIATION-06B — the two reconciliation tasks
    # already shipped (IB-TREASURY-CREDIT-03B / IB-REVERSALS-FRAUD-05C)
    # but left deliberately UNSCHEDULED. Both tasks are pure observation
    # — they only mirror an already-EXECUTED TreasuryOperationRequest
    # onto its linked IBCommissionObligation/IBCommissionAdjustment
    # (APPROVED -> CREDITED / APPROVED -> EXECUTED). Neither task
    # approves anything, creates or executes a TreasuryOperationRequest,
    # or calls credit_wallet()/debit_wallet() — see
    # simulator/ib_treasury_settlement.py::reconcile_approved_obligations()
    # and simulator/ib_commission_reversal.py::reconcile_pending_adjustments()
    # (both unmodified by this block). Same 5-min cadence + expires
    # convention as sweep-ib-commission-triggers-5m above; no args —
    # unlike that sweep, both take zero parameters. Idempotent by
    # construction (select_for_update() + an early-return no-op once the
    # target row already reflects the terminal state), so overlapping
    # runs across workers converge safely, never double-writing.
    "reconcile-ib-treasury-settlement-5m": {
        "task":     "simulator.reconcile_ib_treasury_settlement",
        "schedule": crontab(minute="*/5"),
        "options":  {"expires": 4 * 60},
    },
    "reconcile-ib-commission-adjustments-5m": {
        "task":     "simulator.reconcile_ib_commission_adjustments",
        "schedule": crontab(minute="*/5"),
        "options":  {"expires": 4 * 60},
    },
    # Heartbeat ping every 5 min — confirms beat + worker are alive
    "beat-heartbeat-5m": {
        "task":     "simulator.ping",
        "schedule": crontab(minute="*/5"),
        "args":     ("beat-heartbeat",),
        "options":  {"expires": 4 * 60},
    },
    # Equity snapshots every minute — broker + account financial state
    "take-snapshots-1m": {
        "task":     "simulator.take_snapshots",
        "schedule": crontab(minute="*"),
        "options":  {"expires": 55},   # drop if not picked up before next tick
    },
    # Cleanup old audit log entries every night at 2:00 UTC (30-day retention)
    "cleanup-audit-log-daily": {
        "task":     "simulator.cleanup_audit_log",
        "schedule": crontab(hour=2, minute=0),
        "args":     (30,),               # retention_days=30
        "options":  {"expires": 55 * 60},
    },
    # Cleanup old snapshots every night at 3:00 UTC
    "cleanup-snapshots-daily": {
        "task":     "simulator.cleanup_snapshots",
        "schedule": crontab(hour=3, minute=0),
        "args":     (),                # uses SNAPSHOT_RETENTION_DAYS from settings
        "options":  {"expires": 55 * 60},
    },
    # Offline SL/TP + stopout + margin-call daemon every 30 s
    "scan-positions-30s": {
        "task":     "simulator.scan_positions",
        "schedule": celery_td(seconds=30),
        "options":  {"expires": 28},   # drop if not picked up before next firing
    },
    # ORDER-MANAGEMENT-V2A — offline pending-order (limit/stop) trigger +
    # expiry daemon every 30 s. Dedicated schedule, deliberately NOT
    # folded into scan-positions-30s above (design lock section 8).
    "scan-pending-orders-30s": {
        "task":     "simulator.scan_pending_orders",
        "schedule": celery_td(seconds=30),
        "options":  {"expires": 28},   # drop if not picked up before next firing
    },
    # WITHDRAWAL-SECURITY-EXTENSION-01 — VerifiedWithdrawalWallet cooldown
    # sweep, defensive backup to the lazy on-read activation. Cooldown is
    # hours-scale, so a 15 min cadence (same as the reconcile-* audit
    # tasks) is plenty — no urgency, just a backstop.
    "sweep-verified-wallets-15m": {
        "task":     "simulator.sweep_verified_wallets",
        "schedule": crontab(minute="*/15"),
        "options":  {"expires": 14 * 60},
    },
    # Broker revenue snapshot every 5 min — equity curve + trend analytics
    "take-revenue-snapshot-5m": {
        "task":     "simulator.take_revenue_snapshot",
        "schedule": crontab(minute="*/5"),
        "options":  {"expires": 4 * 60},  # drop if not picked up within 4 min
    },
    # Challenge evaluation every hour — advance or fail active enrollments
    "evaluate-challenges-hourly": {
        "task":     "simulator.evaluate_all_challenges",
        "schedule": crontab(minute=0),     # top of every hour
        "options":  {"expires": 55 * 60},  # drop if not picked up within 55 min
    },
    # AUDIT-01 — persist RISK-03 alert observations into BrokerAuditEvent,
    # independent of whether the admin dashboard is ever opened. See
    # simulator/broker_audit.py::observe_broker_alerts().
    "observe-broker-risk-alerts-5m": {
        "task":     "simulator.observe_broker_risk_alerts",
        "schedule": crontab(minute="*/5"),
        "options":  {"expires": 4 * 60},  # drop if not picked up within 4 min
    },
    # O.3d-3 — persist Treasury stuck-execution observations into
    # BrokerAuditEvent, independent of whether the admin ever looks.
    # Same 15-min cadence as reconcile-deposits/withdrawals above —
    # comfortably above the 600s (10 min) minimum age threshold
    # inspect_stuck_treasury_execution() already applies, so a request
    # is never checked before it could possibly be eligible. See
    # simulator/broker_audit.py::observe_stuck_treasury_executions().
    "observe-treasury-stuck-executions-15m": {
        "task":     "simulator.observe_treasury_stuck_executions",
        "schedule": crontab(minute="*/15"),
        "options":  {"expires": 14 * 60},  # drop if not picked up in 14 min
    },
    # O.4e-2 — persist a durable EV_CELERY_BEAT_HEARTBEAT row every tick,
    # independent of "beat-heartbeat-5m" above (that one is a generic
    # worker round-trip ping with no durable storage). Same 5-minute
    # cadence — see broker_audit.CELERY_BEAT_HEARTBEAT_INTERVAL_SECONDS
    # and CELERY_BEAT_HEARTBEAT_STALE_SECONDS (15 min = 3x this cadence).
    "record-celery-beat-heartbeat-5m": {
        "task":     "simulator.record_celery_beat_heartbeat",
        "schedule": crontab(minute="*/5"),
        "options":  {"expires": 4 * 60},  # drop if not picked up within 4 min
    },
}

# Revenue snapshot retention (separate from equity snapshots — longer window for trend history).
# Future path: set to 0 or export-before-delete for cold-storage/warehouse integration.
REVENUE_SNAPSHOT_RETENTION_DAYS = int(os.getenv("REVENUE_SNAPSHOT_RETENTION_DAYS", "90"))

# ── Equity snapshot retention ─────────────────────────────────────────────────
SNAPSHOT_RETENTION_DAYS = int(os.getenv("SNAPSHOT_RETENTION_DAYS", "7"))

# ── Backup durability signal (O.5a) ────────────────────────────────────────────
# Deliberately filesystem-based, never PostgreSQL/Redis/Celery/BrokerAuditEvent/
# AuditLog (O.5a Fase 0 §2/§8/§13) — the signal must stay readable even if the
# database it protects is down. deploy/scripts/backup_postgres.sh writes
# backup_success.json/backup_failure.json under this directory;
# simulator/backup_monitoring.py reads them read-only. Not inside BACKUP_DIR
# itself (a separate, possibly different-filesystem, retention-pruned
# directory) — reused from the ReadWritePaths already granted to every
# systemd .service in deploy/systemd/ under ProtectSystem=strict, so a future
# backup-postgres.service (O.5b) needs no new filesystem permission.
BACKUP_METADATA_PATH = os.getenv("BACKUP_METADATA_PATH", "/var/log/trx_sim/backup/")

# Only documented cadence today is daily @ 03:00 UTC (DEPLOY.md, INFRA_PLAN_L1.md).
# Stale threshold is 1.5x the expected interval, not the 3x used by
# CELERY_BEAT_HEARTBEAT_STALE_SECONDS above — a 5-minute heartbeat can absorb a
# missed tick without concern, but a daily backup at 3x (72h) would hide two
# full consecutive missed days, too permissive given the C1/C2/C4 findings in
# the Backup/Restore Operational Readiness Fase 0. 36h tolerates the job
# running a few hours late without a false positive, while still flagging a
# fully missed day.
BACKUP_EXPECTED_INTERVAL_SECONDS = int(os.getenv("BACKUP_EXPECTED_INTERVAL_SECONDS", "86400"))
BACKUP_STALE_SECONDS = int(os.getenv("BACKUP_STALE_SECONDS", "129600"))

# ── Offsite backup verification signal (O.5c-3) ─────────────────────────────────
# Deliberately filesystem-based, same discipline as BACKUP_* above —
# simulator/offsite_monitoring.py reads only offsite_success.json under
# BACKUP_METADATA_PATH (written by deploy/scripts/backup_offsite.sh, O.5c-1),
# never rclone, never pg_restore, never the network. The strong
# cryptographic/remote verification already happened once, durably, inside
# that script — this signal never repeats it.
#
# OFFSITE_CONFIGURED reuses the EXISTING RCLONE_REMOTE contract from O.5c-1
# (the env var backup_offsite.sh itself already refuses to run without) as
# the sole "is offsite configured here" signal — deliberately not a second,
# parallel enablement flag (O.5c-3 Fase 0 approval). This value is NEVER
# used to configure rclone or connect to anything; it exists only so
# offsite_monitoring.py can distinguish "not_configured" (deliberately no
# offsite here) from a genuine "missing" (configured, but no verified
# success has ever landed).
OFFSITE_CONFIGURED = bool(os.getenv("RCLONE_REMOTE", "").strip())

# Same daily cadence as BACKUP_STALE_SECONDS above — backup-offsite.timer
# fires once daily at ~03:30 UTC (deploy/systemd/backup-offsite.timer,
# O.5c-2), 30 minutes after backup-postgres.timer's own 03:00 UTC daily
# fire — so the identical 1.5x-of-expected-interval formula applies
# unchanged, derived from the same real cadence, not a new arbitrary number.
OFFSITE_EXPECTED_INTERVAL_SECONDS = int(os.getenv("OFFSITE_EXPECTED_INTERVAL_SECONDS", "86400"))
OFFSITE_STALE_SECONDS = int(os.getenv("OFFSITE_STALE_SECONDS", "129600"))

# ── Media offsite backup verification signal (O.5e-3) ───────────────────────
# Deliberately filesystem-based, same discipline as OFFSITE_* above —
# simulator/media_monitoring.py reads only media_backup_success.json under
# BACKUP_METADATA_PATH (written by deploy/scripts/backup_media_offsite.sh,
# O.5e-2), never rclone, never tar, never the network. Reuses
# OFFSITE_CONFIGURED as-is for "is media backup configured here" — no new
# parallel enablement flag, per the same O.5c-3 rationale: media backup's
# own script refuses to run without RCLONE_REMOTE set, exactly like
# backup_offsite.sh does, so there is no scenario where one could be
# configured independently of the other.
#
# backup-media-offsite.timer (O.5e-3) fires once daily at ~04:00 UTC —
# 30 minutes after backup-offsite.timer's own ~03:30 UTC fire (re-verified
# against that unit's actual OnCalendar= before choosing this value, not
# assumed) — so the identical 1.5x-of-expected-interval formula already
# used for BACKUP_STALE_SECONDS/OFFSITE_STALE_SECONDS applies unchanged,
# derived from the same real daily cadence, not a new arbitrary number.
MEDIA_BACKUP_EXPECTED_INTERVAL_SECONDS = int(os.getenv("MEDIA_BACKUP_EXPECTED_INTERVAL_SECONDS", "86400"))
MEDIA_BACKUP_STALE_SECONDS = int(os.getenv("MEDIA_BACKUP_STALE_SECONDS", "129600"))

# ===============================
# 📋 Logging — JSON or verbose
# ===============================
_LOG_JSON = os.getenv("LOG_JSON", "false").strip().lower() in {"1", "true", "yes"}
_CONSOLE_FORMATTER = "structured" if _LOG_JSON else "verbose"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {"format": "[{levelname}] {name}: {message}", "style": "{"},
        "verbose": {
            "format": "{asctime} [{levelname}] {name} | {message}",
            "style": "{",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
        # Structured JSON — one line per record, includes req_id/task_id fields.
        # Activate with LOG_JSON=true (e.g. in production / log aggregation).
        "structured": {
            "()": "simulator.observability.StructuredFormatter",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": _CONSOLE_FORMATTER,
        }
    },
    "loggers": {
        # ── Broad simulator catch-all ──
        "simulator":               {"handlers": ["console"], "level": os.getenv("SIM_LOG_LEVEL", "INFO"),        "propagate": False},
        # ── Specialised sub-loggers (tune independently via env vars) ──
        "simulator.ws":            {"handlers": ["console"], "level": os.getenv("SIM_WS_LOG_LEVEL", "INFO"),    "propagate": False},
        "simulator.population":    {"handlers": ["console"], "level": os.getenv("SIM_POP_LOG_LEVEL", "INFO"),   "propagate": False},
        "simulator.exposure":      {"handlers": ["console"], "level": os.getenv("SIM_EXP_LOG_LEVEL", "WARNING"), "propagate": False},
        "simulator.risk":          {"handlers": ["console"], "level": os.getenv("SIM_RISK_LOG_LEVEL", "WARNING"), "propagate": False},
        "simulator.observability": {"handlers": ["console"], "level": "INFO",    "propagate": False},
        "simulator.security":     {"handlers": ["console"], "level": "INFO",    "propagate": False},
        "celery":                  {"handlers": ["console"], "level": "INFO",    "propagate": False},
        "celery.worker":           {"handlers": ["console"], "level": "INFO",    "propagate": False},
        "celery.beat":             {"handlers": ["console"], "level": "INFO",    "propagate": False},
        "django.channels":         {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "daphne":                  {"handlers": ["console"], "level": "INFO",    "propagate": False},
    },
}

# ===============================
# 🔐 2FA (TOTP)
# ===============================
TOTP_ISSUER_NAME    = os.getenv("TOTP_ISSUER_NAME", "Money Broker")
# Fernet key for encrypting TOTP secrets at rest.
# Generate once with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Must be 32-byte base64-encoded key. If not set, secrets are stored base64-only (dev mode).
TOTP_ENCRYPTION_KEY = os.getenv("TOTP_ENCRYPTION_KEY", "").strip()

# O.4c-4 — Guard: staging/production must never boot with a missing or
# malformed TOTP_ENCRYPTION_KEY. APP_ENV (not DEBUG) is the source of
# truth for this, same discipline as every other O.4c guard above.
# Skipped during `manage.py test` via the shared _IN_TEST_RUN flag —
# the existing O.4c-1/O.4c-2/O.4c-3 subprocess tests already construct
# APP_ENV=staging/production environments with no real Fernet key
# configured, to test THEIR OWN guards; without this exemption those
# already-approved tests would break on an unrelated new guard (MED-3
# Fase 0 §D — verified against their actual env dicts before writing
# this, not assumed).
#
# Deliberately does NOT import simulator/two_factor.py: that module
# itself does `from django.conf import settings`, so importing it here
# would be circular. The Fernet format check is duplicated inline
# (3 lines) rather than shared — this guard answers a different
# question ("is boot allowed?") than two_factor.py's own _get_fernet()
# ("what should this specific encrypt/decrypt call do right now?"),
# and never touches _encrypt_secret()/_decrypt_secret()/_get_fernet()
# or any historical b64:/legacy-unprefixed secret — those remain
# exactly as readable as before regardless of this guard, in every
# environment, including staging/production once a valid key is set.
if APP_ENV in {"staging", "production"}:
    if not _IN_TEST_RUN:
        if not TOTP_ENCRYPTION_KEY:
            raise ImproperlyConfigured(
                f"TOTP_ENCRYPTION_KEY must be set when APP_ENV={APP_ENV!r} — "
                "without it, new TOTP secrets are stored as reversible base64 "
                "instead of encrypted. Generate one with: python -c \"from "
                "cryptography.fernet import Fernet; print(Fernet.generate_key()"
                ".decode())\" and add it to your .env file."
            )
        try:
            from cryptography.fernet import Fernet as _Fernet
            _Fernet(TOTP_ENCRYPTION_KEY.encode())
        except Exception as _exc:
            raise ImproperlyConfigured(
                f"TOTP_ENCRYPTION_KEY is not a valid Fernet key (APP_ENV={APP_ENV!r}): "
                f"{_exc!r}. Generate one with: python -c \"from cryptography.fernet "
                "import Fernet; print(Fernet.generate_key().decode())\" and add it "
                "to your .env file — do not use a placeholder value."
            )
# Enforce 2FA for all staff/admin users (set True in production after testing)
TOTP_STAFF_REQUIRED = os.getenv("TOTP_STAFF_REQUIRED", "False").strip().lower() in {"1", "true", "yes"}

# O.4a — dedicated, independent flag: enforce 2FA specifically for Django
# Admin access by users who hold any of the four Treasury permissions (or
# are superusers). Deliberately NOT the same flag as TOTP_STAFF_REQUIRED
# above (which only gates ops_panel_view + the JSON staff APIs, an already
# frozen/tested contract this block does not touch) — see O.4a Fase 0
# Decision 1. Default False so the existing admin test suite (which logs
# in Treasury operators without ever enrolling TOTP) is unaffected until
# this is explicitly enabled. Not yet consulted anywhere (O.4a-1 only
# adds the flag and the helper below; O.4a-2 wires it into
# MoneyBrokerAdminSite.admin_view()).
TOTP_ADMIN_TREASURY_REQUIRED = os.getenv("TOTP_ADMIN_TREASURY_REQUIRED", "False").strip().lower() in {"1", "true", "yes"}

# O.4b-3 — dedicated, independent flag: when True, a NEW grant of one of
# the four Treasury permissions is refused if it would leave the target
# holding more than one of them ("concentration" — O.4b Fase 0 Decision
# 1). Detection and audit of concentration always happen regardless of
# this flag; only the BLOCKING behavior is gated by it. Default False —
# concentrated grants remain allowed (but audited) until this is
# explicitly enabled, so existing operational workflows and the test
# suite are unaffected until an operator opts in. Revokes are never
# blocked by this flag.
TREASURY_ROLE_CONCENTRATION_BLOCKING = os.getenv(
    "TREASURY_ROLE_CONCENTRATION_BLOCKING", "False",
).strip().lower() in {"1", "true", "yes"}

# Load-test bypass — disables HTTP rate limiting for load testing scenarios.
# MUST be False (default) in production. Only set True in .env.staging during tests.
# ===============================
# External Challenge Webhook
# ===============================
# Shared secret for verifying POST requests from external sales platforms.
# Generate with: python -c "import secrets; print(secrets.token_hex(32))"
# Must match the secret configured on the external platform.
# If empty, ALL external webhook requests are rejected.
CHALLENGE_WEBHOOK_SECRET = os.getenv("CHALLENGE_WEBHOOK_SECRET", "").strip()

# Bearer token used by Vital Trader to authenticate read-only challenge status requests.
# Generate with: python -c "import secrets; print(secrets.token_hex(32))"
# If empty, ALL status requests are rejected with 401.
CHALLENGE_STATUS_API_TOKEN = os.getenv("CHALLENGE_STATUS_API_TOKEN", "").strip()

LOAD_TEST_MODE = os.getenv("LOAD_TEST_MODE", "False").strip().lower() in {"1", "true", "yes"}
if LOAD_TEST_MODE:
    import logging as _logging
    _logging.getLogger("simulator.security").warning(
        "[ratelimit] LOAD_TEST_MODE is ENABLED — rate limiting is DISABLED. "
        "This MUST be False in production."
    )

# O.4c-6 — Guard: production must never boot with LOAD_TEST_MODE=True.
# Deliberately APP_ENV == "production" only — NOT the usual
# "APP_ENV in {staging, production}" shape every other O.4c guard uses.
# MED-3 Fase 0 confirmed this is an intentional deviation, not an
# oversight: simulator/ratelimit.py's own _load_test_mode() docstring
# already says "only valid in staging .env files", deploy/.env.staging.
# template documents it as an expected staging workflow, and
# load_tests/run_load_test.sh is designed to run against a staging-like
# deployment. Prohibiting it in staging too would break that already-
# documented, legitimate load-testing workflow — approved decision,
# not assumed.
#
# Skipped during `manage.py test` via the shared _IN_TEST_RUN flag,
# same discipline as every other guard in this file — no test in this
# suite ever runs with APP_ENV=production (LOAD_TEST_MODE is exercised
# in tests exclusively via override_settings(), a runtime mechanism
# that never touches this import-time guard).
#
# Does not modify rate_check()/rate_peek()/LOAD_TEST_MODE's own
# semantics in any way — this only decides whether the PROCESS is
# allowed to start at all when the combination is production+True.
if APP_ENV == "production" and LOAD_TEST_MODE:
    if not _IN_TEST_RUN:
        raise ImproperlyConfigured(
            "LOAD_TEST_MODE=True is not allowed when APP_ENV='production' — "
            "it disables all admin-login and TOTP anti-brute-force rate "
            "limiting (O.4d). Set LOAD_TEST_MODE=False in your .env file. "
            "LOAD_TEST_MODE=True remains permitted in staging for active "
            "load-testing sessions — see deploy/.env.staging.template."
        )

# FOUNDATION-08 — Provider Router Shadow Mode. Observational only: evaluates
# SymbolSpec -> InstrumentProfile -> ProviderRoutePlan -> ProviderRouter
# .decide() alongside the live feed and logs agreement/disagreement with
# legacy — never controls subscriptions, prices, or failover. Must stay
# False in local/staging/production until explicitly approved to flip.
# See market_data/shadow/ and docs/MARKET_DATA_ARCHITECTURE.md.
MARKET_DATA_SHADOW_MODE = os.getenv("MARKET_DATA_SHADOW_MODE", "False").strip().lower() in {"1", "true", "yes"}
if MARKET_DATA_SHADOW_MODE:
    import logging as _logging
    _logging.getLogger("simulator.ws").info(
        "[shadow] MARKET_DATA_SHADOW_MODE is ENABLED — observational only, "
        "does not control provider selection, prices, or trading."
    )

# FOUNDATION-09 — Controlled Provider Router Integration. When ENABLED,
# lets the new ProviderRouter control *initial* provider selection, but
# only for symbols explicitly on MARKET_DATA_ROUTER_SYMBOLS — every other
# symbol, and every symbol when this is False, runs the unmodified legacy
# _try_live_legacy() path. Any error in the new router path falls back to
# legacy immediately. Must stay False / empty in local/staging/production
# until explicitly approved to flip. First authorized canary: BTCUSD only.
# See market_data/runtime_router/ and docs/MARKET_DATA_ARCHITECTURE.md.
MARKET_DATA_ROUTER_ENABLED = os.getenv("MARKET_DATA_ROUTER_ENABLED", "False").strip().lower() in {"1", "true", "yes"}
MARKET_DATA_ROUTER_SYMBOLS = frozenset(
    s.strip() for s in os.getenv("MARKET_DATA_ROUTER_SYMBOLS", "").split(",") if s.strip()
)
if MARKET_DATA_ROUTER_ENABLED:
    import logging as _logging
    _logging.getLogger("simulator.ws").info(
        "[router] MARKET_DATA_ROUTER_ENABLED is ENABLED for symbols=%s — "
        "controls only initial provider selection, falls back to legacy on any error.",
        sorted(MARKET_DATA_ROUTER_SYMBOLS),
    )

# BOOK-04b — Routing Engine Shadow Mode. Observational only: records a
# RoutingDecision alongside every real position open/merge, but the
# decision itself is always the same trivial, deterministic value
# (book=INTERNAL) — never controls where or how an order executes. Fail-
# open: any failure in this path never blocks or alters the position
# open it accompanies. Must stay False in local/staging/production until
# explicitly approved to flip. See simulator/routing_engine.py and
# docs/BOOK_04_IMPLEMENTATION_PLAN.md.
ROUTING_ENGINE_ENABLED = os.getenv("ROUTING_ENGINE_ENABLED", "False").strip().lower() in {"1", "true", "yes"}
if ROUTING_ENGINE_ENABLED:
    import logging as _logging
    _logging.getLogger("simulator.ws").info(
        "[routing_engine] ROUTING_ENGINE_ENABLED is ENABLED — Shadow Mode: "
        "records a trivial, deterministic RoutingDecision per open/merge, "
        "never changes what executes."
    )

# BOOK-04f — Controlled Activation Mechanism. Granular narrowing of WHEN
# the Shadow Mode block above runs — never WHAT it decides. Absent/empty
# means "no restriction on that dimension" (deliberately the OPPOSITE of
# MARKET_DATA_ROUTER_SYMBOLS's empty-means-none), because
# ROUTING_ENGINE_ENABLED already exists and may already be True in some
# environment — narrowing must never silently zero out Shadow Mode for
# an environment that adopted BOOK-04b/04e before these flags existed.
# See docs/BOOK_04_IMPLEMENTATION_PLAN.md, BOOK-04f — "Comportamiento del
# gate — todos los casos" for the full behavior table.
ROUTING_ENGINE_SYMBOLS = frozenset(
    s.strip() for s in os.getenv("ROUTING_ENGINE_SYMBOLS", "").split(",") if s.strip()
)
ROUTING_ENGINE_ACCOUNT_TYPES = frozenset(
    s.strip() for s in os.getenv("ROUTING_ENGINE_ACCOUNT_TYPES", "").split(",") if s.strip()
)

# BOOK-05c — Liquidity Engine Shadow Mode. Master flag only — same role
# ROUTING_ENGINE_ENABLED had before BOOK-04f added granular allowlists;
# this block's own granular flags (by symbol/routing_profile) are a
# later block (BOOK-05g), not introduced here. Observational only:
# records a LiquidityDecision alongside every real position open/merge
# that has a qualifying simulated provider, but never controls where or
# how an order executes, never writes to RoutingDecision. Fail-open: any
# failure in this path never blocks or alters the position open it
# accompanies. Must stay False in local/staging/production until
# explicitly approved to flip. See simulator/liquidity_engine.py and
# docs/BOOK_05_IMPLEMENTATION_PLAN.md.
LIQUIDITY_ENGINE_ENABLED = os.getenv("LIQUIDITY_ENGINE_ENABLED", "False").strip().lower() in {"1", "true", "yes"}
if LIQUIDITY_ENGINE_ENABLED:
    import logging as _logging
    _logging.getLogger("simulator.ws").info(
        "[liquidity_engine] LIQUIDITY_ENGINE_ENABLED is ENABLED — Shadow Mode: "
        "records a simulated LiquidityDecision per open/merge when a provider "
        "qualifies, never changes what executes."
    )

# BOOK-06g — Controlled Activation Foundation (2026-07-27). These two
# flags are read exclusively by simulator/broker_risk.py's own gate
# (_should_use_dealing_desk_adjusted_exposure()) and resolver
# (_resolve_broker_exposure_for_validation()) — neither has any real
# caller yet (validate_new_order() does not use them; it still calls
# broker_exposure_snapshot() directly, unchanged). Present here purely
# as dormant technical support for a future, separately-authorized
# activation — must stay False/empty in every environment until that
# future block explicitly wires them in and is itself approved to flip.
#
# Unlike ROUTING_ENGINE_SYMBOLS/ROUTING_ENGINE_ACCOUNT_TYPES (BOOK-04f,
# where an empty allowlist means NO restriction once the master flag is
# True), an empty DEALING_DESK_EXPOSURE_ACCOUNT_IDS means NO accounts
# qualify even with the master flag True — deliberately the opposite
# default, because this gate controls an AGGREGATE, whole-book
# calculation, not a per-order decision; "no restriction" would mean
# "every account's is_simulated_hedge=True positions are excluded from
# the broker-wide aggregate", the exact opposite of "nothing activated
# yet" that an empty canary allowlist must mean here.
DEALING_DESK_EXPOSURE_ENABLED = os.getenv(
    "DEALING_DESK_EXPOSURE_ENABLED", "False",
).strip().lower() in {"1", "true", "yes"}
DEALING_DESK_EXPOSURE_ACCOUNT_IDS = frozenset(
    int(s.strip()) for s in os.getenv("DEALING_DESK_EXPOSURE_ACCOUNT_IDS", "").split(",")
    if s.strip().lstrip("-").isdigit()
)

# FOUNDATION-12 — Runtime Instrument Catalog. Not wired into any live
# request path in this block — no loop, provider, trading rule, price, or
# payload changes as a result. Reserved for a future Foundation's in-band
# drift check via simulator/runtime_instrument_catalog.py
# ::check_runtime_catalog_drift(). Observability only, never controls
# anything — SymbolSpec remains the sole runtime authority regardless.
MARKET_DATA_CATALOG_DRIFT_CHECK_ENABLED = os.getenv(
    "MARKET_DATA_CATALOG_DRIFT_CHECK_ENABLED", "False",
).strip().lower() in {"1", "true", "yes"}

# FOUNDATION-13 — Market Data Observability. Gates only the recording hooks
# in market_data/feeds.py that feed market_data/observability/'s
# per-process store (tick timestamps, provider selection, failover counts,
# terminal failures). When False, feeds.py calls none of them — zero new
# code executes on the live feed path. Reading a snapshot (management
# command / future internal endpoint) always works regardless of this flag;
# it will simply show no recorded state. Must stay False until approved.
# See market_data/observability/ and docs/MARKET_DATA_ARCHITECTURE.md.
MARKET_DATA_OBSERVABILITY_ENABLED = os.getenv(
    "MARKET_DATA_OBSERVABILITY_ENABLED", "False",
).strip().lower() in {"1", "true", "yes"}

# Login / redirecciones
LOGIN_URL = "simulator:login"
LOGIN_REDIRECT_URL = "simulator:dashboard"

# ===============================
# 📧 Email
# Dev  (DEBUG=True):  filebased — emails saved to dev_emails/ for inspection
# Prod (DEBUG=False): smtp — EMAIL_HOST must be set in .env
# Override any default by setting EMAIL_BACKEND explicitly in .env.
# ===============================
_default_email_backend = (
    "django.core.mail.backends.filebased.EmailBackend"
    if DEBUG
    else "django.core.mail.backends.smtp.EmailBackend"
)
EMAIL_BACKEND       = os.getenv("EMAIL_BACKEND", _default_email_backend)

# FIX-TEST-EMAIL-BACKEND-ISOLATION-01 — authoritative override so the
# resolved value itself (not just Django's own test-runner overlay,
# django.test.utils.setup_test_environment(), which only covers the
# `manage.py test` process's own send_mail() calls) is never smtp while
# _IN_TEST_RUN. Explicit, self-documenting defense-in-depth — never
# trust an implicit upstream behavior silently. Production (.env, no
# sys.argv override) is untouched. Does NOT close the separate Celery
# queue-pollution vector (a .delay() call enqueued during a test can
# still be consumed later by a real worker process using that worker's
# own live settings) — see FIX-TEST-CELERY-EMAIL-QUEUE-ISOLATION-01.
if _IN_TEST_RUN:
    EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"

EMAIL_FILE_PATH     = os.getenv("EMAIL_FILE_PATH", str(BASE_DIR / "dev_emails"))
EMAIL_HOST          = os.getenv("EMAIL_HOST", "")
EMAIL_PORT          = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_USE_TLS       = os.getenv("EMAIL_USE_TLS", "True").strip().lower()  in {"1", "true", "yes"}
EMAIL_USE_SSL       = os.getenv("EMAIL_USE_SSL", "False").strip().lower() in {"1", "true", "yes"}
EMAIL_TIMEOUT       = int(os.getenv("EMAIL_TIMEOUT", "10"))
EMAIL_HOST_USER     = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL  = os.getenv("DEFAULT_FROM_EMAIL", "") or "noreply@moneybrokers.app"
SERVER_EMAIL        = os.getenv("SERVER_EMAIL", "") or DEFAULT_FROM_EMAIL
ADMINS              = [("Admin", os.getenv("ADMIN_EMAIL", "nafferphotographer@gmail.com"))]
SUPPORT_EMAIL       = os.getenv("SUPPORT_EMAIL", "").strip()

# Guard: production SMTP requires EMAIL_HOST to be explicitly configured.
# Skipped during `manage.py test` so the test runner is never blocked.
_smtp_in_use = "smtp.EmailBackend" in EMAIL_BACKEND
if not DEBUG and _smtp_in_use and not EMAIL_HOST:
    if not _IN_TEST_RUN:
        raise ImproperlyConfigured(
            "EMAIL_HOST must be set when DEBUG=False and using the SMTP email backend. "
            "Add EMAIL_HOST to your .env file (e.g. smtp.sendgrid.net, smtp.mailgun.org). "
            "See DEPLOY.md for email provider configuration."
        )

# Public base URL used to build links inside emails.
# In development: http://127.0.0.1:8000
# In production:  https://yourdomain.com  (no trailing slash)
SITE_URL = os.getenv("SITE_URL", "http://127.0.0.1:8000").rstrip("/")

# Django admin mount point — change via ADMIN_URL env var to obscure the default path.
# Always normalised to end with exactly one "/".
_raw_admin_url = os.getenv("ADMIN_URL", "admin/").strip().strip("/")
ADMIN_URL = (_raw_admin_url or "admin") + "/"

# ===============================
# 🔐 CSRF / Proxy
# ===============================
_domain_csrf = [f"https://{DOMAIN}", f"https://www.{DOMAIN}"] if DOMAIN else []
_extra_csrf  = [o.strip() for o in os.getenv("CSRF_TRUSTED_ORIGINS_EXTRA", "").split(",") if o.strip()]

CSRF_TRUSTED_ORIGINS = [
    "http://127.0.0.1:8000",
    "http://localhost:8000",
    "http://0.0.0.0:8000",
    "https://localhost",
    "https://127.0.0.1",
    "https://*.ngrok-free.dev",
    "https://*.ngrok-free.app",
] + _domain_csrf + _extra_csrf
# Trust X-Forwarded-Proto from upstream proxy (nginx, ngrok, Render, etc.)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True

# ── Cookie hardening ──────────────────────────────────────────────────────────
SESSION_COOKIE_SECURE = not DEBUG
LANGUAGE_COOKIE_SECURE = SESSION_COOKIE_SECURE
CSRF_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SAMESITE = "Lax"

# ── HSTS / TLS enforcement ────────────────────────────────────────────────────
# Defaults are all safe for local dev (0 / False).
# In production set SECURE_HSTS_SECONDS=31536000 only after HTTPS is verified
# end-to-end — enabling prematurely will lock users out of HTTP permanently.
SECURE_HSTS_SECONDS            = int(os.getenv("SECURE_HSTS_SECONDS", "0"))
SECURE_HSTS_INCLUDE_SUBDOMAINS = os.getenv(
    "SECURE_HSTS_INCLUDE_SUBDOMAINS", "False"
).strip().lower() in {"1", "true", "yes"}
SECURE_HSTS_PRELOAD            = os.getenv(
    "SECURE_HSTS_PRELOAD", "False"
).strip().lower() in {"1", "true", "yes"}
# Never redirect in DEBUG — avoids breaking local HTTP dev server.
SECURE_SSL_REDIRECT            = (not DEBUG) and os.getenv(
    "SECURE_SSL_REDIRECT", "False"
).strip().lower() in {"1", "true", "yes"}

# ===============================
# 📡 API Keys externas
# ===============================
FINNHUB_API_KEY = os.getenv("FINNHUB_API_KEY", "")
NOWPAYMENTS_API_KEY       = os.getenv("NOWPAYMENTS_API_KEY", "")
NOWPAYMENTS_IPN_SECRET    = os.getenv("NOWPAYMENTS_IPN_SECRET", "")
NOWPAYMENTS_WEBHOOK_URL   = os.getenv("NOWPAYMENTS_WEBHOOK_URL", "")
# Payouts API (separate JWT auth — used for crypto withdrawals)
NOWPAYMENTS_EMAIL         = os.getenv("NOWPAYMENTS_EMAIL", "")
NOWPAYMENTS_PASSWORD      = os.getenv("NOWPAYMENTS_PASSWORD", "")

# Daily withdrawal cap — sum of pending/processing/approved/completed withdrawals
# NEVER enforced (WITHDRAWAL-SECURITY-EXTENSION-01 Design Lock rule 9 — no daily
# cap, by deliberate product decision). Kept only for display purposes in
# _get_daily_withdrawal_used(); do not wire this into a validation gate.
MAX_WITHDRAWAL_DAILY_USD = int(os.getenv("MAX_WITHDRAWAL_DAILY_USD", "1500"))

# WITHDRAWAL-POLICY-CORRECTION-01 — no minimum withdrawal amount as a Money
# Broker policy. The only floor is WithdrawForm.amount_usd's own
# min_value=Decimal("0.01"). If NowPayments enforces a technical per-asset/
# network minimum, that is a provider constraint to surface separately, not
# a fixed Money Broker policy — MIN_WITHDRAWAL_USD is deliberately removed,
# not repurposed.

# ── WITHDRAWAL-SECURITY-EXTENSION-01 ───────────────────────────────────────────
# Wallet-withdrawal-only asset allowlist. Deliberately NOT currencies.py's
# WITHDRAWAL_CURRENCY_MAP — that map is also consumed by the unrelated
# FUNDED_INTERNAL account flow (views.py FUNDED_INTERNAL crypto_currency
# check); editing it would silently change that flow too. This list controls
# ONLY the user-facing Wallet withdrawal form/flow. Format: comma-separated
# currencies.py DB keys. BTC starts disabled — its address validator is fully
# implemented, but NowPayments' real payout support for BTC address formats
# is NOT VERIFIED (Design Lock Correction 1) — enable by adding "btc" here
# once confirmed, no code change required.
WALLET_WITHDRAWAL_ENABLED_ASSETS = [
    a.strip().lower() for a in os.getenv("WALLET_WITHDRAWAL_ENABLED_ASSETS", "usdttrc20").split(",") if a.strip()
]

# Email OTP challenge (withdrawal + address-change) — WithdrawalEmailOTPChallenge
WITHDRAWAL_OTP_EXPIRY_MINUTES         = int(os.getenv("WITHDRAWAL_OTP_EXPIRY_MINUTES", "10"))
WITHDRAWAL_OTP_MAX_ATTEMPTS           = int(os.getenv("WITHDRAWAL_OTP_MAX_ATTEMPTS", "5"))
WITHDRAWAL_OTP_RESEND_COOLDOWN_SECONDS = int(os.getenv("WITHDRAWAL_OTP_RESEND_COOLDOWN_SECONDS", "60"))
# Dedicated HMAC key for WithdrawalEmailOTPChallenge.code_hash — keyed
# hashing so a DB copy alone can't offline-bruteforce the 10^6 code space
# (see withdrawal_otp.py::_get_hash_key()). If unset, falls back to
# SECRET_KEY at hash-computation time, with a warning log — same
# runtime-fallback discipline as TOTP_ENCRYPTION_KEY's _get_fernet()
# above (dev/test convenience; a dedicated key is still preferred and
# should be set in staging/production .env files).
WITHDRAWAL_OTP_HASH_KEY = os.getenv("WITHDRAWAL_OTP_HASH_KEY", "").strip()

# VerifiedWithdrawalWallet — cooldown before a newly-registered/changed
# withdrawal address becomes usable.
WALLET_ADDRESS_CHANGE_COOLDOWN_HOURS = int(os.getenv("WALLET_ADDRESS_CHANGE_COOLDOWN_HOURS", "24"))

# FIX-02A.4 — Payout reconciliation / durable webhook inbox settings.
# A malformed or unsafely-low env value must never crash Django startup
# and must never enable aggressive polling of the provider — clamp to a
# documented safe floor and log a warning instead of raising.
def _payout_reconciliation_int_env(name, default, minimum=None):
    import logging as _logging
    raw = os.getenv(name, "")
    if not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        _logging.getLogger("simulator.payout_reconciliation").warning(
            "[settings] %s=%r is not a valid integer — using default %d", name, raw, default,
        )
        return default
    if minimum is not None and value < minimum:
        _logging.getLogger("simulator.payout_reconciliation").warning(
            "[settings] %s=%d is below the safe minimum (%d) — clamping to %d",
            name, value, minimum, minimum,
        )
        return minimum
    return value


# Aged SUBMITTED -> UNKNOWN. Default derived from the real payout POST
# HTTP timeout (nowpayments.py create_payout_with_token: timeout=30) —
# a 10x margin, not a commercial figure. Floor of 60s (not 30s): another
# worker must never classify a SUBMITTED attempt as aged while the
# original POST could still legitimately be mid-timeout.
PAYOUT_SUBMITTED_AGED_THRESHOLD_SECONDS = _payout_reconciliation_int_env(
    "PAYOUT_SUBMITTED_AGED_THRESHOLD_SECONDS", 300, minimum=60,
)

# WITHDRAWAL-E2E-02G FASE B — a PROCESSING PayoutAttempt with a real
# provider_reference is eligible for active GET reconciliation once it's
# been sitting past this age with no confirming webhook. Owner-decided
# initial value: 600s (10 minutes) — comfortably above the real
# CREATING->WAITING->SENDING->FINISHED cycle observed on WR18 (~3
# minutes end to end), so this never races a payout that is still
# legitimately in flight. Floor of 60s for the same reason
# PAYOUT_SUBMITTED_AGED_THRESHOLD_SECONDS has one.
PAYOUT_PROCESSING_AGED_RECONCILE_SECONDS = _payout_reconciliation_int_env(
    "PAYOUT_PROCESSING_AGED_RECONCILE_SECONDS", 600, minimum=60,
)

# Durable webhook replay — exponential backoff base/cap and max automatic
# retries before a still-orphan PayoutWebhookEvent moves PENDING -> MANUAL_REVIEW
# (never deleted, never purged, never auto-replayed again — see PayoutWebhookEvent).
PAYOUT_WEBHOOK_REPLAY_BASE_SECONDS = _payout_reconciliation_int_env(
    "PAYOUT_WEBHOOK_REPLAY_BASE_SECONDS", 300, minimum=60,
)
PAYOUT_WEBHOOK_REPLAY_MAX_SECONDS = _payout_reconciliation_int_env(
    "PAYOUT_WEBHOOK_REPLAY_MAX_SECONDS", 21600, minimum=PAYOUT_WEBHOOK_REPLAY_BASE_SECONDS,
)
PAYOUT_WEBHOOK_MAX_AUTO_RETRIES = _payout_reconciliation_int_env(
    "PAYOUT_WEBHOOK_MAX_AUTO_RETRIES", 10, minimum=1,
)
# Only RESOLVED PayoutWebhookEvent rows are ever retention-eligible — same
# 30-day figure already used by cleanup-audit-log-daily, not a new policy.
PAYOUT_WEBHOOK_EVENT_RESOLVED_RETENTION_DAYS = _payout_reconciliation_int_env(
    "PAYOUT_WEBHOOK_EVENT_RESOLVED_RETENTION_DAYS", 30, minimum=1,
)

# O.3c-4b — Treasury Execution Recovery. Minimum age (seconds) a
# TreasuryOperationRequest must have spent in EXECUTING, measured from
# its treasury.request_execution_started audit event, before it is
# even considered a candidate for recovery inspection. See O.3c-4
# Fase 0 (approved) for the full design and threshold justification.
TREASURY_EXECUTION_RECOVERY_MIN_AGE_SECONDS = 600

# Guard: NOWPAYMENTS_IPN_SECRET must be set in production so that deposit and
# withdrawal callbacks cannot be spoofed. Skipped during `manage.py test`.
if not DEBUG and not NOWPAYMENTS_IPN_SECRET:
    if not _IN_TEST_RUN:
        raise ImproperlyConfigured(
            "NOWPAYMENTS_IPN_SECRET must be set when DEBUG=False. "
            "Without it, any attacker can spoof deposit and withdrawal callbacks. "
            "Add NOWPAYMENTS_IPN_SECRET to your .env file."
        )

# ===============================
# 🔭 Observability — Sentry
# ===============================
SENTRY_DSN         = os.getenv("SENTRY_DSN", "").strip()
SENTRY_ENVIRONMENT = os.getenv("SENTRY_ENVIRONMENT", "development" if DEBUG else "production")
SENTRY_RELEASE     = os.getenv("SENTRY_RELEASE", "")  # e.g. git SHA injected by CI

if SENTRY_DSN:
    from simulator.observability import init_sentry
    init_sentry(
        dsn=SENTRY_DSN,
        environment=SENTRY_ENVIRONMENT,
        release=SENTRY_RELEASE or None,
    )
# Pending/static spread parity: staged rollout only. Existing behaviour remains
# default; never enable before reviewing outstanding orders and fee disclosures.
PENDING_ORDER_SPREAD_FEE_ENABLED = os.getenv("PENDING_ORDER_SPREAD_FEE_ENABLED", "false").strip().lower() in {"1", "true", "yes"}

# Optional rollout. Activate after the new migration and dependencies are installed.
INTERACTIVE_SESSION_ENABLED = os.getenv("INTERACTIVE_SESSION_ENABLED", "false").lower() == "true"
INTERACTIVE_SESSION_SECONDS = int(os.getenv("INTERACTIVE_SESSION_SECONDS", "60"))
LOGIN_PASSKEYS_ENABLED = os.getenv("LOGIN_PASSKEYS_ENABLED", "false").lower() == "true"
PASSKEY_RP_ID = os.getenv("PASSKEY_RP_ID", "moneybrokersglobal.com")
PASSKEY_ORIGINS = [s.strip() for s in os.getenv("PASSKEY_ORIGINS", "https://moneybrokersglobal.com,https://www.moneybrokersglobal.com").split(",") if s.strip()]

# Optional Lumayra adapter: explicit activation and commercial quote required.
LUMA_PAYMENTS_ENABLED = os.getenv('LUMA_PAYMENTS_ENABLED', 'false').lower() == 'true'
LUMA_API_BASE = os.getenv('LUMA_API_BASE', '')
LUMA_API_KEY = os.getenv('LUMA_API_KEY', '')
LUMA_WEBHOOK_SECRET = os.getenv('LUMA_WEBHOOK_SECRET', '')
LUMA_PROJECT_SLUG = os.getenv('LUMA_PROJECT_SLUG', '')
LUMA_USD_PER_USDT = os.getenv('LUMA_USD_PER_USDT', '0')
LUMA_FEE_PERCENT = os.getenv('LUMA_FEE_PERCENT', '-1')

# New crypto positions opt in explicitly; historical snapshots are never changed.
CRYPTO_SPOT_TERMS_V2_ENABLED = os.getenv("CRYPTO_SPOT_TERMS_V2_ENABLED", "false").lower() == "true"

ETH_AVAILABLE_MARGIN_V3_ENABLED = os.environ.get("ETH_AVAILABLE_MARGIN_V3_ENABLED", "false").lower() == "true"

# Phase-one watchlist terms: opt-in for new fills only, no historical backfill.
WATCHLIST_TERMS_V4_ENABLED = os.getenv('WATCHLIST_TERMS_V4_ENABLED', 'false').lower() == 'true'

# Local opt-in; existing positions keep their recorded terms.
WATCHLIST_EXPANSION_TERMS_V5_ENABLED = os.getenv('MONEY_WATCHLIST_EXPANSION_TERMS_V5_ENABLED', '') == '1'

# New sixteen-symbol batch: explicit opt-in, no historical backfill.
CRYPTO_SIX_ENABLED = os.getenv('MONEY_CRYPTO_SIX_ENABLED', '') == '1'
FX_ELEVEN_ENABLED = os.getenv('MONEY_FX_ELEVEN_ENABLED', '') == '1'
WATCHLIST_SIXTEEN_ENABLED = os.getenv('MONEY_WATCHLIST_SIXTEEN_ENABLED', '') == '1'

# The PAMM demonstration is available only in local development.
PAMM_ENABLED = APP_ENV == "development" and os.getenv("PAMM_ENABLED", "false").strip().lower() in {"1", "true", "yes"}

LUMA_ETHEREUM_DEPOSITS_ENABLED = os.getenv('LUMA_ETHEREUM_DEPOSITS_ENABLED', '0') == '1'
LUMA_ETHEREUM_RECEIVING_READY = os.getenv('LUMA_ETHEREUM_RECEIVING_READY', '0') == '1'
LUMA_USD_PER_USDC = os.getenv('LUMA_USD_PER_USDC', '0')

# Configuration for local copies only. Deployment keeps its own configuration.
if APP_ENV == "development":
    PAMM_DEMO_ACCOUNTS_DIR = BASE_DIR/".local/pamm/perfiles"
    PAMM_CATALOG_SIGNUP_FILE = BASE_DIR/".local/pamm/catalogo.json"
    PAMM_STAFF_CONFIG = BASE_DIR/".local/pamm/staff.json"
    PAMM_OWNER_REPORT_DIR = BASE_DIR/".local/pamm/informes"
