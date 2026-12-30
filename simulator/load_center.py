"""Only aggregate evidence from an offline drill. No runner or account access here."""
import csv
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST

from .backup_evidence import read, stamp
from .permission_levels import is_owner_root
from .recovery_center import BAD, permitted

REPORT = Path(__file__).with_name("load_evidence.json")
DRAFT = Path("/opt/trx_sim/.money-capacity-targets")
LABELS = {
    "ready": "Gráfico listo", "watch": "Lista de precios", "tick": "Entrega de precio",
    "open": "Apertura confirmada", "lock": "Consulta del bloqueo de riesgo",
    "order:close": "Cierre confirmado", "retry": "Reintento de cierre",
    "order:pending:new": "Orden pendiente", "order:pending:cancel": "Cancelación",
    "reconnect": "Reconexión", "wallet": "Cartera", "history": "Historial",
    "queue": "Tarea de prueba", "ping": "Respuesta de Charts", "login": "Acceso de prueba",
}
TITLE = "Centro de Carga y Escalabilidad"


class Targets(forms.Form):
    revision = forms.IntegerField(min_value=0, max_value=2_000_000_000, widget=forms.HiddenInput)
    clients = forms.IntegerField(label="Usuarios simultáneos", required=False, min_value=1, max_value=100000)
    hold = forms.IntegerField(label="Duración (min)", required=False, min_value=1, max_value=1440)
    p95 = forms.IntegerField(label="Apertura p95 (ms)", required=False, min_value=1, max_value=30000)


def draft():
    data = read(DRAFT / "draft.json")
    if not data:
        return dict(revision=0, clients=None, hold=None, p95=None)
    if set(data) != set(Targets.base_fields) | {"edited", "actor"}:
        raise ValueError("Campos de borrador inválidos")
    fields = {k: data[k] for k in Targets.base_fields}
    if (type(fields["revision"]) is not int or fields["revision"] < 1
            or any(v is not None and type(v) is not int for v in fields.values())
            or not Targets(fields).is_valid()):
        raise ValueError("Borrador inválido")
    return fields


def store(values, actor):
    fd = os.open(DRAFT, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    tmp = None
    try:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) & 0o077:
            raise ValueError("Directorio sin protección")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = draft()
        if values["revision"] != current["revision"] or current["revision"] >= 2_000_000_000:
            return False
        row = dict(values, revision=current["revision"]+1, actor=actor, edited=timezone.now().isoformat())
        with tempfile.NamedTemporaryFile(mode="w", dir=DRAFT, delete=False) as f:
            tmp = Path(f.name)
            json.dump(row, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, DRAFT / "draft.json")
        os.fsync(fd)
        return True
    finally:
        os.close(fd)
        if tmp:
            tmp.unlink(missing_ok=True)


def check(ok):
    if not ok:
        raise ValueError("Informe incompleto")


def numeric(v):
    return type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 100_000_000


