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
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.crypto import salted_hmac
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
        self.investment = INVESTMENT
        self.execution_account = "atlas-local-1"
        self.http = requests.Session()
        self.http.trust_env = False

    def request(self, path, data=None, *, api=False, json_body=False):
        headers = {"Accept": MEDIA if api else "text/html"}
        if data is not None:
            headers["X-CSRFToken"] = self.http.cookies.get("pamm_reparto_csrf", "")
        body = {"json": data} if json_body else {"data": data}
        response = self.http.request("GET" if data is None else "POST", BASE + path, **body,
                                     headers=headers, allow_redirects=False, timeout=(2, 6))
        if response.headers.get("X-PAMM-Local") != "reparto-participacion-individual":
            raise Unavailable
        return response

    def login(self, *, existing_only=False):
        if self.request("/ingresar/").status_code != 200:
            raise Unavailable
        if "signup_key" in self.account:
            self.http.headers["Authorization"] = "Bearer " + self.account["signup_key"]
            try:
                response = self.request("/integracion/alta-fondos/", {
                    "customer": str(self.account["site_user_id"]), "label": self.account["label"],
                    "password": self.account["password"],
                    "existing_only": "1" if existing_only else "0",
                })
            finally:
                self.http.headers.pop("Authorization", None)
            if existing_only and response.status_code == 404:
                return False
            if response.status_code != 204:
                raise Unavailable
        response = self.request("/ingresar/", {"username": self.account["user"],
                                               "password": self.account["password"], "next": "/"})
        if response.status_code != 302 or response.headers.get("Location") != "/":
            raise Unavailable

        return True

    def read(self, path, data=None):
        response = self.request(path, data, api=True)
        if response.status_code not in (200, 400) or not response.headers.get("Content-Type","").startswith("application/json"):
            raise Unavailable
        record = response.json()
        if record["investor"] != self.account["user"] or record["account"] != self.execution_account:
            raise Unavailable
        return record

    def catalog(self):
        response = self.request("/pamm/fondos/", api=True)
        if response.status_code != 200 or not response.headers.get("Content-Type", "").startswith("application/json"):
            raise Unavailable
        data = response.json()
        if data.get("investor") != self.account["user"] or not isinstance(data.get("funds"), list):
            raise Unavailable
        if self.account.get("scope") == "fondos":
            allowed = self.account.get("manager_users", (self.account.get("manager_user"),))
            data["funds"] = [row for row in data["funds"] if row.get("offer_visible") or row["own"] or row["joined"]
                             or row["manager_user"] in allowed]
        return data

    def confirm(self, terms):
        return self.submit(self.investment + "aportar/", dict(terms, action="request", source="investment"))

    def submit(self, path, data):
        response = self.request(path, data, api=True)
        if response.status_code == 302 and response.headers.get("Location") == self.investment:
            return ""
        if response.status_code == 400 and response.headers.get("Content-Type","").startswith("application/json"):
            return response.json().get("error") or "Revisa los datos de la solicitud."
        if response.status_code == 404:
            return "La solicitud ya no está disponible."
        raise Unavailable


def catalog_account(user):
    return user.is_authenticated and user.is_active


def catalog_profile(user):
    if not catalog_account(user):
        raise PermissionDenied
    if account_file(user).is_file():
        existing = demo_account(user)
        if existing.get("scope") == "fondos" or (user.pk == 1 and user.username == "ADMIN2"):
            return existing
    config_file = Path(getattr(settings, "PAMM_CATALOG_SIGNUP_FILE", "/etc/trx_sim/pamm-catalogo.json"))
    try:
        keys = json.loads(config_file.read_text())
        signup_key, seed = keys["signup"], keys["wallet_seed"]
        if not all(isinstance(v, str) and len(v) >= 40 for v in (signup_key, seed)):
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise Unavailable from exc
    from .models import ReferralAttribution
    parent_id = ReferralAttribution.objects.filter(referred_user=user).values_list("referral__user_id", flat=True).first()
    parents = [f"pamm-cliente-{parent_id}", f"pamm-web-{parent_id}"] if parent_id else []
    username = f"pamm-cliente-{user.pk}"
    label = user.get_username() if "@" not in user.get_username() else f"Cliente {user.pk}"
    return {"scope": "fondos", "site_user_id": user.pk, "user": username, "label": label,
            "signup_key": signup_key, "manager_users": parents,
            "password": salted_hmac("pamm.catalog.wallet.v1", username, secret=seed, algorithm="sha256").hexdigest()}


