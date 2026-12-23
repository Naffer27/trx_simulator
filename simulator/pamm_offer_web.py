"""Broker-shell views for offers held only in the fictitious wallet service."""
import json
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4
import requests
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404, HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from . import pamm_customer_pilot as pilot
from . import pamm_staff_portal as staff
from .two_factor import staff_require_2fa


@contextmanager
def session(user, *, existing_only=False):
    client = pilot.TrialPortal(pilot.catalog_profile(user))
    logged = False
    try:
        if existing_only:
            if not client.login(existing_only=True):
                yield None
                return
        else:
            client.login()
        logged = True
        yield client
    finally:
        if logged:
            try:
                client.request("/salir/", {})
            except (requests.RequestException, pilot.Unavailable):
                pass
        client.http.close()


def read(client, path, data=None):
    result = client.request(path, data, api=True)
    if result.status_code == 404:
        raise Http404
    if result.status_code not in (200,400) or not result.headers.get("Content-Type","").startswith("application/json"):
        raise pilot.Unavailable
    return result.json(), result.status_code


@never_cache
@login_required
@require_http_methods(["GET","POST"])
def edit(request):
    return staff_require_2fa(editor)(request) if request.user.is_staff else editor(request)


@never_cache
@staff_require_2fa
@require_http_methods(["GET","POST"])
def admin_edit(request, admin_site):
    if not staff.can_edit(request.user):
        raise PermissionDenied
    return editor(request, admin_site)


def editor(request, admin_site=None):
    template = "pamm_config/crear_fondo.html" if admin_site else "simulator/pamm_demo/adelanto/crear.html"
    ctx = dict(admin_site.each_context(request)) if admin_site else {}
    ctx.update(title="Crear mi PAMM", admin_creation=bool(admin_site), active_section="pamm_crear",
               ref=uuid4(), v=0, state="draft", fields={"symbols":["XAU/USD","EUR/USD"],"risk":"Medio","fee":"20","minimum":"100"}, symbols=["XAU/USD","EUR/USD","BTC/USD","GBP/USD"],
               risks=["Bajo","Medio","Alto"], manager=request.user.get_username(), tab=request.GET.get("tab","edit"),
               steps=[("draft","1 Borrador"),("review","2 En revisión"),("approved","3 Aprobado"),("open","4 Abierto a clientes")])
    status = 200
    try:
        raw = request.POST.get("ref") if request.method == "POST" else request.GET.get("oferta")
        try:
            ref = UUID(raw) if raw else None
        except ValueError:
            raise Http404
        with session(request.user) as client:
            offers, _ = read(client, "/pamm/ofertas/")
            ctx.update(offers)
            if ctx["tab"] == "clients":
                ctx["managed"] = [row for row in client.catalog()["funds"] if row["own"]]
            if ref and (request.method == "GET" or request.POST.get("version") != "0"):
                selected, _ = read(client,f"/pamm/ofertas/{ref}/")
                ctx.update(item=selected,ref=ref,v=selected["version"],state=selected["status"],fields=selected["terms"])
                if selected.get("key"):
                    ctx["share_link"] = request.build_absolute_uri(reverse("simulator:pamm_offer_invite",args=[selected["key"]]))
            if ctx["tab"] == "master":
                if not ref or ctx["state"] != "open":
                    raise Http404
                if request.method == "GET":
                    return redirect("simulator:pamm_offer_charts", ref=ref)
                endpoint = f"/pamm/ofertas/{ref}/terminal/"
                if request.method == "POST":
                    payload = {k:request.POST.get(k,"") for k in ("side","key","symbol","quantity","period")}
                    result, status = read(client,endpoint,payload)
                    if status == 200:
                        messages.info(request, "Orden de prueba: " + {"filled":"ejecutada","rejected":"rechazada","unknown":"por conciliar"}.get(result["status"],result["status"]))
                        return redirect(request.get_full_path())
                    ctx["error"] = result["error"]
                ctx["terminal"], _ = read(client,endpoint)
                ctx["order_key"] = str(uuid4())
            elif request.method == "POST":
                if ref is None:
                    raise Http404
                data = {k:request.POST.get(k,"") for k in ("action","version","name","description","risk","fee","minimum","visibility","redemption","confirm","profit_mode")}
                data["symbols"] = request.POST.getlist("symbols")
                rec, status = read(client,f"/pamm/ofertas/{ref}/",data)
                if status == 200:
                    if rec.get("deleted"):
                        messages.success(request,"Borrador eliminado.")
                        return redirect(request.path)
                    return redirect(request.path+"?oferta="+str(ref))
                ctx.update(error=rec["error"], fields=data, ref=ref)
    except (requests.RequestException, pilot.Unavailable):
        ctx["error"] = "El servicio de ofertas de prueba no está disponible."
        status = 503
    return render(request,template,ctx,status=status)


