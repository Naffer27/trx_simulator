"""Staff-only synthetic exercises and immutable review receipts."""
import json
from decimal import Decimal as D

from django import forms
from django.core.exceptions import PermissionDenied
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.http import Http404, HttpResponseRedirect, JsonResponse
from django.template.context_processors import csrf
from django.contrib.auth.context_processors import auth
from django.contrib.messages.context_processors import messages
from django.template.response import SimpleTemplateResponse
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from .exposure_limits import can_edit
from .financial_stress import SPECS, VERSION, run
from .models import AuditLog

RUN = "demo.stress.run"
REVIEW = "demo.stress.review"
DEFAULTS = dict(symbol="mix", accounts=100, buys=60, balance=500, lots="0.10", leverage=100,
                stop=50, call=100, capital=50000, limit=10000, cash=55000, withdrawals=50,
                cluster=2, network=40, fx=-3, gold=8, btc=-20, spread=10, slip=5)


def number(label, low, high, decimals=2):
    return forms.DecimalField(label=label, min_value=D(str(low)), max_value=D(str(high)),
                              max_digits=14, decimal_places=decimals)


class ScenarioForm(forms.Form):
    symbol = forms.ChoiceField(label="Cartera", choices=[("mix", "Mixta · 3 instrumentos"),
                                                       *((s, s) for s in SPECS)])
    accounts = forms.IntegerField(label="Cuentas", min_value=1, max_value=10000)
    buys = forms.IntegerField(label="Compras", min_value=0, max_value=10000)
    balance = number("Saldo por cuenta · USD", ".01", 10000000)
    lots = number("Lotes por cuenta", ".01", 10)
    leverage = forms.TypedChoiceField(label="Apalancamiento", coerce=int,
                                      choices=[(n, f"1:{n}") for n in (10, 20, 30, 50, 100, 200, 500)])
    stop = number("Stop out · %", 1, 100)
    call = number("Margin call · %", 1, 200)
    cluster = forms.IntegerField(label="Cuentas del mayor cliente", min_value=1, max_value=10000)
    network = forms.IntegerField(label="Cuentas de la mayor red IB", min_value=1, max_value=10000)
    capital = number("Capital propio · USD", ".01", 100000000000)
    limit = number("Pérdida máxima · USD", ".01", 100000000000)
    cash = number("Efectivo para retiros · USD", 0, 100000000000)
    withdrawals = number("Retiros simultáneos · %", 0, 100)
    fx = number("EUR/USD · %", -90, 100, decimals=4)
    gold = number("XAU/USD · %", -90, 100)
    btc = number("BTCUSD · %", -90, 100)
    spread = number("Diferencial · pb", 0, 1000)
    slip = number("Deslizamiento · pb", 0, 1000)

    def clean(self):
        data = super().clean()
        for key in ("buys", "cluster", "network"):
            if data.get(key, 0) > data.get("accounts", 10000):
                self.add_error(key, "Supera el total de cuentas.")
        if data.get("cluster", 0) > data.get("network", 10000):
            self.add_error("cluster", "La red debe incluir al cliente.")
        if data.get("stop", 0) > data.get("call", 200):
            self.add_error("stop", "El cierre no puede superar el nivel de aviso.")
        if data.get("limit", 0) > data.get("capital", 100000000000):
            self.add_error("limit", "La pérdida máxima no puede superar el capital.")
        return data


def encode(values):
    return json.loads(json.dumps(values, cls=DjangoJSONEncoder, allow_nan=False))


def item(pk, lock=False):
    events = AuditLog.objects.filter(event_type=RUN, account_id=None)
    if lock:
        events = events.select_for_update()
    if not pk.isascii() or not pk.isdigit() or len(pk) > 18:
        raise Http404
    try:
        return events.get(pk=int(pk))
    except AuditLog.DoesNotExist:
        raise Http404


def review_of(record):
    return AuditLog.objects.filter(event_type=REVIEW, request_id=str(record.pk), account_id=None).first()


@require_http_methods(["GET", "POST"])
def desk(request, admin):
    actor = request.user
    if not (actor.is_staff and actor.is_active and admin.has_view_permission(request)
            and actor.has_perm("simulator.view_brokersnapshot")):
        raise PermissionDenied
    editable = can_edit(actor)
    url = reverse("admin:simulator_stress_demo")
    request.current_app = admin.admin_site.name
    post = request.method == "POST"
    action = request.POST.get("action") if post else "open"
    record = review = report = None
    if post and action not in ("run", "save", "approve", "reject"):
        raise Http404
    if action in ("approve", "reject"):
        if not editable:
            raise PermissionDenied
        with transaction.atomic():
            record = item(request.POST.get("report", ""), lock=True)
            note = request.POST.get("note", "").strip()
            if (not record.user_id or actor.pk == record.user_id or review_of(record)
                    or not 1 <= len(note) <= 300):
                raise PermissionDenied
            AuditLog.objects.create(event_type=REVIEW, user=actor, request_id=str(record.pk),
                method="POST", endpoint=request.path,
                action="Revisión de ensayo de estrés DEMO",
                detail={"decision": action, "note": note, "run": record.pk})
        return HttpResponseRedirect(f"{url}?report={record.pk}")

    if not post and "report" in request.GET:
        record = item(request.GET["report"])
        review = review_of(record)
        if request.GET.get("download") == "json":
            payload = dict(record.detail, report_id=record.pk, created=record.created_at,
                           operator=record.user_id, review=None)
            if review:
                payload["review"] = dict(review.detail, reviewer=review.user_id, reviewed=review.created_at)
            response = JsonResponse(payload, json_dumps_params={"ensure_ascii": False, "indent": 2})
            response["Content-Disposition"] = f'attachment; filename="money-estres-demo-{record.pk}.json"'
            return response
        report = record.detail["result"]
    values = record.detail["inputs"] if record else DEFAULTS
    form = ScenarioForm(request.POST if post else None, initial=values)
    if post:
        if action == "save" and not editable:
            raise PermissionDenied
        if form.is_valid():
            try:
                report = run(form.cleaned_data)
            except ValueError as exc:
                form.add_error(None, str(exc))
            if report and action == "save":
                record = AuditLog.objects.create(
                    event_type=RUN, action="Ensayo de estrés de Libro B · DEMO", method="POST",
                    endpoint=request.path, user=actor,
                    detail=encode(dict(inputs=form.cleaned_data, specs=SPECS, result=report,
                                       version=VERSION, scope="DEMO", policy="B-Book")))
                return HttpResponseRedirect(f"{url}?report={record.pk}")
    elif not record:
        initial = ScenarioForm(DEFAULTS)
        if initial.is_valid():
            report = run(initial.cleaned_data)
    history = AuditLog.objects.filter(event_type=RUN, account_id=None).order_by("-pk").values(
        "pk", "user_id", "created_at")[:20]
    fields = list(form)
    context = dict(admin.admin_site.each_context(request), title="Estrés financiero · DEMO",
                   opts=admin.model._meta, url=url, form=form, editable=editable,
                   history=history, report=report, record=record, review=review,
                   allow_review=bool(record and record.user_id and record.user_id != actor.pk and editable and not review),
                   fieldsets=[("Cartera ficticia", fields[:10]), ("Capital y liquidez", fields[10:14]),
                               ("Escenario personalizado", fields[14:])])
    # Scope processors to Admin. The client readiness processor queries a wallet.
    context.update(request=request, **auth(request), **csrf(request), **messages(request))
    return SimpleTemplateResponse("admin/financial_stress.html", context)
