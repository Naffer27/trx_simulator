"""Restricted timeline, signed policy changes and minimal, traceable exports."""
import csv
import uuid
from datetime import datetime, time, timedelta, timezone as tz

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db import IntegrityError
from django.db.models import Exists, F, OuterRef, Q
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from . import retention as archive
from .models import AuditLog, BrokerAuditEvent, TradingAccount
from .retention_models import (STREAMS, AuditActivity, AuditBatch, AuditHold, AuditPolicy,
                               AuditRetry, AuditSnapshot)
from .two_factor import totp_session_verified


def allowed(request):
    u = request.user
    return (u.is_active and u.is_staff and u.has_perms(("simulator.view_auditlog",
            "simulator.view_brokerauditevent")) and totp_session_verified(request))


class AuditReadMixin:
    change_list_template = "admin/audit_index.html"

    def changelist_view(self, request, extra_context=None):
        if request.method == "GET" and self.has_view_permission(request):
            archive.activity(request.user.pk, "list", self.model._meta.model_name)
        return super().changelist_view(request, {**(extra_context or {}), "can_open_center": allowed(request)})

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if request.method == "GET" and self.has_view_permission(request):
            archive.activity(request.user.pk, "detail", f"{self.model._meta.model_name}:{object_id}")
        return super().change_view(request, object_id, form_url, extra_context)


SCOPES = (("", "Todos los ámbitos"), ("real", "REAL"), ("demo", "DEMO"),
          ("prop", "Fondeo"), ("general", "General / sin cuenta"))
PAGE = 40


class Search(forms.Form):
    source = forms.ChoiceField(choices=(("", "Ambos registros"),) + STREAMS, required=False)
    scope = forms.ChoiceField(choices=SCOPES, required=False)
    section = forms.ChoiceField(choices=(("", "Historial completo"), ("active", "En línea"),
                                        ("archive", "Archivo verificado")), required=False)
    start = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    ref = forms.CharField(required=False, max_length=80, widget=forms.TextInput(
        attrs={"placeholder": "Ej. retiro:45 o ID de petición"}))
    event = forms.CharField(required=False, max_length=80)
    page = forms.IntegerField(required=False, min_value=1, max_value=250)

    def clean(self):
        d = super().clean()
        if d.get("start") and d.get("end") and d["end"] < d["start"]:
            raise forms.ValidationError("Revise las fechas.")
        if d.get("end") and d["end"].year >= 9999:
            raise forms.ValidationError("Fecha fuera de intervalo.")
        return d


def by_ref(qs, ref, stream, stored):
    if not ref:
        return qs
    prefix = "payload__" if stored else ""
    key, _, number = ref.partition(":")
    expr = Q(request_id=ref)
    if number and number.isascii() and number.isdecimal() and len(number) <= 18:
        value = int(number)
        if key in ("user", "broker"):
            return qs.filter(**{"source_id" if stored else "pk": value}) if key == stream else qs.none()
        if key in ("cuenta", "cliente"):
            field = "account_id" if key == "cuenta" else "user_id"
            return qs.filter(**{prefix + field: value})
        if key in ("retiro", "deposito", "operacion"):
            field = {"retiro": "withdrawal_id", "deposito": "deposit_id", "operacion": "trade_id"}[key]
            detail = prefix + ("detail__" if stream == "user" else "metadata__") + field
            expr = Q(**{detail: value}) | Q(**{detail: str(value)})
            if stream == "broker" and key != "retiro":
                expr |= Q(**{prefix + field: value})
    elif stream == "broker":
        try:
            uid = str(uuid.UUID(ref))
        except ValueError:
            pass
        else:
            expr |= Q(**{prefix + "correlation_id": uid}) | Q(**{prefix + "event_id": uid})
    return qs.filter(expr)


