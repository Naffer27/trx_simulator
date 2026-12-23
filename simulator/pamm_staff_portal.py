"""Authenticated site views of the separate USD rehearsal. No broker ledger writes."""
import json
from pathlib import Path
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from .pamm_contract_forms import ClientRateForm, RateForm, TraderShareForm
from .pamm_customer_pilot import BASE, Unavailable
from .pamm_demo_views import pamm_preview_ops_access
from .permission_levels import is_owner_root
from .two_factor import staff_require_2fa


def config_file():
    return Path(getattr(settings, "PAMM_STAFF_CONFIG", "/etc/trx_sim/pamm-staff.json"))


def can_edit(user):
    return (user.is_active and user.is_staff and user.get_username() == "ADMIN2"
            and is_owner_root(user))


def trial(role, params, data=None):
    paths = {"detail": "/integracion/detalle-fondo/", "offers": "/integracion/ofertas/", "contracts": "/integracion/contratos/", "reports": "/integracion/cierres/", "admissions": "/integracion/admisiones/"}
    try:
        key = json.loads(config_file().read_text())["contracts" if role in ("admissions","offers","detail") else role]
        with requests.Session() as session:
            session.trust_env = False
            response = session.request("POST" if data is not None else "GET", BASE + paths[role],
                headers={"Authorization": "Bearer " + key}, params=params, data=data,
                allow_redirects=False, timeout=(2, 10))
        if response.headers.get("X-PAMM-Local") != "reparto-participacion-individual":
            raise Unavailable
        if response.status_code == 404:
            raise Http404
        if response.status_code not in (200, 400) or response.headers.get("Content-Type") != "application/json":
            raise Unavailable
        return response.json(), response.status_code
    except (OSError, TypeError, KeyError, ValueError, requests.RequestException) as exc:
        raise Unavailable from exc


@never_cache
@staff_require_2fa
@require_http_methods(["GET", "POST"])
def contracts(request, *, admin_site):
    if not can_edit(request.user):
        raise PermissionDenied
    request.current_app = admin_site.name
    context = {**admin_site.each_context(request), "title": "Contratos y reparto"}
    query = {k: request.GET[k] for k in ("trader", "cuenta", "cliente") if k in request.GET}
    fields = ("action", "split_pool", "split_revision", "split_mode", "split_trader", "split_broker", "public-previous", "public-percent", "client-previous", "client-percent",
              "contract-previous", "contract-percent", "contract-reference", "contract-from_period")
    data = {k: request.POST[k] for k in fields if k in request.POST} if request.method == "POST" else None
    try:
        record, status = trial("contracts", query, data)
    except Unavailable:
        return render(request, "pamm_config/contracts.html", dict(context, unavailable=True), status=503)
    if "selection" in record:
        selected = {k: v for k, v in record["selection"].items() if k in ("trader", "cuenta", "cliente")}
        if data is not None:
            messages.success(request, "Condiciones guardadas en el ensayo.")
        return redirect(request.path + "?" + urlencode(selected))
    forms = {"client_form": (ClientRateForm, "client", "cliente"), "rate_form": (RateForm, "public", "tarifa"),
             "contract_form": (TraderShareForm, "contract", "contrato")}
    for name, saved in record.pop("forms").items():
        form_type, prefix, action = forms[name]
        form = form_type(data if data and data.get("action") == action else None, prefix=prefix, initial=saved["initial"])
        if name == "contract_form":
            form.fields["percent"].label = "Parte del trader sobre la comisión (%)"
            form.fields["from_period"].widget.attrs["min"] = record["first_open"]
        if form.is_bound:
            form.is_valid()
            for error in saved["errors"].get("__all__", []):
                form.add_error(None, error["message"])
        record[name] = form
    for item in record["history"]:
        item["recorded_at"] = parse_datetime(item["recorded_at"])
    return render(request, "pamm_config/contracts.html", {**context, **record}, status=status)


@never_cache
@staff_require_2fa
@require_GET
def reports(request):
    if not pamm_preview_ops_access(request.user):
        raise PermissionDenied
    context = {"page": "ops", "active_section": "ops_panel"}
    try:
        params = {"pagina": request.GET.get("pagina", "1")}
        if can_edit(request.user):
            params["liquidez"] = "1"
        record, status = trial("reports", params)
    except Unavailable:
        return render(request, "simulator/pamm_demo/signed_splits.html", dict(context, unavailable=True), status=503)
    for row in record["rows"]:
        row["signed"] = parse_datetime(row["signed"])
    return render(request, "simulator/pamm_demo/signed_splits.html",
                  dict(context, rows=record["rows"], number=record["page"], pages=record["pages"],
                       liquidez=record.get("liquidez") if can_edit(request.user) else None), status=status)


@never_cache
@staff_require_2fa
@require_http_methods(["GET"])
def admissions(request, *, admin_site):
    if not can_edit(request.user):
        raise PermissionDenied
    context = {**admin_site.each_context(request), "title": "Resumen de fondos"}
    try:
        data, status = trial("admissions", {})
        context["funds"] = data["funds"]
    except Unavailable:
        status = 503
        context["unavailable"] = True
    return render(request, "pamm_config/admissions.html", context, status=status)
