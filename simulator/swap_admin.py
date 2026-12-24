"""Admin-only sandbox. No scheduler, wallet or posting action."""
from datetime import datetime, timezone
from decimal import Decimal

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.http import HttpResponseNotAllowed
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html

from market_data.symbol_specs import get_all_specs, get_spec
from .models import TOTPDevice, TradingAccount
from .permission_levels import is_ops_admin, is_owner_root
from .swap_models import SwapRule, WEEK
from .swap_preview import simulate
from .two_factor import totp_session_verified


def instrument_choices():
    return [(s.symbol, s.symbol) for s in sorted(get_all_specs(), key=lambda s: s.symbol)]


def day_input():
    return forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})


class RuleForm(forms.ModelForm):
    symbol = forms.ChoiceField(label="Instrumento", choices=instrument_choices)
    calendar = forms.CharField(label="Fechas especiales", required=False, widget=forms.Textarea(attrs={"rows": 3}),
                               help_text="Una por línea, con fecha y multiplicador. Ejemplo 2026-12-25=0")
    class Meta:
        model = SwapRule
        exclude = ("exceptions", "author")
        widgets = {"valid_from": day_input(), "valid_until": day_input(),
                   "cutoff": forms.TimeInput(format="%H:%M", attrs={"type": "time"})}

    def clean_product(self):
        return self.cleaned_data["product"].upper()

    def clean_calendar(self):
        items = {}
        for line in self.cleaned_data["calendar"].splitlines():
            if not line.strip():
                continue
            key, _, value = line.strip().partition("=")
            if key in items or value not in list("01234567"):
                raise forms.ValidationError("Usa una sola línea por fecha y un multiplicador de 0 a 7.")
            items[key] = int(value)
        self.instance.exceptions = items
        return items


class UTCInput(forms.CharField):
    widget = forms.TextInput(attrs={"type": "datetime-local"})

    def to_python(self, value):
        if not value:
            return None
        try:
            return datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
        except ValueError:
            raise forms.ValidationError("Indica fecha y hora UTC.") from None


class Scenario(forms.Form):
    symbol = forms.ChoiceField(label="Instrumento", choices=instrument_choices)
    account_type = forms.ChoiceField(label="Tipo de cuenta", choices=TradingAccount.ACCOUNT_TYPES, initial="DEMO")
    product = forms.SlugField(label="Producto (opcional)", max_length=32, required=False)
    side = forms.ChoiceField(label="Sentido", choices=(("BUY", "Compra"), ("SELL", "Venta")))
    lots = forms.DecimalField(label="Lotes constantes", min_value=Decimal(".000001"), decimal_places=6, max_digits=12)
    balance = forms.DecimalField(label="Saldo ficticio en USD", min_value=0, max_digits=12, decimal_places=2)
    opened = UTCInput(label="Apertura en UTC")
    closed = UTCInput(label="Cierre en UTC (opcional)", required=False)
    start = forms.DateField(label="Primer corte local", widget=day_input())
    end = forms.DateField(label="Último corte local", widget=day_input())
    notional_per_lot = forms.DecimalField(label="Nominal USD por lote (solo tasa anual)", decimal_places=6,
                                           max_digits=18, required=False, min_value=Decimal(".000001"))

    def clean(self):
        data = super().clean()
        if data.get("symbol") and data.get("lots"):
            spec = get_spec(data["symbol"])
            qty = data["lots"]
            if (not Decimal(str(spec.min_lot)) <= qty <= Decimal(str(spec.max_lot))
                    or qty % Decimal(str(spec.lot_step))):
                self.add_error("lots", f"Usa entre {spec.min_lot} y {spec.max_lot} lotes, en pasos de {spec.lot_step}.")
        return data


def _access(request, owner=False):
    user = request.user
    role = is_owner_root if owner else is_ops_admin
    if not (user.is_active and user.is_staff and totp_session_verified(request)):
        return False
    # Old local installations may not have applied 0121 yet. Don't expose a
    # link to a missing table. This cache lives only for this admin request.
    if not hasattr(request, "_swap_ready"):
        request._swap_ready = (
            TOTPDevice.objects.filter(user=user, confirmed=True).exists()
            and SwapRule._meta.db_table in connection.introspection.table_names()
        )
    return request._swap_ready and role(user)


@admin.register(SwapRule)
class SwapRuleAdmin(admin.ModelAdmin):
    form = RuleForm
    actions = None
    list_display = ("symbol", "account_type", "product", "basis", "buy", "sell", "valid_from",
                    "valid_until", "cutoff", "zone", "author", "try_rule")
    list_filter = ("account_type", "basis", "symbol")
    search_fields = ("symbol", "product", "reference")
    change_list_template = "admin/swap_list.html"

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) and _access(request)

    def has_add_permission(self, request):
        return super().has_add_permission(request) and _access(request, owner=True)

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_fieldsets(self, request, obj=None):
        return (
            ("Solo simulación en USD", {"fields": (("symbol", "account_type"), "product", "reference"),
                "description": "No se aplican cargos. Cada versión se conserva. La más reciente sustituye a la anterior desde su inicio, incluso cuando vence."}),
            ("Tarifa diaria", {"fields": ("basis", ("buy", "sell"), "point_usd"),
                "description": "Negativo para cargo y positivo para abono. Una tasa anual de 5 significa 5 %. Para exención deja las dos tarifas vacías."}),
            ("Vigencia y corte", {"fields": (("valid_from", "valid_until"), ("zone", "cutoff"))}),
            ("Días por corte", {"fields": (WEEK[:4], WEEK[4:], "exceptions" if obj else "calendar"),
                "description": "0 omite el día, 1 aplica una noche y 3 aplica tres. Las fechas especiales tienen prioridad."}),
        )

    def save_model(self, request, obj, form, change):
        if change or not self.has_add_permission(request):
            raise PermissionDenied
        obj.author = request.user
        super().save_model(request, obj, form, change)

    def get_urls(self):
        return [path("simular/", self.admin_site.admin_view(self.preview), name="simulator_swaprule_preview")] + super().get_urls()

    @admin.display(description="Ensayo")
    def try_rule(self, obj):
        return format_html('<a href="{}?version={}">Simular</a>', reverse("admin:simulator_swaprule_preview"), obj.pk)

    def preview(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        initial = {}
        version = request.GET.get("version", "")
        if version.isascii() and version.isdecimal() and len(version) <= 18:
            rule = SwapRule.objects.filter(pk=version).first()
            if rule:
                initial = dict(symbol=rule.symbol, account_type=rule.account_type, product=rule.product,
                               start=rule.valid_from, end=rule.valid_from)
        form = Scenario(request.POST if request.method == "POST" else None, initial=initial)
        result = None
        if form.is_valid():
            try:
                result = simulate(**form.cleaned_data)
            except ValueError as exc:
                form.add_error(None, str(exc))
        context = {**self.admin_site.each_context(request), "opts": self.model._meta,
                   "title": "Simular el cargo nocturno", "form": form, "result": result}
        return TemplateResponse(request, "admin/swap_preview.html", context)
