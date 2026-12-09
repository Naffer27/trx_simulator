"""Invite-only view of each customer's separately provisioned fictitious investment."""
import json
from pathlib import Path
from decimal import Decimal
from uuid import uuid4

import requests
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .two_factor import staff_require_2fa


BASE = "http://127.0.0.1:18977"
INVESTMENT = "/pamm/inversion/1/"
CONTRIBUTION = INVESTMENT + "aportar/"
MEDIA = "application/vnd.moneybroker.pamm-investor+json"
SALT = "pamm-customer-demo.contribution.v1"


def account_file(user):
    directory = Path(getattr(settings, "PAMM_DEMO_ACCOUNTS_DIR", "/etc/trx_sim/pamm-demo"))
    return directory / f"{int(user.pk)}.json"


class Unavailable(Exception):
    pass


class AmountForm(forms.Form):
    value = forms.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))
    key = forms.UUIDField()


class RedemptionForm(forms.Form):
    value = forms.DecimalField(min_value=Decimal("0.01"), max_value=100, decimal_places=2)
    key = forms.UUIDField()
    period = forms.IntegerField(min_value=1)
    redemption_mode = forms.ChoiceField(choices=[("request", "Al solicitar"), ("close", "Al cierre")])


class TrialPortal:
    def __init__(self, account):
        self.account = account
        self.http = requests.Session()
        self.http.trust_env = False

    def request(self, path, data=None, *, api=False):
        headers = {"Accept": MEDIA if api else "text/html"}
        if data is not None:
            headers["X-CSRFToken"] = self.http.cookies.get("pamm_reparto_csrf", "")
        response = self.http.request("GET" if data is None else "POST", BASE + path, data=data,
                                     headers=headers, allow_redirects=False, timeout=(2, 6))
        if response.headers.get("X-PAMM-Local") != "reparto-participacion-individual":
            raise Unavailable
        return response

    def login(self):
        if self.request("/ingresar/").status_code != 200:
            raise Unavailable
        response = self.request("/ingresar/", {"username": self.account["user"],
                                               "password": self.account["password"], "next": "/"})
        if response.status_code != 302 or response.headers.get("Location") != "/":
            raise Unavailable

    def read(self, path, data=None):
        response = self.request(path, data, api=True)
        if response.status_code not in (200, 400) or not response.headers.get("Content-Type","").startswith("application/json"):
            raise Unavailable
        record = response.json()
        if record["investor"] != self.account["user"] or record["account"] != "atlas-local-1":
            raise Unavailable
        return record

    def confirm(self, terms):
        return self.submit(CONTRIBUTION, dict(terms, action="request", source="investment"))

    def submit(self, path, data):
        response = self.request(path, data, api=True)
        if response.status_code == 302 and response.headers.get("Location") == INVESTMENT:
            return ""
        if response.status_code == 400 and response.headers.get("Content-Type","").startswith("application/json"):
            return response.json().get("error") or "Revisa los datos de la solicitud."
        if response.status_code == 404:
            return "La solicitud ya no está disponible."
        raise Unavailable


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def investment(request):
    if not request.user.is_active or not account_file(request.user).is_file():
        raise PermissionDenied
    if request.user.is_staff:
        return staff_require_2fa(_investment)(request)
    return _investment(request)


def _investment(request):
    context = {"key": "atlas", "page": "inversion", "active_section": "pamm", "form_key": str(uuid4()),
               "redemption_key": str(uuid4())}
    try:
        account = json.loads(account_file(request.user).read_text())
    except (OSError, ValueError):
        raise PermissionDenied
    if account.get("site_user_id") != request.user.pk or not account.get("user","").startswith("inversor-"):
        raise PermissionDenied
    portal = TrialPortal(account)
    logged_in = False
    status = 200
    owner = [request.user.pk, account["user"]]
    try:
        portal.login()
        logged_in = True
        action = request.POST.get("action") if request.method == "POST" else None
        if action in ("redeem", "cancel"):
            if action == "redeem":
                form = RedemptionForm(request.POST)
                error = "Introduce un porcentaje entre 0,01 y 100 y revisa el período."
                if form.is_valid():
                    error = portal.submit(INVESTMENT, dict(form.cleaned_data, action="request", kind="rescate"))
            else:
                ref = request.POST.get("movement", "")
                error = "Selecciona una de tus solicitudes pendientes."
                if ref.isascii() and ref.isdecimal() and len(ref) <= 18:
                    error = portal.submit(INVESTMENT, {"action": "cancel", "movement": ref})
            if not error:
                messages.success(request, "Rescate ficticio registrado." if action == "redeem" else "Solicitud cancelada.")
                return redirect("simulator:pamm_cliente_piloto")
            context["error"] = error
            status = 400
        elif action == "confirm":
            try:
                signed = signing.loads(request.POST.get("review",""), salt=SALT, max_age=1800)
                if signed["owner"] != owner:
                    raise PermissionDenied
                error = portal.confirm(signed["terms"])
            except signing.BadSignature:
                error = "La revisión caducó o cambió. Revisa el aporte otra vez."
            if not error:
                messages.success(request, "Aporte ficticio registrado. Consulta su estado en Mis solicitudes.")
                return redirect("simulator:pamm_cliente_piloto")
            context["error"] = error
            status = 400
        elif action == "review":
            form = AmountForm(request.POST)
            if form.is_valid():
                review = portal.read(CONTRIBUTION, {"action": "review", "value": str(form.cleaned_data["value"]),
                                                    "key": str(form.cleaned_data["key"])})
                if not review["error"]:
                    terms = dict(key=review["key"], value=review["amount"], period=review["period"],
                                 fee_version=review["public_fee"], client_fee=review["personal_fee"])
                    context.update(review=review, signature=signing.dumps({"owner": owner, "terms": terms}, salt=SALT))
                else:
                    context["error"] = review["error"]
                    status = 400
            else:
                context["error"] = "Introduce un importe positivo en USD con un máximo de dos decimales."
                status = 400
        elif request.method == "POST":
            raise PermissionDenied
        context["fund"] = portal.read(INVESTMENT)
    except (requests.RequestException, Unavailable, KeyError, ValueError):
        context["error"] = "La demo no pudo actualizarse. Consulta Mis solicitudes antes de repetir un aporte."
        status = 503
    finally:
        if logged_in:
            try:
                portal.request("/salir/", {})
            except (requests.RequestException, Unavailable):
                pass
        portal.http.close()
    return render(request, "simulator/pamm_demo/adelanto/inversion_cliente.html", context, status=status)