def demo_account(user):
    try:
        account = json.loads(account_file(user).read_text())
    except (OSError, ValueError):
        raise PermissionDenied
    if not isinstance(account, dict) or account.get("site_user_id") != user.pk:
        raise PermissionDenied
    if account.get("scope") == "fondos":
        if (not user.is_active or user.is_superuser or account.get("user") != f"pamm-web-{user.pk}"
                or account.get("role") not in ("gestor", "inversor")):
            raise PermissionDenied
        staff_identity = account.get("staff_manager_username")
        if user.is_staff:
            from .permission_levels import is_owner_root
            if (staff_identity != user.get_username() or account["role"] != "gestor"
                    or account.get("manager_user") != account["user"] or is_owner_root(user)):
                raise PermissionDenied
        elif staff_identity is not None:
            raise PermissionDenied
        return account
    if not account.get("user", "").startswith("inversor-"):
        raise PermissionDenied
    return account


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def investment(request, pool_id=None):
    if pool_id is not None and not catalog_account(request.user):
        raise PermissionDenied
    if not request.user.is_active or (pool_id is None and not account_file(request.user).is_file()):
        raise PermissionDenied
    if request.user.is_staff:
        return staff_require_2fa(_investment)(request, pool_id)
    return _investment(request, pool_id)


def _investment(request, pool_id=None):
    context = {"key": "atlas", "page": "inversion", "active_section": "pamm", "form_key": str(uuid4()),
               "redemption_key": str(uuid4())}
    context["show_catalog"] = catalog_account(request.user)
    try:
        account = demo_account(request.user) if pool_id is None else catalog_profile(request.user)
    except Unavailable:
        context["error"] = "El catálogo de pruebas no está disponible."
        return render(request, "simulator/pamm_demo/adelanto/inversion_cliente.html", context, status=503)
    context["show_atlas"] = account.get("scope") != "fondos"
    if pool_id is None and account.get("scope") == "fondos":
        return redirect("simulator:pamm_fondos_catalogo")
    portal = TrialPortal(account)
    logged_in = False
    status = 200
    owner = [request.user.pk, account["user"]]
    try:
        portal.login()
        logged_in = True
        if pool_id is not None:
            listing = next((f for f in portal.catalog()["funds"] if f["id"] == pool_id and f["joined"]), None)
            if listing is None:
                raise Http404
            portal.investment = f"/pamm/inversion/{pool_id}/"
            portal.execution_account = listing["account"]
            owner.append(listing["account"])
            context["listing"] = listing
        action = request.POST.get("action") if request.method == "POST" else None
        if action in ("redeem", "cancel"):
            if action == "redeem":
                form = RedemptionForm(request.POST)
                error = "Introduce un porcentaje entre 0,01 y 100 y revisa el período."
                if form.is_valid():
                    error = portal.submit(portal.investment, dict(form.cleaned_data, action="request", kind="rescate"))
            else:
                ref = request.POST.get("movement", "")
                error = "Selecciona una de tus solicitudes pendientes."
                if ref.isascii() and ref.isdecimal() and len(ref) <= 18:
                    error = portal.submit(portal.investment, {"action": "cancel", "movement": ref})
            if not error:
                messages.success(request, "Rescate ficticio registrado." if action == "redeem" else "Solicitud cancelada.")
                return redirect(request.path)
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
                return redirect(request.path)
            context["error"] = error
            status = 400
        elif action == "review":
            form = AmountForm(request.POST)
            if form.is_valid():
                review = portal.read(portal.investment + "aportar/", {"action": "review", "value": str(form.cleaned_data["value"]),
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
        fund = portal.read(portal.investment)
        context["fund"] = fund
        minimum = Decimal(context["listing"]["minimum"]) if pool_id is not None else Decimal("0.01")
        context["sufficient_balance"] = Decimal(fund["balance"]) >= minimum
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
