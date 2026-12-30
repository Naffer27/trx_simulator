"""Run locally from systemd. Fixed loopback targets. Never consume a queue."""
import base64
import hashlib
import http.client
import logging
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

DOMAIN = "moneybrokersglobal.com"


def system(*args):
    return subprocess.check_output(["/usr/bin/systemctl", *args], timeout=3, text=True).strip()


def web(host, path, ws=False):
    key = base64.b64encode(os.urandom(16)).decode()
    headers = ["GET " + path + " HTTP/1.1", "Host: " + host]
    if ws:
        headers.extend(["Connection: Upgrade", "Upgrade: websocket", "Sec-WebSocket-Version: 13",
                        "Origin: https://" + host, "Sec-WebSocket-Key: " + key])
    else:
        headers.append("Connection: close")
    ctx = ssl.create_default_context()
    with socket.create_connection(("127.0.0.1", 443), timeout=3) as raw:
        with ctx.wrap_socket(raw, server_hostname=host) as sock:
            days = int((ssl.cert_time_to_seconds(sock.getpeercert()["notAfter"]) - time.time()) // 86400)
            sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode())
            with http.client.HTTPResponse(sock) as reply:
                reply.begin()
                if ws:
                    accept = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                    ok = (reply.status == 101 and reply.getheader("Upgrade", "").lower() == "websocket"
                          and reply.getheader("Sec-WebSocket-Accept") == base64.b64encode(accept).decode())
                elif host == DOMAIN:
                    ok = reply.status == 200
                else:
                    dst = urlsplit(reply.getheader("Location", ""))
                    ok = (reply.status == 302 and dst.path == "/login/" and
                          (not dst.netloc or (dst.hostname == host and dst.scheme == "https")))
                return ["ok" if ok else "down", "HTTP " + str(reply.status)], days


def quote(symbol, ttls, source, now, expected=False):
    # Indicative FX weekend. No subscription is ever started by this check.
    ny = now.astimezone(ZoneInfo("America/New_York"))
    if symbol == "EURUSD" and (ny.weekday() == 5 or (ny.weekday() == 4 and ny.hour >= 17)
                              or (ny.weekday() == 6 and ny.hour < 17)):
        return ["closed", "Fin de semana FX"]
    if min(ttls) > 0 and source and source != b"sim":
        return ["ok", "TTL " + str(min(ttls)) + " s"]
    if max(ttls) == -2 and not expected:
        return ["idle", "Sin cotización en caché"]
    return ["warn", "Vencida o sin fuente válida"]


def read_private(rows, now):
    from deploy.scripts.production_health import signals
    from django.conf import settings
    import redis
    from simulator.watch_state import utc
    for key, val in signals().items():
        good = val == "ok" or type(val) is int
        rows[key] = ["ok" if good else "down", str(val) + " s" if type(val) is int else ""]
    r = redis.from_url(settings.REDIS_URL, socket_timeout=2, socket_connect_timeout=2)
    pending = sum(r.llen(q) for q in ("celery", "celery\x06\x163", "celery\x06\x166", "celery\x06\x169"))
    rows["queue"] = ["warn" if pending >= 100 else "ok", str(pending) + " en espera"]
    for symbol, key in (("BTCUSD", "btc"), ("EURUSD", "eur")):
        pipe = r.pipeline(transaction=False)
        for part in ("bid", "ask", "source"):
            pipe.ttl(f"trx:price:{part}:{symbol}")
        pipe.get("trx:price:source:" + symbol)
        *ttls, source = pipe.execute()
        rows[key] = quote(symbol, ttls, source, utc(now), os.getenv("WATCH_EXPECT_" + symbol) == "1")


def collect(now, since):
    from simulator import watch_state as w
    rows = w.job_status(now, since)
    services = {"nginx": "nginx", "daphne": "daphne", "worker": "celery-worker",
                "scheduler": "celery-beat", "pamm": "money-pamm-web-http"}
    for key, service in services.items():
        try:
            rows[key] = ["ok" if system("show", service, "-p", "ActiveState", "--value") == "active"
                         else "down", ""]
        except Exception:
            rows[key] = ["unknown", ""]
    try:
        stamp = int(system("show", "money-aml", "-p", "ExecMainExitTimestampMonotonic", "--value"))
        age = int(time.monotonic() - stamp / 1000000)
        ok = (stamp > 0 and 0 <= age <= 1500 and system("is-active", "money-aml.timer") == "active"
              and system("show", "money-aml", "-p", "Result", "--value") == "success")
        rows["aml"] = ["ok" if ok else "down", str(age) + " s" if stamp else ""]
    except Exception:
        rows["aml"] = ["unknown", ""]
    disk = shutil.disk_usage(w.ROOT)
    pct = disk.free / disk.total * 100
    rows["disk"] = ["down" if pct < 5 else "warn" if pct < 15 else "ok", f"{pct:.1f} %"]
    for key, host, url, tls in (("money", DOMAIN, "/api/health/", "tls"),
                                ("charts", "charts." + DOMAIN, "/dashboard/v2/", "charts_tls"),
                                ("ws", "charts." + DOMAIN, "/ws/health/", None)):
        try:
            rows[key], days = web(host, url, key == "ws")
            if tls:
                rows[tls] = ["warn" if days < 14 else "ok", str(days) + " días"]
        except Exception:
            rows[key] = ["down", "Sin respuesta válida"]
    try:
        import django
        from django.conf import settings
        settings.LOGGING_CONFIG = None
        settings.EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"
        django.setup()
        read_private(rows, now)
    except Exception:
        pass  # Absent checks become unknown, including failed Django startup.
    return {key: rows.get(key, ["unknown", "Sin lectura"]) for key in w.LABELS if key != "observer"}


def main():
    sys.path.insert(0, str(Path.cwd()))
    logging.disable(logging.CRITICAL)
    os.environ.update(PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=4000",
                      PGCONNECT_TIMEOUT="4", DJANGO_SETTINGS_MODULE="trx_simulator.settings", SENTRY_DSN="")
    from simulator import watch_state as w
    started = int(time.time())
    rows = collect(started, w.load()["since"] or started)
    with w.editing() as state:
        w.ingest(state, rows, int(time.time()))


if __name__ == "__main__":
    main()