@never_cache
@staff_require_2fa
@require_http_methods(["GET","POST"])
def admin_review(request, admin_site):
    if not staff.can_edit(request.user):
        raise PermissionDenied
    ctx = {**admin_site.each_context(request), "title":"Revisar ofertas PAMM"}
    status = 200
    try:
        if request.method == "POST":
            data = {k:request.POST.get(k,"") for k in ("reference","version","decision","share","note")}
            result,status = staff.trial("offers",{},data)
            if status == 200:
                messages.success(request,"Decisión registrada.")
                return redirect(request.path)
            ctx["error"] = result["error"]
        result,_ = staff.trial("offers",{})
        ctx.update(result)
    except pilot.Unavailable:
        ctx["error"] = "La bandeja de prueba no está disponible."
        status = 503
    return render(request,"pamm_config/revisar_ofertas.html",ctx,status=status)


@never_cache
@login_required
@require_http_methods(["GET","POST"])
def invite(request,key):
    return staff_require_2fa(landing)(request,key) if request.user.is_staff else landing(request,key)


def landing(request,key):
    try:
        with session(request.user) as client:
            row,status = read(client,f"/pamm/oferta-invitada/{key}/",{} if request.method=="POST" else None)
            if request.method == "POST" and status == 200:
                return redirect(reverse("simulator:pamm_fondos_catalogo") + "#fondo-" + str(row["pool"]))
    except (pilot.Unavailable, requests.RequestException):
        row,status = {"error":"El catálogo de ensayo no está disponible."},503
    return render(request,"simulator/pamm_demo/adelanto/invitacion.html",row,status=status)


@never_cache
@login_required
@require_http_methods(["GET"])
def home_charts(request):
    if request.user.is_staff:
        return staff_require_2fa(_home_charts)(request)
    return _home_charts(request)


def _home_charts(request):
    try:
        with session(request.user, existing_only=True) as client:
            if client is None:
                return HttpResponse(status=204)
            active, _ = read(client, "/pamm/ofertas/?vista=gestor")
            names = {fund["id"]: fund["name"] for fund in active["funds"]}
            if not names:
                return HttpResponse(status=204)
            owned, _ = read(client, "/pamm/ofertas/")
            funds = [{"name": names[offer["pool"]], "reference": UUID(offer["reference"])}
                     for offer in owned["offers"] if offer["status"] == "open" and offer["pool"] in names]
    except (pilot.Unavailable, requests.RequestException, KeyError, TypeError, ValueError):
        return HttpResponse(status=503)
    if not funds:
        return HttpResponse(status=204)
    funds.sort(key=lambda fund: (fund["name"].casefold(), fund["reference"]))
    response = render(request, "simulator/pamm_demo/adelanto/home_charts.html", {"funds": funds})
    response["X-PAMM-Fragment"] = "home-charts"
    return response


