"""Admin forms and offline liquidity rehearsal. No trading session, account or wallet."""
from decimal import Decimal

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.template.response import TemplateResponse
from django.views.decorators.http import require_GET

from market_data.expansion_catalog import conversion_dependency
from .demo_terms import DEMO_SYMBOLS
from . import liquidity_engine as engine
from .models import LiquidityInstrumentRule, LiquidityProvider
from .two_factor import staff_require_2fa


def symbols():
    return [(s, s) for s in sorted(DEMO_SYMBOLS)]


class ProviderForm(forms.ModelForm):
    class Meta:
        model = LiquidityProvider
        fields = "__all__"
        help_texts = {
            "symbols_covered": 'Lista JSON de instrumentos. Ejemplo ["XAU/USD", "EUR/USD", "BTCUSD"].',
            "max_capacity_usd": "Tope simulado por orden en USD. No representa crédito disponible.",
            "enabled": "Participa en la selección simulada. No conecta a un proveedor externo.",
        }

    def clean_symbols_covered(self):
        raw = self.cleaned_data.get("symbols_covered")
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise forms.ValidationError("Indica una lista de símbolos.")
        try:
            result = list(dict.fromkeys(engine.canonical(s) for s in raw))
        except (KeyError, ValueError):
            raise forms.ValidationError("Hay símbolos desconocidos o mal escritos.")
        if set(result) - DEMO_SYMBOLS:
            raise forms.ValidationError("Incluye solo instrumentos del catálogo DEMO.")
        return result

    def clean(self):
        data = super().clean()
        for name in ("max_capacity_usd", "simulated_spread_markup_pips"):
            if data.get(name) is not None and data[name] < 0:
                self.add_error(name, "No se admiten valores negativos.")
        if data.get("enabled"):
            if not data.get("symbols_covered", engine.covered(self.instance)):
                self.add_error("symbols_covered" if "symbols_covered" in self.fields else None,
                               "Se necesita al menos un instrumento.")
            if not data.get("max_capacity_usd"):
                self.add_error("max_capacity_usd", "La capacidad debe ser positiva.")
        return data


class InstrumentForm(forms.ModelForm):
    symbol = forms.ChoiceField(choices=symbols, label="Instrumento")

    class Meta:
        model = LiquidityInstrumentRule
        fields = "__all__"


class RuleSet(forms.models.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        seen = set()
        for form in self.forms:
            row = form.cleaned_data
            if not row or row.get("DELETE"):
                continue
            key = row["symbol"]
            if key in seen or key not in engine.covered(self.instance):
                raise forms.ValidationError("Cada regla debe corresponder a un único instrumento del proveedor.")
            seen.add(key)
            if row["capacity_usd"] > self.instance.max_capacity_usd:
                raise forms.ValidationError("El límite del instrumento supera el del proveedor.")


class InstrumentInline(admin.StackedInline):
    model = LiquidityInstrumentRule
    form = InstrumentForm
    formset = RuleSet
    extra = 0
    fields = (("symbol", "enabled"), ("spread_pips", "slippage_pips", "commission_usd"),
              ("min_lots", "step_lots", "max_lots"), "capacity_usd")


class Rehearsal(forms.Form):
    fictional = forms.BooleanField(
        label="Usar proveedor ficticio sin guardar (2 pips, tope de 1.000.000 USD)", required=False)
    symbol = forms.ChoiceField(label="Instrumento", choices=symbols)
    side = forms.ChoiceField(label="Sentido", choices=[("BUY", "Compra"), ("SELL", "Venta")])
    qty = forms.DecimalField(label="Lotes", min_value=Decimal("0.000001"), max_digits=14, decimal_places=6)
    price = forms.DecimalField(label="Precio ficticio", min_value=Decimal("0.00000001"), max_digits=18, decimal_places=8)
    contract = forms.DecimalField(label="Contrato opcional", min_value=Decimal("0.000001"),
                                  required=False, max_digits=16, decimal_places=6)
    rate = forms.DecimalField(label="Tasa ficticia para cruce", min_value=Decimal("0.00000001"),
                              required=False, max_digits=18, decimal_places=8)
    scenario = forms.ChoiceField(label="Respuesta simulada", choices=[
        ("full", "Ejecución completa"), ("partial", "Ejecución parcial"),
        ("reject", "Rechazo"), ("offline", "Desconexión")])
    filled = forms.DecimalField(label="Lotes ejecutados en parcial", required=False,
                                min_value=Decimal("0.000001"), max_digits=14, decimal_places=6)

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        cross = conversion_dependency(data["symbol"])
        if cross and not data["rate"]:
            self.add_error("rate", f"Indica un precio ficticio de {cross}.")
        if not cross and data["rate"]:
            self.add_error("rate", "Deja este campo vacío para el instrumento seleccionado.")
        if data["scenario"] == "partial":
            if not data["filled"] or data["filled"] >= data["qty"]:
                self.add_error("filled", "La cantidad parcial debe ser positiva e inferior al total.")
        elif data["filled"] is not None:
            self.add_error("filled", "Solo aplica a la ejecución parcial.")
        return data


def rehearse(data):
    q = engine.valuation(data["symbol"], data["qty"], data["price"],
                         contract_size=data["contract"], rehearsal_rate=data["rate"])
    if data["fictional"]:
        providers = [LiquidityProvider(name="Ficticio · sin guardar", enabled=True,
                                       symbols_covered=[q.symbol], max_capacity_usd=1000000,
                                       simulated_spread_markup_pips=2)]
        rules = {}
    else:
        providers = list(LiquidityProvider.objects.filter(enabled=True))
        rules = engine.demo_rules(providers, q.symbol)
    result = engine.price_providers(providers, rules, q, data["side"], "REHEARSAL")
    if result is None:
        return {"status": "Sin proveedor elegible", "remaining": q.lots, "exposure": q.notional_usd}
    scenario = data["scenario"]
    filled = {"partial": data["filled"], "reject": Decimal(0), "offline": Decimal(0), "full": q.lots}[scenario]
    return {
        "status": dict(Rehearsal.base_fields["scenario"].choices)[scenario],
        "provider": result["provider_name"], "exposure": q.notional_usd,
        "filled": filled, "remaining": q.lots - filled,
        "cost": result["simulated_cost"] * filled / q.lots,
        "uncovered": q.notional_usd * (q.lots - filled) / q.lots,
        "pair": q.conversion_symbol, "rate": q.rate, "contract": q.contract,
    }


@staff_require_2fa
@require_GET
def preview(request, model_admin):
    if not model_admin.has_view_permission(request) or not request.user.has_perm("simulator.view_liquidityinstrumentrule"):
        raise PermissionDenied
    form = Rehearsal(request.GET or None)
    result = rehearse(form.cleaned_data) if form.is_valid() else None
    return TemplateResponse(request, "admin/liquidity_preview.html", {
        **model_admin.admin_site.each_context(request), "form": form, "result": result,
        "title": "Ensayo de liquidez",
    })
