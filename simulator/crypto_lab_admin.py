"""Superadmin-only simulation. Only explicit saves add a revision and admin audit entry."""
from datetime import datetime, timezone
from decimal import Decimal as D

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import HttpResponseNotAllowed
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_protect
from django.utils.decorators import method_decorator

from .aml import COUNTRIES
from .crypto_lab import NETWORK, SCENARIOS, Rule, simulate
from .crypto_lab_models import CryptoRule
from .psp_admin import Restricted

COUNTRY = tuple(sorted(((k, names[0]) for k, names in COUNTRIES.items()), key=lambda pair: pair[1]))
NETWORKS = ((NETWORK, "USDT · TRON (TRC20)"),)
PARAMS = ("country", "network", "inbound", "outbound", "daily", "monthly")


def money(label, initial=0, minimum="0.00"):
    return forms.DecimalField(label=label, min_value=D(minimum), max_digits=12,
                              decimal_places=2, initial=initial)


class PolicyForm(forms.Form):
    country = forms.ChoiceField(label="País de residencia", choices=(("", "Selecciona país"),) + COUNTRY)
    network = forms.ChoiceField(label="Activo y red", choices=NETWORKS, initial=NETWORK)
    inbound = forms.ChoiceField(label="Nuevos depósitos", choices=CryptoRule.ACTIONS, initial="review")
    outbound = forms.ChoiceField(label="Retiros ordinarios", choices=CryptoRule.ACTIONS, initial="review")
    daily = money("Tope diario por cliente (USD)", 100, "0.01")
    monthly = money("Tope mensual por cliente (USD)", 500, "0.01")
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    origin = forms.CharField(required=False, widget=forms.HiddenInput)
    reason = forms.CharField(required=False, label="Motivo o referencia del cambio", max_length=180)

    def clean(self):
        data = super().clean()
        if data.get("daily") and data.get("monthly") and data["monthly"] < data["daily"]:
            self.add_error("monthly", "El tope mensual debe cubrir al menos el tope diario.")
        return data


class TrialForm(forms.Form):
    scenario = forms.ChoiceField(label="Escenario", choices=SCENARIOS, initial="cycle")
    amount = money("Importe por operación (USD)", 20, "0.01")
    count = forms.IntegerField(label="Ciclos en lote", min_value=1, max_value=1000, initial=5)
    suffix = forms.IntegerField(label="Primer identificador (1 a 9999)", min_value=1, max_value=9999, initial=123)
    used_today = money("Ya utilizado hoy (USD)")
    used_month = money("Este mes, incluido hoy (USD)")
    available = money("Saldo en Money (USD)", 25)
    backing = money("Cobertura en Luma (USDT)", 20)

    def clean(self):
        data = super().clean()
        if data.get("used_today", 0) > data.get("used_month", 0):
            self.add_error("used_month", "Incluye también el importe de hoy.")
        return data


@admin.register(CryptoRule)
class LabAdmin(Restricted):
    readonly_fields = tuple(f.name for f in CryptoRule._meta.fields)

    def has_change_permission(self, request, obj=None):
        return obj is None and self.has_module_permission(request)

    @staticmethod
    def rows(code):
        return CryptoRule.objects.filter(country=code, network=NETWORK).order_by("-revision")

    def save_revision(self, request, form):
        data = form.cleaned_data
        code = data["country"]
        if not data["reason"]:
            form.add_error("reason", "Explica por qué se guarda esta propuesta.")
            return
        if data["origin"] != code:
            form.add_error(None, "Carga la ficha del país antes de guardar.")
            return
        with transaction.atomic():
            current = self.rows(code).select_for_update().first()
            if data["revision"] != (current.revision if current else 0):
                form.add_error(None, "Otra persona cambió la regla. Recarga la ficha.")
                return
            number = data["revision"] + 1
            try:
                with transaction.atomic():
                    row = CryptoRule.objects.create(
                        pk=f"{code}-{NETWORK}-{number}", revision=number, actor=request.user.pk,
                        reason=data["reason"], **{k: data[k] for k in PARAMS})
            except IntegrityError:
                form.add_error(None, "No se pudo guardar la revisión. Recarga la ficha.")
                return
            self.log_addition(request, row, f"Ensayo cripto {code} · v{number}")
            return row

    @method_decorator(csrf_protect)
    def changelist_view(self, request, extra_context=None):
        if not self.has_module_permission(request):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        sent = request.method == "POST"
        args = request.POST if sent else request.GET
        code = args.get("country", "")
        if code not in COUNTRIES:
            code = ""
        history = self.rows(code)
        current = history.first() if code else None
        proposal = current
        restore = request.GET.get("restore") if not sent else None
        if restore:
            proposal = history.filter(pk=restore).first()
            if proposal is None:
                raise PermissionDenied
        initial = {k: getattr(proposal, k) for k in PARAMS} if proposal else {"country": code}
        initial.update(origin=code, revision=current.revision if current else 0)
        form = PolicyForm(args if sent else None, initial=initial)
        trial = TrialForm(args if sent and args.get("do") == "simulate" else None)
        result = None
        path = reverse("admin:simulator_cryptorule_changelist")
        if sent and form.is_valid():
            if args.get("do") == "save":
                if self.save_revision(request, form):
                    messages.success(request, "Propuesta de ensayo guardada. Los pagos reales siguen igual.")
                    return redirect(f"{path}?country={code}")
            elif args.get("do") == "simulate":
                if trial.is_valid():
                    rule = Rule(**{k: form.cleaned_data[k] for k in PARAMS})
                    result = simulate(rule, **trial.cleaned_data, day=datetime.now(timezone.utc).date())
            else:
                form.add_error(None, "Acción desconocida.")
        ctx = dict(self.admin_site.each_context(request), opts=self.opts, title="Laboratorio cripto",
                   form=form, trial=trial, result=result, path=path, code=code, countries=COUNTRY,
                   label=dict(COUNTRY).get(code), history=history[:20], current=current,
                   restored=proposal if restore else None,
                   recent=CryptoRule.objects.order_by("-created")[:6])
        return TemplateResponse(request, "simulator/crypto_lab.html", ctx)
