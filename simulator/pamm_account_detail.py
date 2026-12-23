"""Broker and manager entry points for the fictitious master statement."""
from datetime import datetime, timedelta
from decimal import Decimal

import requests
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import pamm_customer_pilot as pilot, pamm_staff_portal as staff
from .pamm_offer_web import session, read
from .two_factor import staff_require_2fa


def equity_chart(fund):
    """Last available observation on each of the seven UTC calendar days."""
    day = datetime.strptime(fund["as_of"], "%d/%m/%Y %H:%M").date()
    first = day - timedelta(days=6)
    daily_values = {}
    for row in reversed(fund["closes"]):
        if row.get("equity") is None or not row["date"]:
            continue
        date = datetime.strptime(row["date"], "%d/%m/%Y %H:%M").date()
        if first <= date <= day:
            daily_values[date] = Decimal(str(row["equity"]))
    if fund["daily"] and fund["equity"] is not None:
        daily_values[day] = Decimal(str(fund["equity"]))
    if not daily_values:
        return {}
    low, high = min(daily_values.values()), max(daily_values.values())
    points = []
    for date, value in sorted(daily_values.items()):
        x = 4 + (date - first).days * 40
        y = 26 if high == low else 46 - 40 * (value - low) / (high - low)
        points.append((x, y))
    return {"points": " ".join(f"{x},{y:.1f}" for x, y in points),
            "last_x": points[-1][0], "last_y": f"{points[-1][1]:.1f}"}


def detail(request, pk, admin_site=None):
    context = dict(admin_site.each_context(request)) if admin_site else {}
    context.update(title="Detalle de la cuenta", audit=bool(admin_site), active_section="pamm")
    template = "pamm_config/detalle_cuenta.html" if admin_site else "simulator/pamm_demo/adelanto/detalle_cuenta.html"
    try:
        if admin_site:
            data, _ = staff.trial("detail", {"pool": pk})
        else:
            with session(request.user) as client:
                data, _ = read(client, f"/pamm/fondos/{pk}/detalle/")
        section = request.GET.get("vista", "resumen")
        if section not in ("posiciones", "cierres", "condiciones", "compartir"):
            section = "resumen"
        if section == "compartir" and (admin_site or not data.get("invite")):
            section = "resumen"
        context.update(fund=data, chart=equity_chart(data), section=section,
                       fees_received=sum(Decimal(str(row["trader"])) for row in data["closes"]))
        if data.get("invite") and not admin_site:
            context["share_url"] = request.build_absolute_uri(reverse("simulator:pamm_offer_invite", args=[data["invite"]]))
    except (pilot.Unavailable, requests.RequestException):
        return render(request, template, dict(context, unavailable=True), status=503)
    return render(request, template, context)


def manager_dashboard(request):
    return redirect("simulator:pamm_adelanto")


@never_cache
@login_required
@require_GET
def owner(request, pk=None):
    view = manager_dashboard if pk is None else detail
    if request.user.is_staff:
        view = staff_require_2fa(view)
    return view(request) if pk is None else view(request, pk)


@never_cache
@staff_require_2fa
@require_GET
def admin_detail(request, pk, admin_site):
    if not staff.can_edit(request.user):
        raise PermissionDenied
    return detail(request, pk, admin_site)
