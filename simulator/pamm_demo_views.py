from decimal import Decimal
from fractions import Fraction
from functools import wraps

from django import forms
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.template.loader import get_template
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .pamm_demo import FEE_RATE, MARKS, OPENING, OPENING_NAV, close_period, demo_close, max_drawdown
from .models import PammSuccessFee
from .pamm_execution import get_pamm_a_book_adapter
from .permission_levels import is_ops_admin, is_owner_root
from .two_factor import staff_require_2fa


MASTER_GROUP = "PAMM Demo Masters"
OPS_PREVIEW_GROUP = "PAMM Ops Lectura"


def pamm_enabled():
    return settings.PAMM_ENABLED and settings.APP_ENV == "development"


def pamm_ops_access(user):
    return user.is_staff and is_ops_admin(user)


def pamm_preview_ops_access(user):
    return user.is_active and user.is_staff and (
        is_ops_admin(user) or user.groups.filter(name=OPS_PREVIEW_GROUP).exists()
    )


class QuoteForm(forms.Form):
    movimiento = forms.ChoiceField(choices=(("aporte", "Aporte"), ("retiro", "Retiro")))
    importe = forms.DecimalField(label="Importe en USD", max_digits=12, decimal_places=2,
                                 min_value=Decimal("0.01"), widget=forms.NumberInput(attrs={"step": "0.01"}))