def evidence(now):
    doc = read(REPORT)
    check(set(doc) == {"sha256", "sample"})
    sample = doc["sample"]
    digest = hashlib.sha256(json.dumps(sample, sort_keys=True, indent=2).encode()+b"\n").hexdigest()
    check(doc["sha256"] == digest)
    check(set(sample) == {"version", "levels", "at", "driver", "goal"})
    check(type(sample["version"]) is int and sample["version"] == 1 and
          re.fullmatch("[0-9a-f]{64}", sample["driver"]))
    check(type(sample["goal"]) is int and 0 <= sample["goal"] <= 30000)
    date = stamp(sample["at"], now)
    stages = sample["levels"]
    check(type(stages) is list and 1 <= len(stages) <= 3)
    prev = 0
    for stage in stages:
        check(set(stage) == {"n", "errors", "verified", "rounds", "hold", "seconds", "cpu", "rss", "redis", "metrics"})
        n, rounds = stage["n"], stage["rounds"]
        check(type(n) is int and prev < n <= 50 and type(rounds) is int and 2 <= rounds <= 4000)
        prev = n
        check(type(stage["errors"]) is int and stage["errors"] == 0 and
              type(stage["verified"]) is int and stage["verified"] == n)
        check(all(numeric(stage[k]) for k in ("hold", "seconds", "cpu", "rss", "redis")))
        check(0 < stage["hold"] <= stage["seconds"] <= 2160 and stage["rss"] > 0 and stage["redis"] > 0)
        metrics = stage["metrics"]
        check(type(metrics) is dict and set(metrics) == set(LABELS))
        special = {"watch": 2*n, "tick": (2+rounds)*n, "wallet": rounds*n, "ping": rounds*n, "queue": rounds}
        for key, values in metrics.items():
            check(type(values) is list and len(values)==5 and type(values[0]) is int
                  and values[0] == special.get(key, n) and all(numeric(x) for x in values[1:])
                  and values[1:]==sorted(values[1:]))
        check(not sample["goal"] or metrics["open"][2] <= sample["goal"])
    peak = stages[-1]
    high = max(1, *(v["metrics"]["open"][2] for v in stages))
    for row in stages:
        row["width"] = round(100*row["metrics"]["open"][2]/high)
        row["details"] = [(label, *row["metrics"][key]) for key, label in LABELS.items()]
    return dict(at=date.strftime("%d/%m/%Y · %H:%M UTC"), digest=digest[:12], driver=sample["driver"][:12],
                levels=stages, peak=peak, total=sum(v["verified"] for v in stages),
                ticks=sum(v["metrics"]["tick"][0] for v in stages),
                clients=peak["n"], streams=2*peak["n"], minutes=int(peak["hold"]//60),
                full=[s["n"] for s in stages] == [10,25,50] and peak["hold"] >= 1800)


def comparison(values, peak):
    items = [
        ("Usuarios simultáneos", values["clients"], peak["n"], "", False),
        ("Tiempo sostenido", values["hold"], int(peak["hold"]//60), " min", False),
        ("Apertura p95", values["p95"], peak["metrics"]["open"][2], " ms", True),
    ]
    for name, goal, actual, unit, maximum in items:
        status = "Sin definir" if goal is None else (
            "Dentro del objetivo" if (actual <= goal if maximum else actual >= goal) else "Revisar")
        yield (name, goal, actual, unit, status)


@never_cache
@require_GET
def center(request):
    if not permitted(request):
        raise PermissionDenied
    context = {**admin.site.each_context(request), "title": TITLE}
    try:
        context["lab"] = evidence(timezone.now())
    except BAD:
        context["invalid"] = True
    try:
        values = draft()
        context["revision"] = values["revision"]
        if is_owner_root(request.user):
            context["form"] = Targets(initial=values)
        if "lab" in context:
            context["goals"] = list(comparison(values, context["lab"]["peak"]))
    except BAD:
        context["draft_error"] = True
    return render(request, "admin/load_center.html", context)


@never_cache
@require_POST
@csrf_protect
def save(request):
    if not permitted(request) or not is_owner_root(request.user):
        raise PermissionDenied
    form = Targets(request.POST)
    keys = set(Targets.base_fields)
    if (set(request.POST)-{"csrfmiddlewaretoken"} != keys or request.FILES or
            any(len(request.POST.getlist(k)) != 1 for k in keys) or not form.is_valid()):
        return HttpResponse("Revisa los límites y los campos del borrador.", status=400)
    try:
        if not store(form.cleaned_data, request.user.pk):
            return HttpResponse("Otra persona cambió el borrador. Vuelve a abrir el panel.", status=409)
    except BAD:
        return HttpResponse("Borrador no disponible.", status=503)
    return HttpResponseRedirect(reverse("admin:money_capacity_center")+"#objetivos")


@never_cache
@require_GET
def export(request):
    if not permitted(request):
        raise PermissionDenied
    try:
        data = evidence(timezone.now())
    except BAD:
        return HttpResponse("Informe no verificable.", status=503)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="money-carga-interna.csv"'
    response.write("\ufeff")
    table = csv.writer(response)
    table.writerow(["Entorno","Inicio","Informe","Usuarios","Tiempo sostenido (s)","Métrica",
                    "Muestras","p50 ms","p95 ms","p99 ms","Máximo ms","CPU %","RSS MiB",
                    "Redis MiB","Cierres conciliados","Errores"])
    for stage in data["levels"]:
        for detail in stage["details"]:
            table.writerow(["Laboratorio aislado", data["at"], data["digest"], stage["n"], stage["hold"],
                            *detail, stage["cpu"], stage["rss"], stage["redis"], stage["verified"], stage["errors"]])
    return response
