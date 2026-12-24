"""Staff-only, non-routable FIX lab. No positions, balances, credentials or trading services."""
from decimal import Decimal as D
import logging

from django import forms
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.template.response import TemplateResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from market_data.symbol_specs import get_spec
from . import liquidity_engine as lp
from .fix_rehearsal import SCENARIOS, run
from .liquidity_admin import Rehearsal
from .models import LiquidityProvider
from .two_factor import staff_require_2fa

log = logging.getLogger(__name__)
SUMMARY = "money:demo:fix44:v1:last"


class LabError(ValueError):
    pass


class LabForm(Rehearsal):
    fictional = None
    configured = forms.BooleanField(required=False, label="Aplicar las reglas de liquidez de Admin en la simulación")
    scenario = forms.ChoiceField(label="Respuesta de la contraparte ficticia", choices=SCENARIOS.items())

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["price"].label = "Precio ficticio del lado elegido"
        self.fields["price"].help_text = "Compra usa ask y venta usa bid. El otro precio se calcula con el spread."
        self.fields["filled"].help_text = "Solo si eliges ejecución parcial."
        self.fields["configured"].help_text = "Sin marcar se usan 2 pips y un máximo de 1.000.000 USD por orden."

    def clean(self):
        data = super().clean()
        if not self.errors and data["configured"] and data["contract"] is not None:
            self.add_error("contract", "Deja el contrato vacío para usar las reglas de Admin.")
        return data


def exercise(data):
    q = lp.valuation(data["symbol"], data["qty"], data["price"], contract_size=data["contract"],
                     rehearsal_rate=data["rate"])
    if data["configured"]:
        providers = list(LiquidityProvider.objects.filter(enabled=True))
        rules = lp.demo_rules(providers, q.symbol)
    else:
        providers = [LiquidityProvider(name="LP de prueba", enabled=True, symbols_covered=[q.symbol],
                                       simulated_spread_markup_pips=2, max_capacity_usd=1000000)]
        rules = {}
    best = lp.price_providers(providers, rules, q, data["side"], "FIX_TEST")
    if best is None:
        raise LabError("Sin proveedor elegible. Revisa el símbolo, la capacidad y los lotes.")
    rule = rules.get(best["provider_id"])
    spec = get_spec(q.symbol)
    if not rule:
        if not (D(str(spec.min_lot)) <= q.lots <= D(str(spec.max_lot))) or (
                q.lots - D(str(spec.min_lot))) % D(str(spec.lot_step)):
            raise LabError("El lotaje no coincide con el mínimo, máximo o paso del instrumento.")
    spread = q.pip * best["simulated_spread"]
    bid = q.price if data["side"] == "SELL" else q.price-spread
    if bid <= 0:
        raise LabError("El spread supera o iguala el precio. Usa una cotización ficticia mayor.")
    result = run(symbol=q.symbol, side=data["side"], lots=q.lots, contract=q.contract,
                 bid=bid, ask=bid+spread, scenario=data["scenario"], partial=data["filled"])
    result.update(provider=best["provider_name"], contract=q.contract, exposure=q.notional_usd,
                  cost=best["simulated_cost"]*result["filled"]/q.lots if result["confirmed"] else None)
    return result


def remember(result):
    # Only a short-lived diagnostic. Never aggregate these quantities into the client cohort.
    summary = {k: result[k] for k in ("symbol", "status", "messages", "confirmed", "duplicates", "gaps", "recovered")}
    summary["at"] = timezone.now()
    try:
        cache.set(SUMMARY, summary, 900)
    except Exception:
        log.warning("Resumen FIX de práctica no disponible")
        return False
    return True


@staff_require_2fa
@require_http_methods(["GET", "POST"])
def preview(request, model_admin):
    if not model_admin.has_view_permission(request) or not request.user.has_perm("simulator.view_liquidityinstrumentrule"):
        raise PermissionDenied
    form = LabForm(request.POST if request.method == "POST" else None,
                   initial=dict(symbol="EUR/USD", side="BUY", price="1.10", qty="1", scenario="recover"))
    result, saved = None, False
    if form.is_valid():
        try:
            result = exercise(form.cleaned_data)
        except LabError as exc:
            form.add_error(None, str(exc))
        except (ArithmeticError, KeyError, ValueError):
            form.add_error(None, "No se pudo completar el ensayo. Revisa precios, volumen y condiciones del instrumento.")
        else:
            saved = remember(result)
    return TemplateResponse(request, "admin/fix_rehearsal.html", {
        **model_admin.admin_site.each_context(request), "form": form, "result": result, "saved": saved,
        "title": "FIX 4.4 · Simulación de liquidez",
    })
