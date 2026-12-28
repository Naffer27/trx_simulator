"""Internal review only. No address searches or third-party screening are implied."""
import json
from datetime import date, timedelta
from pathlib import Path

from cryptography.fernet import InvalidToken
from django import forms
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST

from .aml_models import ComplianceAlert as Alert, CountryRule, DueDiligence as Review
from .models import KYCProfile
from .residence import ProofForm, _cipher, enabled, residence_context

COUNTRIES = json.loads(Path(__file__).with_name("aml_countries.json").read_text(encoding="utf8"))
CODES = {name.casefold(): code for code, labels in COUNTRIES.items() for name in [code, *labels]}
SOURCES = {"salary": ("Trabajo", "Employment"), "business": ("Negocio", "Business"),
           "savings": ("Ahorros", "Savings"), "investments": ("Inversiones", "Investments"),
           "other": ("Otro", "Other")}
PURPOSES = {"personal": ("Inversión personal", "Personal investment"),
            "hedge": ("Cobertura", "Hedging"), "other": ("Otro", "Other")}
PEP = {"yes": ("Sí", "Yes"), "no": ("No", "No"), "unsure": ("No estoy seguro", "Unsure")}
BLOCKED = "La política de país o edad requiere revisión antes de continuar. Contacta con soporte."


def country_code(value):
    return CODES.get((value or "").strip().casefold(), "")


def language(request):
    return int(request.COOKIES.get(settings.LANGUAGE_COOKIE_NAME) == "en")


def options(catalog, lang=0):
    rows = [(key, value[lang]) for key, value in catalog.items()]
    return [("", "—")] + sorted(rows, key=lambda item: item[1])


def years(birth, today):
    return today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))


@sensitive_variables()
def encrypt(label, data, image=b""):
    cipher = _cipher()
    if cipher is None:
        raise Http404
    header = json.dumps([label, data], ensure_ascii=False).encode()
    return cipher.encrypt(header + b"\n" + image)


@sensitive_variables()
def decrypt(label, blob):
    cipher = _cipher()
    if cipher is None:
        raise Http404
    try:
        text, image = cipher.decrypt(bytes(blob)).split(b"\n", 1)
        stored, data = json.loads(text)
        if stored != label:
            raise Http404
        return data, image
    except (InvalidToken, TypeError, ValueError):
        raise Http404 from None


def details(review):
    return decrypt(f"aml:{review.profile_id}:{review.pk}", review.data)


def flag(user_id, rule, source):
    return Alert.objects.get_or_create(user_id=user_id, rule=rule, source=source)[1]


def policy_flags(code, birth, today, rule):
    if not rule or rule.code != code:
        return []
    result = [Alert.Rule.COUNTRY] if rule.restricted else []
    if rule.min_age and birth and years(birth, today) < rule.min_age:
        result.append(Alert.Rule.AGE)
    return result


def entry_restricted(user):
    """New real inflows only. No rule is enabled on installation."""
    if not CountryRule.objects.filter(enforce=True).exists():
        return False
    profile = KYCProfile.objects.filter(user=user).only("country").first()
    code = country_code(profile.country) if profile else ""
    if not code:
        return False
    rule = CountryRule.objects.filter(code=code, enforce=True).first()
    if not rule:
        return False
    if rule.restricted:
        return True
    if not rule.min_age:
        return False
    # A new, unreviewed declaration must not clear a prior age restriction.
    seen = profile.declarations.filter(state=Review.State.DONE).first()
    newest = profile.declarations.first()
    for record in (seen, newest):
        if record:
            try:
                birth = date.fromisoformat(details(record)[0]["birth"])
            except (Http404, ValueError, TypeError, KeyError, IndexError, OverflowError):
                # Preserve an existing enforced legacy rule and return its normal review message.
                return True
            if years(birth, timezone.localdate()) < rule.min_age:
                return True
    return False


