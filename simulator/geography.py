"""Territorial classification. No return value here authorizes or rejects an operation."""
from datetime import date
from dataclasses import dataclass

from django import forms
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from . import aml
from .aml_models import GeoPolicy, GeoDeclaration, DueDiligence
from .models import KYCProfile

CHANNELS = {
    "account": "Apertura REAL", "fund": "Recarga desde cartera",
    "deposit": "Depósito por PSP", "luma": "Depósito por Luma",
    "challenge": "Desafíos · cartera, PSP y altas externas",
    "trading": "Trading · nuevas exposiciones y pendientes",
    "pamm": "PAMM REAL · simulación", "withdraw": "Retiro · revisión humana",
    "card": "Tarjeta · simulación", "wire": "Transferencia bancaria · simulación",
}
OPTIONS = {"allow": "Permitir", "review": "Revisar", "flag": "Señalar restricción"}
REASONS = {
    "pending": "Identidad pendiente", "unknown": "País sin declarar", "conflict": "Países distintos", "unverified": "Identidad rechazada",
    "invalid": "Dato ilegible", "age_missing": "Falta fecha de nacimiento",
    "age_conflict": "Fechas distintas", "age": "Edad inferior al mínimo",
    "missing": "Sin política aprobada", "expired": "Política vencida",
    "policy": "Criterio por producto", "free": "Acceso libre", "stale": "Declaración por actualizar",
    "exit": "Salida protegida", "retired": "Política retirada",
}
SOURCES = {"none": "Sin datos", "kyc": "KYC", "declared": "Declaración voluntaria",
           "pending": "KYC en revisión", "aml": "Declaración AML", "test": "Ensayo"}
FREE = {"register", "demo", "login", "support"}
EXIT = {"close", "reduce", "cancel", "refund", "wallet_return"}
STATES = {"open": "Sin revisar", "assigned": "En revisión", "escalated": "Escalado",
          "resolved": "Resuelto", "noted": "Sin incidencia"}


def latest(code):
    return GeoPolicy.objects.filter(code=code, published__isnull=False).order_by("-published", "-id").first()


def active():
    return any(r.channels and (not r.until or r.until >= timezone.localdate()) for r in current_rules().values())


@dataclass(frozen=True)
class Facts:
    code: str = ""
    source: str = "none"
    issue: str = ""
    age: int | None = None


@sensitive_variables()
def facts(uid, today):
    """Compare sources, never replace a KYC country with a self-declaration."""
    profile = KYCProfile.objects.filter(user_id=uid).only("country","status","submitted_at").first()
    declared = GeoDeclaration.objects.filter(subject=uid).order_by("-pk").first()
    code = aml.country_code(profile.country) if profile else ""
    source = "kyc" if code else "none"
    if profile and profile.status == KYCProfile.STATUS_PENDING:
        source = "pending"
    if profile and profile.status == KYCProfile.STATUS_REJECTED:
        return Facts(code, source, "unverified")
    if profile and (profile.country or "").strip() and not code:
        return Facts("", source, "invalid")
    rows = []
    if profile:
        for q in (profile.declarations.all(), profile.declarations.filter(state=DueDiligence.State.DONE)):
            rec = q.order_by("-pk").first()
            if rec and rec.pk not in [r.pk for r in rows]:
                rows.append(rec)
    if not code and declared:
        code, source = declared.code, "declared"
    if not code and rows:
        code, source = rows[0].country, "aml"
    codes = [r.country for r in rows]
    if declared:
        codes.append(declared.code)
    if not code:
        return Facts("", source, "unknown")
    if code not in aml.COUNTRIES or any(c != code for c in codes):
        return Facts(code, source, "conflict")
    births = set()
    try:
        for r in rows:
            births.add(date.fromisoformat(aml.details(r)[0]["birth"]))
        if declared and declared.encrypted:
            data, _ = aml.decrypt(f"geo:{uid}:{declared.pk}:{code}", declared.encrypted)
            births.add(date.fromisoformat(data["birth"]))
    except (Http404, ValueError, KeyError, TypeError, IndexError, OverflowError):
        return Facts(code, source, "invalid")
    if profile and (profile.status == KYCProfile.STATUS_PENDING or (profile.country and profile.status != KYCProfile.STATUS_APPROVED)):
        return Facts(code,source,"pending")
    if len(births) > 1:
        return Facts(code, source, "age_conflict")
    if rows and (rows[0].state == DueDiligence.State.UPDATE or
                 (rows[0].next_check and rows[0].next_check <= today) or
                 (profile.submitted_at and profile.submitted_at > rows[0].submitted_at) or
                 (rows[0].expires and rows[0].expires < today)):
        return Facts(code, source, "stale")
    age = aml.years(next(iter(births)), today) if births else None
    if age is not None and not 0 <= age <= 125:
        return Facts(code, source, "invalid")
    return Facts(code, source, age=age)


