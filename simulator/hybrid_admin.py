"""DEMO-only Admin. No lookup of account numbers, client groups or client data."""
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import Max, OuterRef, Subquery
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.views.decorators.http import require_http_methods

from . import hybrid_demo as engine
from .fix_admin import LabError, LabForm
from .fix_rehearsal import SCENARIOS
from .liquidity_admin import symbols
from .models import HybridRule, HybridTrial
from .two_factor import staff_require_2fa, totp_session_verified


class RuleForm(forms.Form):
    scope = forms.ChoiceField(label="Aplicar a", choices=[("general","General"),("grupo","Grupo"),("cuenta","Cuenta")])
    alias = forms.CharField(required=False, label="Alias SIM-…", max_length=24,
                            help_text="Vacío para la regla general.")
    symbol = forms.ChoiceField(label="Instrumento", choices=lambda: [("*","Todos")] + symbols())
    percent = forms.IntegerField(label="% al Libro A simulado", min_value=0, max_value=100, initial=50)
    baseline = forms.IntegerField(widget=forms.HiddenInput, min_value=0)


class SimulationForm(LabForm):
    contract = None
    account = forms.CharField(label="Cuenta ficticia", initial="SIM-01", max_length=24)
    group = forms.CharField(label="Grupo ficticio", initial="SIM-MESA", max_length=24)
    scenario = forms.ChoiceField(label="Respuesta A", choices=[*SCENARIOS.items(), ("late","Informe tardío")])
    close_price = forms.DecimalField(label="Precio de cierre ficticio", min_value=engine.D("0.00000001"),
                                     max_digits=18, decimal_places=8)
    token = forms.UUIDField(widget=forms.HiddenInput)
    baseline = forms.IntegerField(widget=forms.HiddenInput, min_value=0)

    def clean(self):
        self.cleaned_data["contract"] = None
        return super().clean()


class LookupForm(forms.Form):
    token = forms.UUIDField()


class UndoForm(forms.Form):
    key = forms.IntegerField(min_value=1, max_value=2**63-1)


@staff_require_2fa
@require_http_methods(["GET", "POST"])
def panel(request, model_admin):
    if (not model_admin.has_view_permission(request) or not totp_session_verified(request)
            or not request.user.has_perm("simulator.view_liquidityinstrumentrule")):
        raise PermissionDenied
    edit = model_admin.has_change_permission(request)
    actor = request.user.pk
    action = request.POST.get("action") if request.method == "POST" else None
    if request.method == "POST" and action not in ("publish", "undo", "run", "recover"):
        return HttpResponseBadRequest()
    if action and not edit:
        raise PermissionDenied
    base = HybridRule.objects.aggregate(n=Max("pk"))["n"] or 0
    policy = RuleForm(request.POST if action == "publish" else None, prefix="r", initial={"baseline":base})
    order = SimulationForm(request.POST if action == "run" else None, initial={
        "token": uuid4(), "baseline":base, "price":"1.10", "close_price":"1.1010",
        "symbol":"EUR/USD", "side":"BUY", "qty":"1", "scenario":"full"})
    url = request.path
    if action:
        form = {"publish":policy, "undo":UndoForm(request.POST), "run":order, "recover":LookupForm(request.POST)}[action]
        if form.is_valid():
            data = dict(form.cleaned_data)
            try:
                if action == "publish":
                    engine.publish(author=actor, **data)
                elif action == "undo":
                    previous = HybridRule.objects.filter(pk=data["key"]).first()
                    engine.require(previous, "Revisión desconocida.")
                    engine.publish(author=actor, scope=previous.scope, alias=previous.alias, symbol=previous.symbol,
                                   percent=None, restore=previous.pk, baseline=previous.pk)
                else:
                    token = data.pop("token")
                    if action == "run":
                        baseline = data.pop("baseline")
                        engine.rehearse(actor, token, data, baseline)
                    else:
                        engine.recover(actor, token)
                    return redirect(f"{url}?trial={token}")
            except (engine.TrialError, LabError) as exc:
                messages.error(request, str(exc))
            except (ArithmeticError, ValueError, KeyError):
                messages.error(request, "Ensayo detenido. Revisa precios, conversión, lotes y capacidad.")
            else:
                messages.success(request,"Nueva versión de laboratorio registrada.")
                return redirect(url)
        elif action in ("undo", "recover"):
            return HttpResponseBadRequest()
    focus = LookupForm({"token": request.GET.get("trial")})
    own = HybridTrial.objects.filter(author=actor).order_by("-created")
    selected = own.filter(pk=focus.cleaned_data["token"]).first() if focus.is_valid() else None
    latest = HybridRule.objects.filter(scope=OuterRef("scope"), alias=OuterRef("alias"),
                                       symbol=OuterRef("symbol")).order_by("-revision").values("pk")[:1]
    return TemplateResponse(request,"admin/hybrid_demo.html",{
        **model_admin.admin_site.each_context(request), "title":"Libro A y modelo híbrido · DEMO",
        "edit":edit, "policy":policy, "order":order, "selected":selected,
        "result":(selected.resolution or selected.result) if selected else None,
        "trials":own[:12], "rules":HybridRule.objects.filter(pk=Subquery(latest)).order_by("-pk"),
        "history":HybridRule.objects.order_by("-pk")[:12]})
