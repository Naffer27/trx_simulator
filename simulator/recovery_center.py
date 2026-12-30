"""Operations only. This module has no backup, restore or filesystem write actions."""
from pathlib import Path

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import staff_access
from .backup_evidence import failure, marker, read, stamp
from .backup_monitoring import inspect_backup_staleness
from .media_monitoring import inspect_media_backup_staleness
from .offsite_monitoring import inspect_offsite_backup_staleness
from .permission_levels import is_ops_admin
from .two_factor import totp_session_verified

LAB = Path("/var/lib/money-recovery/summary.json")
REVIEW = Path("/etc/money-recovery/review.json")
JOBS = (
    ("backup", "PostgreSQL local", inspect_backup_staleness),
    ("offsite", "PostgreSQL remoto", inspect_offsite_backup_staleness),
    ("media_backup", "Archivos", inspect_media_backup_staleness),
)
LABELS = {
    "retention": "Revisar retención", "missing": "Sin registro", "invalid": "Registro inválido", "failed": "Falló el último intento",
    "stale": "Copia atrasada", "empty": "Sin archivos", "depleted": "Faltan más de la mitad",
    "unlinked": "Revisar origen", "pending": "Esperando envío", "not_configured": "Sin configurar",
    "ok": "Al día", "fresh": "Al día", "legacy": "Huella de origen pendiente",
}
REVIEWS = {
    "retention": "Retención local y remota comprobada",
    "isolated": "Copia independiente del VPS",
    "encryption": "Cifrado y acceso restringido",
    "immutable": "Protección contra borrado",
    "keys": "Recuperación separada de claves",
    "roles": "Roles, configuración y servicios",
    "coverage": "Cobertura de Money, PAMM y Luma",
    "restore": "Ensayo integral desde el destino externo",
}
BAD = (OSError, TypeError, KeyError, ValueError, OverflowError, RecursionError, AttributeError)


def can_view(user):
    return (user.is_authenticated and user.is_active and user.is_staff and
            (user.has_perm("simulator.can_view_ops") or is_ops_admin(user)))


def permitted(request):
    return bool(request and can_view(request.user) and totp_session_verified(request) and
                (not staff_access.enforced() or staff_access.fresh_session(request.user, request.session)))


def show(t):
    return t.strftime("%d/%m/%Y · %H:%M") if t else "Sin registro"


def row(key, name, inspect, now):
    data = {"id": key, "name": name, "success": "Sin registro", "attempt": "Sin registro", "note": ""}
    status = "invalid"
    try:
        ok = marker(key + "_success")
        at = stamp(ok.get("timestamp_utc"), now) if ok else None
        failed = failure(key, now)
        data["success"] = show(at)
        data["attempt"] = show(max(filter(None, (at, failed)), default=None))
        status = inspect().status
        if failed and (not at or failed >= at):
            status = "failed"
        if key == "offsite" and ok:
            if ok.get("source_timestamp_utc"):
                data["note"] = "Origen · " + show(stamp(ok["source_timestamp_utc"], now))
            if status == "fresh" and not marker("backup_success").get("sha256"):
                status = "legacy"
        if key == "media_backup" and type(ok.get("file_count")) is int:
            data["note"] = f'{ok["file_count"]:,} archivos'
            if ok["file_count"] == 0 and status == "fresh":
                status = "empty"
        if key == "backup" and type(ok.get("keep_backups")) is int:
            inventory = marker("backup_inventory")
            limit = ok["keep_backups"]
            retained = inventory.get("retained")
            if (inventory.get("timestamp_utc") != ok.get("timestamp_utc") or
                    inventory.get("limit") != limit or type(retained) is not int or not 0 < retained <= limit):
                if status == "ok":
                    status = "retention"
            else:
                data["note"] = f"Conservadas · {retained} de {limit}"
    except BAD:
        status = "invalid"
    state = "ok" if status in ("fresh", "ok") else "wait" if status in ("pending", "legacy") else "alert"
    return dict(data, state=state, label=LABELS.get(status, "Revisar indicador"))


def laboratory(now):
    try:
        runs = read(LAB).get("runs", [])
        if not isinstance(runs, list) or not 1 <= len(runs) <= 12:
            raise ValueError
        history = []
        previous = now
        for run in runs:
            at = stamp(run["at"], previous)
            previous = at
            if type(run["ok"]) is not bool or type(run["seconds"]) is not int or not 0 <= run["seconds"] <= 3600:
                raise ValueError
            history.append(dict(at=show(at), passed=run["ok"], duration=run["seconds"]))
        if not history[0]["passed"]:
            return "Falló el ensayo", history
        if (now-stamp(runs[0]["at"], now)).total_seconds() > 8*86400:
            return "Ensayo vencido", history
        return "Ensayo correcto", history
    except BAD:
        return "Sin ensayo vigente", []


def review(now):
    # An operator attests only controls with independent evidence. Expire after 90 days.
    verified = set()
    try:
        info = read(REVIEW, root_owned=True)
        for key in REVIEWS:
            try:
                if (now-stamp(info[key], now)).total_seconds() <= 90*86400:
                    verified.add(key)
            except BAD:
                continue
    except BAD:
        pass
    return [{"label": label, "ok": key in verified} for key, label in REVIEWS.items()]


def snapshot():
    now = timezone.now()
    rows = [row(*job, now) for job in JOBS]
    lab, runs = laboratory(now)
    controls = review(now)
    alerts = sum(r["state"] == "alert" for r in rows) + int(lab != "Ensayo correcto")
    return dict(rows=rows, alerts=alerts, lab=lab, runs=runs, checked=show(now),
                pending=sum(not r["ok"] for r in controls), controls=controls)


def metrics():
    snap = snapshot()
    return {"alerts": snap["alerts"], "jobs": {r["id"]: r["state"] for r in snap["rows"]},
            "lab_ok": snap["lab"] == "Ensayo correcto", "checks_pending": snap["pending"]}


@never_cache
@require_GET
def center(request):
    if not permitted(request):
        raise PermissionDenied
    from .disaster import context
    return render(request, "admin/recovery_center.html", {
        "dr": context(request.user),
        **admin.site.each_context(request), "title": "Centro de Respaldos y Recuperación",
        "rc": snapshot(), "full": True,
    })
