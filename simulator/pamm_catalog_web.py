"""Catalog in the real client shell, backed exclusively by the private trial wallet."""
from uuid import UUID, uuid4
import requests
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from . import pamm_customer_pilot as pilot
from .two_factor import staff_require_2fa


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def catalog(request, creating=False, manager_id=None):
    if not pilot.catalog_account(request.user):
        raise PermissionDenied
    if request.user.is_staff:
        return staff_require_2fa(_catalog)(request, creating, manager_id)
    return _catalog(request, creating, manager_id)


@never_cache
@staff_require_2fa
@require_http_methods(["GET", "POST"])
def admin_create(request, *, admin_site):
    from .pamm_staff_portal import can_edit
    if not can_edit(request.user):
        raise PermissionDenied
    return _catalog(request, True, None, admin_site=admin_site)


def _catalog(request, creating, manager_id, *, admin_site=None):
    context = {"active_section": "pamm_crear" if creating else "pamm", "creating": creating, "reference": str(uuid4())}
    template = "simulator/pamm_demo/adelanto/catalogo.html"
    if creating:
        template = "simulator/pamm_demo/adelanto/crear.html"
    if admin_site is not None:
        template = "pamm_config/crear_fondo.html"
        context.update(admin_site.each_context(request), title="Crear mi PAMM", admin_creation=True)
    if creating and request.method == "GET":
        return render(request, template, context)
    try:
        portal = pilot.TrialPortal(pilot.catalog_profile(request.user))
    except pilot.Unavailable:
        context["error"] = "El catálogo de pruebas no está disponible."
        return render(request, template, context, status=503)
    wallet_view = not creating and manager_id is None and request.GET.get("vista") == "wallet"
    scoped = portal.account.get("scope") == "fondos"
    context["scoped"] = scoped
    logged_in = False
    status = 200
    try:
        if wallet_view:
            if request.method != "GET":
                return HttpResponse(status=405, headers={"Allow": "GET"})
            if not portal.login(existing_only=True):
                return HttpResponse(status=204)
            logged_in = True
            reply = portal.request("/pamm/fondos/?vista=wallet", api=True)
            if reply.status_code != 200 or not reply.headers.get("Content-Type", "").startswith("application/json"):
                raise pilot.Unavailable
            summary = reply.json()
            if summary.get("investor") != portal.account["user"] or not isinstance(summary.get("reserved"), list):
                raise pilot.Unavailable
            return JsonResponse({"available": summary["available"], "reserved": summary["reserved"]})
        portal.login()
        logged_in = True
        if manager_id is not None:
            target = next((row for row in portal.catalog()["funds"] if row["id"] == manager_id and row["own"]), None)
            if target is None:
                raise Http404
            params = None
            if request.method == "POST":
                params = {k: request.POST.get(k, "") for k in ("admission", "decision", "action", "confirm")}
            response = portal.request(f"/pamm/fondos/{manager_id}/clientes/", params, api=True)
            if response.status_code == 404:
                raise Http404
            if response.status_code not in (200,409) or not response.headers.get("Content-Type","").startswith("application/json"):
                raise pilot.Unavailable
            record = response.json()
            if record["investor"] != portal.account["user"]:
                raise pilot.Unavailable
            if params and params["action"] == "retire" and response.ok and record.get("retired") == manager_id:
                messages.success(request, f"Se eliminó {target['name']} del catálogo.")
                return redirect("simulator:pamm_fondos_catalogo")
            if record["fund"]["id"] != manager_id:
                raise pilot.Unavailable
            if params and response.status_code == 200:
                messages.success(request, "Decisión registrada.")
                return redirect(request.path)
            context.update(record, editable=True, listing=target)
            return render(request, "simulator/pamm_demo/adelanto/clientes.html", context, status=response.status_code)
        if creating and request.method == "POST":
            fields = {key: request.POST.get(key, "") for key in
                      ("reference", "name", "description", "fee", "minimum", "redemption_minimum", "admission")}
            context["fields"] = fields
            try:
                context["reference"] = str(UUID(fields["reference"]))
            except ValueError:
                fields["reference"] = ""
            response = portal.request("/pamm/fondos/crear/", fields, api=True)
            if not response.headers.get("Content-Type", "").startswith("application/json"):
                raise pilot.Unavailable
            result = response.json()
            if response.status_code == 201 and result.get("investor") == portal.account["user"]:
                if type(result.get("id")) is not int or result["id"] <= 0:
                    raise pilot.Unavailable
                messages.success(request, "Fondo publicado en el catálogo de pruebas.")
                if admin_site is not None:
                    return redirect("admin:pamm_admissions")
                return redirect("simulator:pamm_fondo_clientes", result["id"])
            if response.status_code != 400:
                raise pilot.Unavailable
            context["errors"] = result["errors"]
            status = 400
        if not creating:
            data = portal.catalog()
            context.update(funds=data["funds"], balance=data["balance"])
            if request.method == "POST":
                if request.POST.get("action") == "deposit" and scoped:
                    form = pilot.AmountForm(request.POST)
                    if form.is_valid():
                        result = portal.request("/deposit/", {"key": str(form.cleaned_data["key"]),
                                                "amount": str(form.cleaned_data["value"])})
                        if result.status_code == 302 and result.headers.get("Location") == "/deposit/":
                            messages.success(request, "Depósito de prueba acreditado.")
                            return redirect(request.path)
                    context["error"] = "No se pudo acreditar el depósito ficticio. Revisa el importe y el saldo."
                    return render(request, template, context, status=400)
                pool_id = request.POST.get("fund", "")
                row = next((f for f in data["funds"] if str(f["id"]) == pool_id), None)
                if row is None:
                    raise Http404
                if request.POST.get("action") == "leave":
                    result = portal.request(f"/pamm/fondos/{row['id']}/invertir/", {
                        "action": "leave", "membership": request.POST.get("membership", "")}, api=True)
                    if result.status_code == 404:
                        raise Http404
                    if result.status_code not in (200, 409):
                        raise pilot.Unavailable
                    record = result.json()
                    if record["fund"] != row["id"] or record["investor"] != portal.account["user"]:
                        raise pilot.Unavailable
                    if result.ok:
                        messages.success(request, f"Has salido de {row['name']}.")
                        return redirect("simulator:pamm_fondos_catalogo")
                    context["error"] = record["error"]
                    return render(request, template, context, status=409)
                contribution_url = reverse("simulator:pamm_fondo_inversion", args=[row["id"]]) + "#aporte-billetera"
                if row["joined"]:
                    return redirect(contribution_url)
                if row["accepting"]:
                    result = portal.request(f"/pamm/fondos/{row['id']}/invertir/",
                                            {"attempt": request.POST.get("attempt", "0")}, api=True)
                    if result.status_code == 200 and result.headers.get("Content-Type","").startswith("application/json"):
                        record = result.json()
                        if record.get("investor") != portal.account["user"] or "admission" not in record:
                            raise pilot.Unavailable
                        messages.info(request, "Consulta el estado de tu solicitud en el fondo.")
                        return redirect("simulator:pamm_fondos_catalogo")
                    if (result.status_code == 302 and result.headers.get("Location", "").split("#")[0]
                            == f"/pamm/inversion/{row['id']}/"):
                        return redirect(contribution_url)
                context["error"] = "El fondo tiene los aportes pausados. Actualiza el catálogo."
                status = 409
            if not scoped:
                context["atlas"] = portal.read(pilot.INVESTMENT)
    except (requests.RequestException, pilot.Unavailable, KeyError, ValueError):
        context["error"] = "No se pudo consultar el ensayo. Vuelve a abrir esta página para comprobar su estado."
        status = 503
    finally:
        if logged_in:
            try:
                portal.request("/salir/", {})
            except (requests.RequestException, pilot.Unavailable):
                pass
        portal.http.close()
    return render(request, template, context, status=status)