def demo_only(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not pamm_enabled():
            raise Http404
        return view(request, *args, **kwargs)
    return wrapper


# Independent illustrations of the three profiles in the investor mockups.
STRATEGIES = (
    ("atlas", "Atlas FX", "FX", "Forex mayores · intradía", "Bajo", MARKS),
    ("oro", "Oro Swing", "AU", "Oro · swing", "Medio",
     (("Inicio", 100), ("Semana 1", 105), ("Semana 2", 101), ("Semana 3", 108), ("Cierre", 106))),
    ("cripto", "Cripto Tendencia", "CT", "Cripto · tendencia", "Alto",
     (("Inicio", 100), ("Semana 1", 109), ("Semana 2", 95), ("Semana 3", 103), ("Cierre", 98))),
)


def period_context(close, marks, *, fee_pct=FEE_RATE * 100):
    investor = close.rows[0]
    opening_pool = sum(row.stake.units * OPENING_NAV for row in close.rows)
    return {
        "close": close,
        "investor": investor, "master": close.rows[-1], "opening_nav": OPENING_NAV,
        "opening_pool": opening_pool, "gain": close.gross - opening_pool,
        "opening_investment": investor.stake.units * OPENING_NAV,
        "opening_master": close.rows[-1].stake.units * OPENING_NAV,
        "closing_units": sum(row.next_stake.units for row in close.rows),
        "reconciled": close.pool + close.master_wallet,
        "investor_count": sum(not row.stake.master for row in close.rows),
        "fee_pct": fee_pct, "gross_pct": 100 * (close.gross / opening_pool - 1),
        "master_total": close.rows[-1].net + close.master_wallet,
        "marks": marks, "drawdown": max_drawdown(marks),
        "share_pct": 100 * investor.net / close.pool,
        "net_gain": investor.net - investor.stake.units * OPENING_NAV,
    }


def chart_points(marks):
    values = [price for _, price in marks]
    floor, ceiling = min(values), max(values)
    return " ".join(
        f"{i * 400 // (len(values) - 1)},{56 - 50 * (value - floor) // max(ceiling - floor, 1)}"
        for i, value in enumerate(values)
    )


def add_quote(context, request, *, check_example_stake=True):
    form = QuoteForm(request.GET if "importe" in request.GET or "movimiento" in request.GET else None)
    context["form"] = form
    if form.is_bound and form.is_valid():
        amount = Fraction(form.cleaned_data["importe"])
        if check_example_stake and form.cleaned_data["movimiento"] == "retiro" and amount > context["investor"].net:
            form.add_error("importe", "El retiro supera el valor de tu participación simulada.")
        else:
            context.update(quote_units=amount / context["close"].nav, quote_amount=amount,
                           quote_side=form.cleaned_data["movimiento"])


@never_cache
@login_required
@require_GET
def preview(request, page="explorar"):
    if not request.user.is_active:
        raise PermissionDenied
    entering_pamm = page == "explorar" and not request.GET
    viewing_atlas = page == "inversion" and request.GET.get("estrategia", "atlas") == "atlas"
    if entering_pamm or viewing_atlas:
        from .pamm_customer_pilot import account_file, demo_account
        if account_file(request.user).is_file():
            if demo_account(request.user).get("scope") == "fondos":
                return redirect("simulator:pamm_fondos_catalogo")
            return redirect("simulator:pamm_cliente_piloto")
    if page == "ops":
        if not pamm_preview_ops_access(request.user):
            raise PermissionDenied
        return _staff_preview(request)
    group_names = {f"{MASTER_GROUP}: {strategy[0]}": strategy[0] for strategy in STRATEGIES}
    memberships = request.user.groups.filter(name__in=group_names).values_list("name", flat=True)
    master_keys = {group_names[name] for name in memberships}
    default = next((s[0] for s in STRATEGIES if s[0] in master_keys), "atlas") if page == "master" else "atlas"
    key = request.GET.get("estrategia", default)
    if page == "master" and key not in master_keys:
        raise PermissionDenied
    return _render_preview(request, page, key, master_keys)


@staff_require_2fa
def _staff_preview(request):
    from .pamm_staff_portal import config_file
    if config_file().is_file():
        return redirect("simulator:pamm_reparto_cierres")
    return _render_preview(request, "ops", request.GET.get("estrategia", "atlas"), set())


def _render_preview(request, page, key, master_keys):
    from .pamm_customer_pilot import catalog_account

    catalog = []
    units = sum(stake.units for stake in OPENING)
    for strategy_key, name, initials, market, risk, marks in STRATEGIES:
        public_fee = PammSuccessFee.percent_for(PammSuccessFee.current(strategy_key))
        close = close_period(OPENING, units * marks[-1][1], fee_rate=Fraction(public_fee) / 100)
        strategy = period_context(close, marks, fee_pct=public_fee)
        strategy.update(key=strategy_key, name=name, initials=initials, market=market, risk=risk,
                        chart_points=chart_points(marks))
        catalog.append(strategy)
    selected = next((item for item in catalog if item["key"] == key), None)
    if selected is None:
        raise Http404
    context = {
        **selected, "page": page, "active_section": "pamm", "catalog": catalog,
        "catalog_pool": sum(item["close"].pool for item in catalog),
    }
    context["show_catalog"] = getattr(request, "user", None) is not None and catalog_account(request.user)
    context["master_keys"] = master_keys
    context["master_link_key"] = key if key in master_keys else next(
        (item["key"] for item in catalog if item["key"] in master_keys), None
    )
    if page == "ops":
        context["show_owner_gold_example"] = is_owner_root(request.user)
        context["active_section"] = "ops_panel"
        context["high_drawdown_count"] = sum(item["drawdown"] > 10 for item in catalog)
    if page == "explorar":
        risks = [item["risk"] for item in catalog]
        risk = request.GET.get("riesgo", "")
        risk = risk if risk in risks else ""
        funds = [item for item in catalog if not risk or item["risk"] == risk]
        order = request.GET.get("orden", "")
        if order == "rendimiento":
            funds.sort(key=lambda item: item["gross_pct"], reverse=True)
        elif order == "drawdown":
            funds.sort(key=lambda item: item["drawdown"])
        context.update(risks=risks, risk_filter=risk, order=order, visible_funds=funds)
    if page == "inversion":
        add_quote(context, request, check_example_stake=False)
    return render(request, f"simulator/pamm_demo/adelanto/{page}.html", context)


def screen(request, page):
    ops = pamm_ops_access(request.user)
    master = ops or request.user.groups.filter(name=MASTER_GROUP).exists()
    if (page == "master" and not master) or (page == "ops" and not ops):
        raise PermissionDenied
    context = period_context(demo_close(), MARKS)
    context.update(page=page, can_master=master, can_ops=ops)
    if page == "explorar":
        context["chart_points"] = chart_points(MARKS)
    if page == "inversion":
        add_quote(context, request)
    if page == "ops":
        context["liquidity_integration"] = get_pamm_a_book_adapter().integration_label
        context["replayed"] = request.GET.get("vista") == "cierre"
    # The portal context processors fetch customer financial readiness. The demo
    # needs only the synthetic data above and the explicit access checks.
    template = get_template(f"simulator/pamm_demo/{page}.html")
    return HttpResponse(template.render(context))


@demo_only
@never_cache
@login_required
@require_GET
def customer_screen(request, page):
    return screen(request, page)


@demo_only
@never_cache
@staff_require_2fa
@require_GET
def ops_screen(request):
    return screen(request, "ops")
