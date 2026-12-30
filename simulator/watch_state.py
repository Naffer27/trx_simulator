"""Private technical state. No database, message broker or delivery client."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1] / ".money-watch46"
SILENCE = 180
LABELS = {
    "money": "Money · HTTPS", "charts": "Charts · entrada protegida",
    "tls": "Certificado Money", "charts_tls": "Certificado Charts",
    "ws": "Charts · WebSocket de prueba", "nginx": "Nginx", "daphne": "Daphne",
    "postgres": "PostgreSQL · lectura", "redis": "Redis", "queue": "Cola Celery",
    "worker": "Trabajador Celery", "scheduler": "Planificador Celery", "beat_s": "Pulso ejecutado",
    "db_copy_s": "Copia local", "offsite_s": "Copia externa", "media_s": "Copia de archivos",
    "disk": "Disco disponible", "pamm": "Web PAMM", "aml": "Ciclo AML",
    "risk": "Monitor de riesgo", "treasury": "Control de demoras de Tesorería",
    "payments": "Conciliación de pagos", "delays": "Nuevas demoras de Tesorería",
    "btc": "BTC/USD · caché bajo demanda", "eur": "EUR/USD · caché bajo demanda",
    "observer": "Silencio del monitor",
}
JOBS = {"simulator.observe_broker_risk_alerts": ("risk", 900),
        "simulator.observe_treasury_stuck_executions": ("treasury", 1500),
        "simulator.reconcile_unknown_payouts": ("payments", 1500)}
CODES = {"ok": "Correcto", "warn": "Revisar", "down": "Crítico", "closed": "Mercado cerrado",
         "unknown": "Sin señal", "idle": "Sin muestra", "waiting": "Primer ciclo"}
SCOPES = ("Común", "REAL", "DEMO")
DAYS = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo")
ROLES = ("A", "B", "C", "D")
EVENTS = {"open": "Apertura", "ack": "Acuse", "retry": "Reintento simulado",
          "handoff": "Relevo simulado", "notice": "Aviso simulado", "recovery": "Recuperación simulada",
          "close": "Cierre", "gap": "Sin cobertura", "reopen": "Recaída", "rota": "Calendario actualizado",
          "worse": "Sube la gravedad", "failed": "Fallo de entrega simulado", "drill": "Simulacro completado"}


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc)


def slot(ts):
    date = utc(ts)
    return date.weekday() * 3 + date.hour // 8


def initial():
    return {"v": 1, "at": 0, "since": 0, "rows": {}, "cases": {}, "log": [], "exercise": [],
            "rota": [""] * 21, "minutes": 10, "revision": 0}


def directory():
    info = ROOT.lstat()
    if (not stat.S_ISDIR(info.st_mode) or ROOT.resolve() != ROOT or info.st_uid != os.geteuid()
            or info.st_mode & 0o077):
        raise ValueError("Directorio privado no disponible")
    return ROOT


def read(name):
    fd = os.open(directory() / name, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                or info.st_nlink != 1 or info.st_size > 300000):
            raise ValueError("Estado privado inválido")
        return json.load(f)


def write(name, value):
    root = directory()
    with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False) as f:
        try:
            json.dump(value, f, separators=(",", ":"), allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, root / name)
        finally:
            Path(f.name).unlink(missing_ok=True)


def load():
    try:
        data = read("state.json")
    except FileNotFoundError:
        return initial()
    if data["v"] != 1 or data.keys() != initial().keys() or len(data["rota"]) != 21:
        raise ValueError("Formato incompatible")
    return data


@contextmanager
def editing():
    fd = os.open(directory() / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = load()
        yield state
        write("state.json", state)
    finally:
        os.close(fd)


def job_done(name, success, result):
    if name not in JOBS:
        return
    key, _ = JOBS[name]
    record = {"at": int(time.time()), "success": bool(success)}
    if key == "treasury" and success and isinstance(result, dict):
        record["raised"] = bool(result.get("written") or result.get("escalated"))
    write(key + ".json", record)


def job_status(now, since):
    rows = {}
    for key, limit in JOBS.values():
        try:
            info = read(key + ".json")
            age = now - int(info["at"])
            status = "ok" if info["success"] is True and 0 <= age <= limit else "down"
            rows[key] = [status, str(age) + " s"]
            if key == "treasury" and status == "ok" and type(info.get("raised")) is bool:
                rows["delays"] = ["warn" if info["raised"] else "ok", "Último ciclo"]
        except FileNotFoundError:
            rows[key] = ["waiting" if 0 <= now - since < limit else "unknown", "Sin pulso"]
        except (OSError, ValueError, TypeError, KeyError):
            rows[key] = ["unknown", "Pulso inválido"]
    rows.setdefault("delays", ["waiting" if rows["treasury"][0] == "waiting" else "unknown", "Sin lectura"])
    return rows


def log(s, now, event, case=None, by=""):
    case = case or {}
    s["log"].append([now, event, case.get("key", ""), case.get("id", ""), by])
    del s["log"][:-250]


def plan(s, turns, minutes, revision, actor, now):
    options = {a + b for a in ROLES for b in ROLES if a != b} | {""}
    if (len(turns) != 21 or not all(p in options for p in turns)
            or minutes not in (5, 10, 15, 30) or revision != s["revision"]):
        raise ValueError("Revisar calendario")
    s.update(rota=turns, minutes=minutes, revision=revision + 1)
    log(s, now, "rota", by=actor)


def sample(s, name, status, now, scope="Común", fail_first=False):
    if scope not in SCOPES or name not in LABELS or status not in CODES:
        raise ValueError("Señal inválida")
    key = scope + "/" + name
    case = s["cases"].get(key)
    if status == "ok":
        if case and not case["recovered"]:
            case["recovered"] = now
            log(s, now, "recovery", case)
        return
    if status in ("closed", "idle", "waiting"):
        return  # A closed market cannot certify recovery.
    if not case or case["recovered"]:
        pair = s["rota"][slot(now)]
        if not case:
            case = {"id": secrets.token_hex(6), "key": key, "start": now}
            s["cases"][key] = case
            log(s, now, "open", case)
        else:
            log(s, now, "reopen", case)
        case.update(ack="", recovered=0, first=now, pair=pair, severity=status,
                    limit=s["minutes"] * 60, retry=False, escalated=False, failed=fail_first)
        log(s, now, ("failed" if fail_first else "notice") if pair else "gap", case, pair[:1])
        return
    if status == "down" and case["severity"] != "down":
        case["severity"] = "down"
        log(s, now, "worse", case)
    if case["ack"]:
        return
    elapsed = now - case["first"]
    if not case["pair"] and s["rota"][slot(now)]:
        case["pair"] = s["rota"][slot(now)]
        log(s, now, "notice", case, case["pair"][0])
    if case["pair"] and case["failed"] and not case["retry"] and elapsed >= 60:
        case["retry"] = True
        log(s, now, "retry", case, case["pair"][0])
    if case["pair"] and elapsed >= case["limit"] and not case["escalated"]:
        case["escalated"] = True
        log(s, now, "handoff", case, case["pair"][1])


def operate(s, number, action, actor, now):
    for key, case in list(s["cases"].items()):
        if case["id"] != number:
            continue
        if action == "ack" and not case["ack"]:
            case["ack"] = actor
        elif action == "close" and case["ack"] and case["recovered"] and 0 <= now - s["at"] <= SILENCE:
            del s["cases"][key]
        else:
            raise ValueError("Acción no disponible")
        log(s, now, action, case, actor)
        return
    raise ValueError("Incidencia pendiente de revisión")


def ingest(s, rows, now):
    previous = s["at"]
    if previous and now < previous:
        raise ValueError("Reloj atrasado")
    if previous and now - previous > SILENCE:
        sample(s, "observer", "down", previous + SILENCE)
    sample(s, "observer", "ok", now)
    for key in sorted(LABELS.keys() - {"observer"}):
        code, value = rows.get(key, ("unknown", ""))
        sample(s, key, code, now)
    s.update(since=s["since"] or now, at=now, rows=rows)


def drill(minutes, scope):
    """Use a separate virtual clock, mailbox and identifiers. No live state."""
    s = initial()
    s.update(rota=["AB"] * 21, minutes=minutes)
    end = minutes * 60 + 180
    for t in (1, 15, 61, 90, end - 120, end - 119):
        sample(s, "observer", "down", t, scope, fail_first=True)
    number = next(iter(s["cases"].values()))["id"]
    operate(s, number, "ack", "B", end - 100)
    sample(s, "observer", "ok", end, scope)
    s["at"] = end
    operate(s, number, "close", "B", end + 15)
    return s["log"]