def classify(person, channel, rule, today):
    if channel in FREE:
        return "allow", "free"
    if channel in EXIT:
        return "allow", "exit"
    if channel not in CHANNELS:
        raise ValueError("Canal desconocido")
    if person.issue or not person.code:
        return "review", person.issue or "unknown"
    if not rule or rule.code != person.code:
        return "review", "missing"
    if not rule.channels:
        return "review", "retired"
    if rule.until and rule.until < today:
        return "review", "expired"
    if rule.minimum and person.age is None:
        return "review", "age_missing"
    if rule.minimum and person.age < rule.minimum:
        return ("review" if channel == "withdraw" else "flag"), "age"
    result = rule.channels.get(channel, "review")
    if result not in OPTIONS or (channel == "withdraw" and result == "flag"):
        result = "review"
    return result, "policy"


def prompt(user):
    if not user.is_authenticated or not active():
        return False
    person = facts(user.pk,timezone.localdate())
    if person.issue not in ("","unknown"):
        return "review"
    rule = latest(person.code) if person.code else None
    if not person.code or (rule and rule.minimum and person.age is None and
                           (not rule.until or rule.until >= timezone.localdate())):
        return "optional"
    return False


class Declaration(forms.Form):
    country = forms.ChoiceField(label="País de residencia", choices=aml.options(aml.COUNTRIES))
    birth = forms.DateField(label="Fecha de nacimiento", required=False,
                            widget=forms.DateInput(attrs={"type":"date"}), input_formats=["%Y-%m-%d"])

    def clean(self):
        data = super().clean()
        dob = data.get("birth")
        rule = latest(data.get("country",""))
        today = timezone.localdate()
        if dob and (dob >= today or aml.years(dob, today) > 125):
            self.add_error("birth","Revisa la fecha.")
        if dob and (not rule or not rule.minimum or (rule.until and rule.until < today)):
            self.add_error("birth","No se necesita fecha para este país. Deja el campo vacío.")
        return data


@login_required
@never_cache
@sensitive_post_parameters()
@sensitive_variables()
@require_http_methods(["GET","POST"])
def declaration(request):
    if not active() or not aml.enabled():
        raise Http404
    old = GeoDeclaration.objects.filter(subject=request.user.pk).order_by("-pk").first()
    form = Declaration(request.POST if request.method=="POST" else None,
                       initial={"country":old.code if old else ""})
    if request.method=="POST" and form.is_valid():
        code = form.cleaned_data["country"]
        birth = form.cleaned_data.get("birth")
        with transaction.atomic():
            row = GeoDeclaration.objects.create(subject=request.user.pk,code=code,encrypted=b"")
            if birth:
                row.encrypted = aml.encrypt(f"geo:{request.user.pk}:{row.pk}:{code}", {"birth":birth.isoformat()})
                row.save(update_fields=["encrypted"])
        return redirect("simulator:accounts")
    minimums = []
    for rule in current_rules().values():
        if rule.minimum and (not rule.until or rule.until>=timezone.localdate()):
            minimums.append(rule.code)
    return render(request,"simulator/geo_declaration.html",{"form":form,"minimums":minimums})


def current_rules():
    rules = {}
    for p in GeoPolicy.objects.filter(published__isnull=False).order_by("-published","-id"):
        rules.setdefault(p.code,p)
    return rules
