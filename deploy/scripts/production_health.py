"""Private production probe. Run under the service identity. No public endpoint."""
import argparse
import json
import logging
import math
import os
from pathlib import Path
import subprocess
import sys

FLAGS = ("APP_ENV", "DEBUG", "LOAD_TEST_MODE", "SECURE_HSTS_SECONDS",
         "SECURE_HSTS_INCLUDE_SUBDOMAINS", "SECURE_HSTS_PRELOAD", "SECURE_SSL_REDIRECT")
SERVICES = ("daphne", "celery-worker", "celery-beat", "money-pamm-web-http")


def flags(unit):
    pid = int(subprocess.check_output(
        ["/usr/bin/systemctl", "show", unit, "-p", "MainPID", "--value"], timeout=4))
    if pid <= 1:
        raise ValueError("inactive")
    # Only the non-sensitive deployment flags are retained.
    keys = {s.encode() for s in FLAGS}
    return {k.decode(): v.decode("ascii") for item in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
            for k, _, v in [item.partition(b"=")] if k in keys}


def freshness(signal):
    age = signal.age_seconds
    if signal.status not in ("fresh", "ok") or age is None or not math.isfinite(age):
        return "alert"
    if not 0 <= age <= signal.stale_after_seconds:
        return "alert"
    return int(age)


def signals():
    from django.conf import settings
    from django.db import connection, transaction
    import redis
    from simulator.backup_monitoring import inspect_backup_staleness
    from simulator.offsite_monitoring import inspect_offsite_backup_staleness
    from simulator.media_monitoring import inspect_media_backup_staleness
    from simulator.broker_audit import inspect_celery_beat_heartbeat_staleness

    def sql():
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute("SET LOCAL statement_timeout = '4s'")
            cursor.execute("SELECT 1")
            if cursor.fetchone() != (1,):
                raise RuntimeError()
            return "ok", freshness(inspect_celery_beat_heartbeat_staleness())

    result = {}
    try:
        result["postgres"], result["beat_s"] = sql()
    except Exception:
        result["postgres"] = result["beat_s"] = "alert"
    finally:
        connection.close()
    try:
        client = redis.from_url(settings.REDIS_URL, socket_connect_timeout=2, socket_timeout=2)
        result["redis"] = "ok" if client.ping() else "alert"
    except Exception:
        result["redis"] = "alert"
    for name, inspect in (("db_copy_s", inspect_backup_staleness),
                          ("offsite_s", inspect_offsite_backup_staleness),
                          ("media_s", inspect_media_backup_staleness)):
        try:
            result[name] = freshness(inspect())
        except Exception:
            result[name] = "alert"
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--processes", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on -c statement_timeout=4000"
    os.environ["PGCONNECT_TIMEOUT"] = "4"
    os.environ["DJANGO_SETTINGS_MODULE"] = "trx_simulator.settings"
    sys.path.insert(0, str(Path.cwd()))
    from dotenv import dotenv_values
    if args.processes:
        base = dotenv_values(".env", interpolate=False)
        for name in FLAGS:
            os.environ.pop(name, None)
        profiles = {}
        for service in SERVICES:
            initial = flags(service)
            if service == "daphne":
                os.environ.update(initial)
            profile = initial.get("APP_ENV", base.get("APP_ENV", "development"))
            profile = profile if profile in ("production", "staging", "development") else "invalid"
            enabled = [k for k in ("DEBUG", "LOAD_TEST_MODE") if
                       str(initial.get(k, base.get(k, "false"))).lower() not in ("0", "no", "false")]
            profiles[service] = profile
            print(service, profile, "alert" if enabled else "ok", flush=True)
            if enabled or profile == "invalid":
                return 2
    import django
    from django.conf import settings
    settings.LOGGING_CONFIG = None
    django.setup()
    print("Django", django.get_version(), "TLS", settings.SECURE_SSL_REDIRECT,
          "HSTS", int(settings.SECURE_HSTS_SECONDS), "subdomains", settings.SECURE_HSTS_INCLUDE_SUBDOMAINS,
          "preload", settings.SECURE_HSTS_PRELOAD, flush=True)
    report = signals()
    print(json.dumps(report, sort_keys=True), flush=True)
    if ((args.processes and set(profiles.values()) != {"production"}) or "alert" in report.values() or settings.DEBUG or settings.LOAD_TEST_MODE or
            not settings.SESSION_COOKIE_SECURE or not settings.CSRF_COOKIE_SECURE or
            settings.APP_ENV != "production"):
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print("ALERT", type(error).__name__)
        sys.exit(2)
