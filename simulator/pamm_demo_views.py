from decimal import Decimal
from fractions import Fraction
from functools import wraps

from django import forms
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.template.loader import get_template
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .pamm_demo import FEE_RATE, MARKS, OPENING_NAV, demo_close, max_drawdown
from .pamm_execution import get_pamm_a_book_adapter
from .permission_levels import is_ops_admin
from .two_factor import staff_require_2fa


MASTER_GROUP = "PAMM Demo Masters"


def pamm_enabled():
    return settings.PAMM_ENABLED and settings.APP_ENV == "development"


def pamm_ops_access(user):
    return user.is_staff and is_ops_admin(user)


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


@never_cache
@login_required
@require_GET
def preview(request):
    # Investor preview uses only the same fictitious period as the local demo.
    close = demo_close()
    context = {
        "opening_pool": sum(row.stake.units for row in close.rows) * OPENING_NAV,
        "opening_nav": OPENING_NAV,
        "fee_pct": FEE_RATE * 100,
        "close": close,
        "closing_units": sum(row.next_stake.units for row in close.rows),
        "active_section": "pamm",
    }
    return render(request, "simulator/pamm_demo/adelanto.html", context)


def screen(request, page):
    ops = pamm_ops_access(request.user)
    master = ops or request.user.groups.filter(name=MASTER_GROUP).exists()
    if (page == "master" and not master) or (page == "ops" and not ops):
        raise PermissionDenied
    close = demo_close()
    investor = close.rows[0]
    opening_pool = sum(row.stake.units * OPENING_NAV for row in close.rows)
    context = {
        "page": page, "can_master": master, "can_ops": ops, "close": close,
        "investor": investor, "master": close.rows[-1], "opening_nav": OPENING_NAV,
        "opening_pool": opening_pool, "gain": close.gross - opening_pool,
        "opening_investment": investor.stake.units * OPENING_NAV,
        "opening_master": close.rows[-1].stake.units * OPENING_NAV,
        "closing_units": sum(row.next_stake.units for row in close.rows),
        "reconciled": close.pool + close.master_wallet,
        "investor_count": sum(not row.stake.master for row in close.rows),
        "fee_pct": FEE_RATE * 100, "gross_pct": 100 * (close.gross / opening_pool - 1),
        "master_total": close.rows[-1].net + close.master_wallet,
        "marks": MARKS, "drawdown": max_drawdown(),
        "net_gain": investor.net - investor.stake.units * OPENING_NAV,
    }
    if page == "explorar":
        values = [price for _, price in MARKS]
        floor, ceiling = min(values), max(values)
        context["chart_points"] = " ".join(
            f"{i * 400 // (len(values) - 1)},{56 - 50 * (value - floor) // max(ceiling - floor, 1)}"
            for i, value in enumerate(values)
        )
    if page == "inversion":
        form = QuoteForm(request.GET if "importe" in request.GET or "movimiento" in request.GET else None)
        context["form"] = form
        if form.is_bound and form.is_valid():
            amount = Fraction(form.cleaned_data["importe"])
            if form.cleaned_data["movimiento"] == "retiro" and amount > investor.net:
                form.add_error("importe", "El retiro supera el valor de tu participación simulada.")
            else:
                context.update(quote_units=amount / close.nav, quote_amount=amount,
                               quote_side=form.cleaned_data["movimiento"])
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
