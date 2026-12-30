"""Private drill telemetry and draft targets. No restore action or connections to trading."""
from datetime import timezone as utc
import json
import os
from pathlib import Path
import stat
import tempfile

from django import forms
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST

from .backup_evidence import read, stamp
from .permission_levels import is_owner_root
from .recovery_center import BAD, permitted

STATE = Path("/var/lib/money-disaster")
DRAFT = Path("/opt/trx_sim/.money-disaster-targets")
STEPS = {
    "base": "Copia física íntegra", "archive": "Registro continuo de cambios",
    "fence": "Servidor anterior detenido", "restore": "Recuperación al instante elegido",
    "documents": "Tres adjuntos verificados", "ledger": "Saldos, PAMM y pagos conciliados",
    "replay": "Reintentos sin duplicados", "health": "Base recuperada disponible",
}


class Targets(forms.Form):
    revision = forms.IntegerField(min_value=0, max_value=2147483646, widget=forms.HiddenInput)
    rto = forms.IntegerField(required=False, min_value=1, max_value=10080,
                             label="Tiempo para recuperar (RTO, minutos)")
    rpo = forms.IntegerField(required=False, min_value=0, max_value=10080,
                             label="Antigüedad máxima del dato (RPO, minutos)")


def draft():
    doc = read(DRAFT/"draft.json")
    if not doc:
        return dict(revision=0, rto=None, rpo=None)
    for k in ("revision", "rto", "rpo"):
        value = doc[k]
        if k != "revision" and value is None:
            continue
        if type(value) is not int or not (0 if k == "rpo" else 1) <= value <= (2147483646 if k == "revision" else 10080):
            raise ValueError("Invalid draft")
    return {k:doc[k] for k in ("revision", "rto", "rpo")}


def context(user):
    result = {"label": "Sin ensayo vigente", "style": "wait"}
    try:
        values = draft()
        if is_owner_root(user):
            result["form"] = Targets(initial=values)
    except BAD:
        values = {"rto": None, "rpo": None}
        result["unavailable"] = True
    result["values"] = values
    try:
        row = read(STATE/"last.json")
        if not row:
            return result
        now = timezone.now()
        moment = stamp(row["at"], now)
        checks = row["checks"]
        if (type(row["version"]) is not int or row["version"] != 1 or type(row["ok"]) is not bool
                or not isinstance(checks, dict) or set(checks)-STEPS.keys()
                or any(type(v) is not bool for v in checks.values())):
            raise ValueError
        result.update(at=moment.strftime("%d/%m/%Y · %H:%M UTC"),
                      steps=[(name, checks.get(k) is True) for k, name in STEPS.items()])
        if not row["ok"] or not all(checks.get(k) for k in STEPS):
            return dict(result, label="Ensayo incompleto o fallido", style="alert")
        for k in ("rto", "rpo"):
            if type(row[k]) is not int or not 0 <= row[k] <= 600:
                raise ValueError
        result.update(rto=row["rto"], rpo=row["rpo"])
        if (now-moment).total_seconds() > 8*86400:
            return dict(result, label="Ensayo vencido", style="alert")
        if any(values[k] is not None and row[k] > 60*values[k] for k in ("rto", "rpo")):
            return dict(result, label="Fuera del objetivo de prueba", style="alert")
        return dict(result, label="8 controles superados", style="ok")
    except BAD:
        return dict(result, label="Resultado no verificable", style="alert")


def store_draft(values, actor):
    import fcntl
    # Production is Linux. Lock the private directory, never the file being replaced.
    fd = os.open(DRAFT, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) & 0o077:
            raise ValueError("Unprotected state")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = draft()
        if current["revision"] != values["revision"]:
            return False
        data = dict(values, revision=current["revision"]+1, actor=actor,
                    edited=timezone.now().astimezone(utc.utc).isoformat())
        with tempfile.NamedTemporaryFile(mode="w", dir=DRAFT, delete=False) as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, DRAFT/"draft.json")
        os.fsync(fd)
        return True
    finally:
        os.close(fd)


@never_cache
@require_POST
@csrf_protect
def save(request):
    if not permitted(request) or not is_owner_root(request.user):
        raise PermissionDenied
    form = Targets(request.POST)
    if (set(request.POST)-{"revision","rto","rpo","csrfmiddlewaretoken"} or
            any(len(request.POST.getlist(k)) != 1 for k in ("rto", "rpo", "revision")) or not form.is_valid()):
        return HttpResponse("Revisa los minutos y vuelve a intentarlo.", status=400)
    try:
        if not store_draft(form.cleaned_data, request.user.pk):
            return HttpResponse("El borrador cambió. Actualiza el panel.", status=409)
    except BAD:
        return HttpResponse("No se pudo guardar el borrador. Revisa el estado del laboratorio.", status=503)
    return HttpResponseRedirect(reverse("admin:money_recovery_center")+"#desastres")