class DeclarationForm(forms.Form):
    previous = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    birth = forms.DateField(input_formats=["%Y-%m-%d"], widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    expires = forms.DateField(required=False, input_formats=["%Y-%m-%d"],
                              widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    indefinite = forms.BooleanField(required=False)
    source = forms.ChoiceField()
    purpose = forms.ChoiceField()
    pep = forms.ChoiceField()
    ties = forms.ChoiceField(required=False)
    image = forms.FileField(required=False, widget=forms.FileInput(attrs={"accept":"image/png,image/jpeg"}))

    def __init__(self, *args, lang=0, renewal=False, **kwargs):
        super().__init__(*args, auto_id="aml_%s", **kwargs)
        self.fields["source"].choices = options(SOURCES, lang)
        self.fields["purpose"].choices = options(PURPOSES, lang)
        self.fields["pep"].choices = options(PEP, lang)
        self.fields["ties"].choices = [("", "—")] + options(PEP, lang)
        if not renewal:
            del self.fields["image"]
        else:
            self.fields["image"].required = True
        self.fields["birth"].widget.attrs["max"] = (timezone.localdate() - timedelta(days=1)).isoformat()
        self.fields["expires"].widget.attrs["min"] = timezone.localdate().isoformat()

    def clean_birth(self):
        birth = self.cleaned_data["birth"]
        today = timezone.localdate()
        if birth >= today or years(birth, today) > 125:
            raise forms.ValidationError("Revisa la fecha de nacimiento.")
        return birth

    def clean_image(self):
        if self.cleaned_data.get("image"):
            return ProofForm.clean_image(self)
        return b""

    def clean(self):
        data = super().clean()
        expiry = data.get("expires")
        if bool(expiry) == data.get("indefinite"):
            self.add_error("expires", "Indica el vencimiento o marca que el documento no vence.")
        elif expiry and expiry < timezone.localdate():
            self.add_error("expires", "El documento ya venció.")
        return data


def can_update(last, today, profile):
    return (not last or last.country != country_code(profile.country) or last.state == Review.State.UPDATE
            or (profile.submitted_at and last.submitted_at < profile.submitted_at)
            or (last.expires and last.expires < today)
            or (last.state == Review.State.DONE and (
                (last.next_check and last.next_check <= today)
                or (last.expires and last.expires <= today + timedelta(days=30)))))


def customer_context(request, profile, form=None):
    if not enabled() or profile.status not in ("pending", "approved"):
        return {}
    last = profile.declarations.defer("data").first()
    today = timezone.localdate()
    expired = bool(last and last.expires and last.expires < today)
    upcoming = bool(last and last.expires and last.expires <= today + timedelta(days=30))
    if form is None and can_update(last, today, profile):
        form = DeclarationForm(lang=language(request), renewal=upcoming,
                               initial={"previous": last.pk if last else 0})
    return {"show_aml": True, "declaration_form": form, "last_declaration": last,
            "renew_image": upcoming, "id_expired": expired}


@login_required
@require_POST
@never_cache
@sensitive_post_parameters()
@sensitive_variables()
def submit(request):
    if not enabled():
        raise Http404
    profile = get_object_or_404(KYCProfile, user=request.user, status__in=["pending", "approved"])
    last = profile.declarations.defer("data").first()
    today = timezone.localdate()
    if not can_update(last, today, profile):
        return redirect("simulator:kyc")
    renewal = bool(last and last.expires and last.expires <= today + timedelta(days=30))
    form = DeclarationForm(request.POST, request.FILES, lang=language(request), renewal=renewal)
    if not form.is_valid():
        return render(request, "simulator/kyc.html", dict(
            kyc=profile, active_section="kyc", **residence_context(profile),
            **customer_context(request, profile, form)), status=400)
    data = form.cleaned_data
    submitted_for = profile.submitted_at
    with transaction.atomic():
        profile = get_object_or_404(KYCProfile.objects.select_for_update(),
                                    pk=profile.pk, user=request.user, status__in=["pending", "approved"])
        current = profile.declarations.defer("data").first()
        if (submitted_for != profile.submitted_at or (current.pk if current else 0) != data["previous"] or
                (last.pk if last else 0) != data["previous"] or not can_update(current, today, profile)):
            return redirect("simulator:kyc")
        code = country_code(profile.country)
        record = profile.declarations.create(country=code, expires=data.get("expires"), data=b"")
        record.data = encrypt(f"aml:{profile.pk}:{record.pk}", {
            "birth": data["birth"].isoformat(), "source": data["source"], "purpose": data["purpose"],
            "pep": data["pep"], "ties": data["ties"], "country": code, "issued_for": profile.submitted_at.isoformat() if profile.submitted_at else "",
        }, data.get("image", b""))
        record.save(update_fields=["data"])
        reference = f"declaration:{record.pk}"
        if data["pep"] != "no" or data["ties"] in ("yes", "unsure"):
            flag(request.user.pk, Alert.Rule.PEP, reference)
        if not code:
            flag(request.user.pk, Alert.Rule.COUNTRY, reference)
        for signal in policy_flags(code, data["birth"], today, CountryRule.objects.filter(code=code).first()):
            flag(request.user.pk, signal, reference)
    return redirect("simulator:kyc")
