"""Read-only panels and explicit internal actions. There is no delivery switch."""
import time

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST

from . import recovery_center, watch_state as w
from .permission_levels import is_ops_admin, is_owner_root

BAD = (OSError, ValueError, KeyError, TypeError, OverflowError, AttributeError, IndexError, RecursionError)
WINDOWS = ("00–08", "08–16", "16–24")


def date(t):
    return w.utc(t).strftime("%d/%m/%Y · %H:%M:%S") if t else "Sin lectura"


def incident_label(key):
    scope, name = key.split("/")
    if scope not in w.SCOPES:
        raise ValueError()
    return scope + " · " + w.LABELS[name]


def render_state(s, now):
    age = now - s["at"]
    fresh = bool(s["at"] and 0 <= age <= w.SILENCE)
    counts = {"faults": 0, "waiting": 0, "idle": 0}
    rows = []
    for key, title in w.LABELS.items():
        if key == "observer":
            continue
        code, value = s["rows"].get(key, ["unknown", ""])
        if code in ("warn", "down", "unknown"):
            counts["faults"] += 1
        if code in ("waiting", "idle"):
            counts[code] += 1
        rows.append((title, code if fresh else "unknown", w.CODES[code] if fresh else "Sin señal",
                     value if fresh else ""))
    cases = []
    for c in sorted(s["cases"].values(), key=lambda item: item["start"], reverse=True):
        cases.append(dict(number=c["id"], name=incident_label(c["key"]), severity=w.CODES[c["severity"]],
                          opened=date(c["start"]), ack=c["ack"], recovered=c["recovered"],
                          duration=max(0, (c["recovered"] or now)-c["start"]),
                          post=c["pair"][int(c["escalated"])] if c["pair"] else "Sin turno"))
    turns = [(i, w.DAYS[i // 3], WINDOWS[i % 3], value) for i, value in enumerate(s["rota"])]
    events = [(date(t), w.EVENTS[e], incident_label(key) if key else "Guardias", number, by)
              for t, e, key, number, by in reversed(s["log"])]
    exercise = [(t, w.EVENTS[e], incident_label(key), number, role)
                for t, e, key, number, role in s["exercise"]]
    current = s["rota"][w.slot(now)]
    summary = {"fresh": fresh, "age_s": age if s["at"] and age >= 0 else None, **counts,
               "open": len(cases), "gaps": s["rota"].count("")}
    return dict(**summary, metrics=summary, last=date(s["at"]), signals=rows, cases=cases, events=events,
                turns=turns, pair=" / ".join(current), minutes=s["minutes"], revision=s["revision"],
                exercise=exercise, pairs=[a+b for a in w.ROLES for b in w.ROLES if a != b],
                times=(5, 10, 15, 30), limit=w.SILENCE)


def snapshot():
    now = int(time.time())
    try:
        return render_state(w.load(), now)
    except BAD:
        return dict(render_state(w.initial(), now), unavailable=True)


def indicators():
    return snapshot()["metrics"]


@never_cache
@require_GET
def center(request):
    if not recovery_center.permitted(request):
        raise PermissionDenied
    return render(request, "admin/watch_center.html", {
        **admin.site.each_context(request), "title": "Centro 24/7 · Monitorización y guardias",
        "wc": snapshot(), "owner": is_owner_root(request.user), "operator": is_ops_admin(request.user),
    })


@never_cache
@require_POST
@csrf_protect
def manage(request):
    if not recovery_center.permitted(request) or not is_ops_admin(request.user):
        raise PermissionDenied
    data = request.POST
    action = data.get("action")
    if action in ("rota", "drill") and not is_owner_root(request.user):
        raise PermissionDenied
    actor = "Admin #" + str(request.user.pk)
    try:
        with w.editing() as s:
            now = int(time.time())
            if action == "rota":
                w.plan(s, [data["turn" + str(i)] for i in range(21)], int(data["minutes"]),
                       int(data["revision"]), actor, now)
            elif action == "drill" and data["scope"] in ("REAL", "DEMO"):
                s["exercise"] = w.drill(s["minutes"], data["scope"])
                w.log(s, now, "drill", by=actor)
            elif action in ("ack", "close"):
                w.operate(s, data["number"], action, actor, now)
            else:
                raise ValueError()
    except BAD:
        return HttpResponse("No se guardó el cambio. Actualiza el centro y revisa los datos.", status=409)
    return redirect("admin:money_watch_center")
