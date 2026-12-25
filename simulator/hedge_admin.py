"""Staff-only dashboard for the fictitious DEMO desk."""
from decimal import Decimal
from django import forms
from django.core.exceptions import PermissionDenied
from django.contrib import messages
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.views.decorators.http import require_http_methods
from django.utils import timezone
from . import hedge_demo as engine
from .demo_terms import DEMO_SYMBOLS
from .fix_rehearsal import SCENARIOS
from .models import HedgeDesk, HedgeEvent
from .two_factor import staff_require_2fa, totp_session_verified


class Policy(forms.Form):
    symbol = forms.ChoiceField(label="Instrumento", choices=[(s, s) for s in sorted(DEMO_SYMBOLS)])
    limit = forms.DecimalField(label="Neto que se conserva en B (USD)", min_value=0,
                               max_digits=18, decimal_places=2)
    percent = forms.IntegerField(label="Porcentaje del exceso", min_value=0, max_value=100)
    capacity = forms.DecimalField(label="Cupo global ficticio (USD)", min_value=Decimal("0.01"),
                                  max_digits=18, decimal_places=2)
    scenario = forms.ChoiceField(label="Respuesta FIX simulada", choices=SCENARIOS.items())
    revision = forms.IntegerField(widget=forms.HiddenInput, min_value=0)


def summary(desk):
    age = (timezone.now() - desk.last_check).total_seconds() if desk.last_check else None
    return dict(paused=desk.paused, at=desk.last_check, stale=not desk.paused and
                (age is None or age > 150), capacity=desk.capacity, count=len(desk.rules),
                report=desk.report if desk.last_check else {})


@staff_require_2fa
@require_http_methods(["GET", "POST"])
def panel(request, model_admin):
    user = request.user
    if not (totp_session_verified(request) and model_admin.has_view_permission(request)
            and user.has_perm("simulator.view_liquidityinstrumentrule")
            and user.has_perm("simulator.view_hedgedesk")):
        raise PermissionDenied
    edit = user.is_superuser and model_admin.has_change_permission(request)
    desk = HedgeDesk.objects.filter(pk=1).first() or HedgeDesk()
    action = request.POST.get("action") if request.method == "POST" else None
    form = Policy(request.POST if action == "rule" else None, initial={
        "revision": desk.revision, "capacity": desk.capacity or None, "symbol": "BTCUSD"})
    if request.method == "POST":
        if not edit:
            raise PermissionDenied
        if action not in ("pause", "resume", "rule", "reconcile", "tick"):
            return HttpResponseBadRequest()
        if action != "rule" or form.is_valid():
            try:
                if action == "rule":
                    engine.configure(user, action=action, **form.cleaned_data)
                elif action == "reconcile":
                    engine.reconcile(user, request.POST.get("symbol"), request.POST.get("order_id"))
                elif action == "tick":
                    if engine.tick() is None:
                        raise ValueError("La simulación está en pausa.")
                else:
                    engine.configure(user, int(request.POST.get("revision", "-1")), action)
            except (ValueError, ArithmeticError) as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, "Actualizado en el simulador DEMO.")
            return redirect("admin:simulator_hedge_demo")
    rules = [dict(rule, symbol=s, response=SCENARIOS[rule["scenario"]], leg=desk.inventory.get(s))
             for s, rule in sorted(desk.rules.items())]
    return TemplateResponse(request, "admin/hedge_demo.html", {
        **model_admin.admin_site.each_context(request), "title": "Cobertura automática · DEMO",
        "form": form, "edit": edit, "revision": desk.revision, "rules": rules, "state": summary(desk),
        "history": HedgeEvent.objects.all()[:40] if user.has_perm("simulator.view_hedgeevent") else [],
    })