def timeline(d):
    page = d.get("page") or 1
    stop = page * PAGE
    rows = []
    for stream, (model, stamp) in archive.SOURCES.items():
        if d["source"] and d["source"] != stream:
            continue
        for stored in (False, True):
            if d["section"] and stored != (d["section"] == "archive"):
                continue
            scope = d["scope"]
            if stored:
                qs = AuditSnapshot.objects.filter(stream=stream)
                if not d["section"]:
                    qs = qs.filter(~Exists(model.objects.filter(pk=OuterRef("source_id"))))
                if scope:
                    qs = qs.filter(scope=scope)
                order, field, pk = "stamp", "event", "source_id"
            else:
                order, field, pk = stamp, "event_type", "pk"
                qs = model.objects.annotate(kind=F("account__account_type"))
                if scope:
                    types = {"demo": ["DEMO"], "prop": ["CHALLENGE", "FUNDED"],
                             "real": list(TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES)}
                    if scope == "general":
                        qs = qs.filter(Q(kind__isnull=True) | ~Q(kind__in=sum(types.values(), [])))
                    else:
                        qs = qs.filter(kind__in=types[scope])
            if d["event"]:
                qs = qs.filter(**{field + "__istartswith": d["event"]})
            if d["start"]:
                qs = qs.filter(**{order + "__gte": datetime.combine(d["start"], time.min, tz.utc)})
            if d["end"]:
                qs = qs.filter(**{order + "__lt": datetime.combine(d["end"] + timedelta(days=1), time.min, tz.utc)})
            qs = by_ref(qs, d["ref"], stream, stored)
            for item in qs.order_by("-" + order, "-" + pk)[:stop+1]:
                fields = archive.checked(item) if stored else archive.plain(item)
                detail = fields.get("detail") or fields.get("metadata") or {}
                if not isinstance(detail, dict):
                    detail = {}
                item_scope = item.scope if stored else archive.scope_of(item.kind)
                refs = []
                for code, name in (("retiro", "withdrawal_id"), ("deposito", "deposit_id"),
                                   ("operacion", "trade_id"), ("cuenta", "account_id")):
                    n = fields.get(name) or detail.get(name)
                    if n and str(n).isdecimal() and len(str(n)) <= 18:
                        refs.append(f"{code}:{n}")
                rows.append(dict(source=stream, key=fields["id"], date=getattr(item, order),
                                 label=dict(SCOPES)[item_scope], event=fields["event_type"],
                                 actor=fields.get("actor_id") if stream == "broker" else fields["user_id"],
                                 actor_type=fields.get("actor_type", ""), refs=refs,
                                 request_id=fields["request_id"], correlation=fields.get("correlation_id"),
                                 stored=stored, batch=item.batch if stored else None))
    rows.sort(key=lambda r: (r["date"], r["key"], r["source"]), reverse=True)
    selected = rows[stop-PAGE:stop]
    for batch_id in {entry["batch"] for entry in selected if entry["stored"]}:
        batch = AuditBatch.objects.filter(pk=batch_id).first()
        archive.require(batch and batch.verified)
        archive.read_batch(batch)
    return selected, len(rows) > stop


def download(rows):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="auditoria-pagina.csv"'
    def safe(val):
        text = str(val) if val is not None else ""
        return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text
    writer = csv.writer(response)
    writer.writerow(["UTC", "Origen", "ID", "Ámbito", "Evento", "Actor", "Referencias", "Petición", "Correlación", "Archivo"])
    for r in rows:
        writer.writerow(map(safe, [r["date"].isoformat(), r["source"], r["key"], r["label"],
                                   r["event"], r["actor"], " ".join(r["refs"]), r["request_id"],
                                   r["correlation"], r["batch"]]))
    return response


def control(request, action):
    data = request.POST
    reason = data.get("reason", "").strip()
    archive.require(5 <= len(reason) <= 160)
    stream, actor = data.get("stream"), request.user.pk
    if action in ("propose", "approve", "pause"):
        archive.change_policy(stream, actor, int(data.get("days") or 0), reason, int(data["revision"]), action)
    elif action in ("hold", "release"):
        key = int(data["key"])
        archive.require(0 < key < 2**63)
        archive.hold(stream, key, actor, reason, action == "release")
    elif action in ("request_retire", "confirm_retire"):
        archive.require(request.user.is_superuser)
        archive.authorize_retirement(uuid.UUID(data["batch"]), actor, reason, action == "confirm_retire")
    elif action == "retry":
        from django.db import transaction
        with transaction.atomic():
            count = AuditRetry.objects.filter(attempts__gte=5).update(attempts=0, next_try=timezone.now())
            archive.activity(actor, "reschedule", count, reason)
    else:
        raise ValueError()


@require_http_methods(["GET", "POST"])
def center(request):
    if not allowed(request):
        raise PermissionDenied
    u = request.user
    manage = u.has_perm("simulator.manage_audit_center")
    export = u.has_perm("simulator.export_audit_center")
    action = request.POST.get("action") if request.method == "POST" else None
    if request.method == "POST" and action != "csv":
        if not manage:
            raise PermissionDenied
        try:
            control(request, action)
        except (ValueError, KeyError, ObjectDoesNotExist, IntegrityError):
            return HttpResponseBadRequest("Revise la referencia, el motivo, la versión y la segunda firma.")
        messages.success(request, "Solicitud registrada en la bitácora.")
        return redirect("admin:simulator_audit_center")
    form = Search(request.GET)
    if not form.is_valid():
        return HttpResponseBadRequest("Filtros o fechas incorrectos.")
    if action == "csv" and not export:
        raise PermissionDenied
    d = form.cleaned_data
    try:
        rows, more = timeline(d)
    except (ValueError, TypeError, KeyError):
        archive.activity(u.pk, "integrity_error")
        return HttpResponse("Archivo no verificable. Revise el último lote.", status=503)
    archive.activity(u.pk, "csv" if action else "center", archive.digest(request.GET.urlencode()),
                     f"{len(rows)} registros")
    if action:
        return download(rows)
    params = request.GET.copy()
    params.pop("page", None)
    policies = {p.stream: p for p in AuditPolicy.objects.all()}
    return render(request, "admin/audit_center.html", {
        **admin.site.each_context(request), "title": "Centro de Auditoría", "form": form,
        "rows": rows, "more": more, "page": d["page"] or 1, "query": params.urlencode(),
        "manage": manage, "export": export, "health": archive.health(), "streams": STREAMS,
        "policies": [(k, title, policies.get(k)) for k, title in STREAMS],
        "holds": AuditHold.objects.order_by("-pk")[:50],
        "batches": AuditBatch.objects.order_by("-created")[:20],
        "activity_log": AuditActivity.objects.order_by("-pk")[:40],
    })