@require_http_methods(["GET"])
def charts_asset(request, asset):
    root = Path(__file__).resolve().parent.parent
    files = {
        "library": root / "simulator/tests/fixtures/lightweight-charts.4.1.1.standalone.production.js",
        "adapter": root / "pamm_wallet/static/pamm_wallet/terminal.js",
    }
    return FileResponse(files[asset].open("rb"), content_type="application/javascript")


@never_cache
@require_http_methods(["GET", "POST"])
def charts(request, ref, *, data=False):
    if data and request.method == "GET":
        mode = request.headers.get("Sec-Fetch-Mode")
        accept = request.headers.get("Accept", "").split(",", 1)[0].split(";", 1)[0].strip().lower()
        if mode == "navigate" or (mode is None and accept in ("text/html", "application/xhtml+xml")):
            return redirect("simulator:pamm_offer_charts", ref=ref)
    return _authenticated_charts(request, ref, data=data)


@login_required
def _authenticated_charts(request, ref, *, data):
    if request.user.is_staff:
        return staff_require_2fa(_charts)(request, ref, data=data)
    return _charts(request, ref, data=data)


def _charts(request, ref, *, data):
    if request.method == "POST" and not data:
        return HttpResponseNotAllowed(["GET"])
    payload = None
    if request.method == "POST":
        if request.content_type != "application/json":
            return JsonResponse({"error": "La orden debe enviarse como JSON."}, status=415)
        try:
            payload = json.loads(request.body)
        except (ValueError, UnicodeError):
            payload = None
        if not isinstance(payload, dict):
            return JsonResponse({"error": "Orden inválida."}, status=400)
    try:
        with session(request.user) as client:
            offer, _ = read(client, f"/pamm/ofertas/{ref}/")
            if offer.get("reference") != str(ref) or offer.get("status") != "open" or not offer.get("pool"):
                raise Http404
            pool = offer["pool"]
            native = offer.get("trading_account_id")
            if type(native) is int and native > 0:
                from .trading_lock import require_trading_unlock
                if data:
                    if request.method != "GET":
                        return JsonResponse({"error":"Opera desde MB Charts PAMM."},status=409)
                    if request.GET.get("acceso") == "1":
                        # A background access check must not replace the return URL of a tab awaiting unlock.
                        from .trading_lock import enabled, is_unlocked
                        if enabled() and not is_unlocked(request):
                            return HttpResponse(status=403)
                        def native_access(request):
                            return JsonResponse({"offer":str(ref),"pool":pool,"account":native})
                        return require_trading_unlock(native_access)(request)
                else:
                    def open_master(request):
                        return redirect(reverse("simulator:pamm_offer_charts",args=[ref])+"nativo/")
                    return require_trading_unlock(open_master)(request)
            endpoint = f"/dashboard/v2/pamm/{pool}/"
            result = client.request(endpoint, payload, api=True, json_body=payload is not None)
            if result.status_code in (403, 404):
                raise Http404
            if result.status_code not in (200, 400, 409) or not result.headers.get("Content-Type", "").startswith("application/json"):
                raise pilot.Unavailable
            record = result.json()
            if result.status_code == 200:
                state = record if payload is None else record["state"]
                if state["pool"] != pool:
                    raise pilot.Unavailable
            if data:
                return JsonResponse(record, status=result.status_code)
            if result.status_code != 200:
                raise pilot.Unavailable
            return render(request, "simulator/trade/desktop_v2.html", {
                "pamm_terminal": True, "broker_offer": str(ref), "account_id": pool,
                "pool_name": state["account"]["id"],
                "fund_url": reverse("simulator:pamm_account_detail", args=[pool]),
                "endpoint": reverse("simulator:pamm_offer_chart_data", args=[ref]),
            })
    except (requests.RequestException, pilot.Unavailable, KeyError, ValueError):
        if data:
            return JsonResponse({"error": "No se pudo consultar la cuenta maestra."}, status=503)
        return render(request, "simulator/pamm_demo/adelanto/chart_unavailable.html", status=503)
