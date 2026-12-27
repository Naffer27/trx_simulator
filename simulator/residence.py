"""Optional residence review after identity approval. Independent of trading permissions."""
import io
import json
import stat
from pathlib import Path
from datetime import timedelta

from cryptography.fernet import Fernet, InvalidToken
from django import forms
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from PIL import Image, ImageOps

from .models import KYCProfile, ResidenceProof, ResidenceFollowUp
from .residence_status import RENEW_DAYS

KEY_FILE = Path("/etc/money-kyc/residence.key")
DAYS = 90
LIMIT = 5 * 1024 * 1024
REASONS = {
    "unclear": "El comprobante no se lee bien.",
    "mismatch": "Los datos no coinciden con el comprobante.",
    "date": "No se pudo confirmar la fecha de emisión.",
}


@sensitive_variables()
def _cipher():
    # No fallback to the session key or to the authenticator secret.
    try:
        if settings.APP_ENV == "development":
            key = getattr(settings, "RESIDENCE_TEST_KEY", None)
            return Fernet(key) if key else None
        if settings.APP_ENV not in ("production", "staging"):
            return None
        meta = KEY_FILE.lstat()
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0 or meta.st_nlink != 1
                or stat.S_IMODE(meta.st_mode) not in (0o600, 0o640)):
            return None
        return Fernet(KEY_FILE.read_bytes().strip())
    except (OSError, TypeError, ValueError):
        return None


def enabled():
    return _cipher() is not None


def validity(issued):
    # The date on the document is day one.
    return issued + timedelta(days=DAYS - 1)


def expired(proof):
    return proof.valid_until < timezone.localdate()


def country_matches(proof, profile):
    if not profile.country.strip():
        return False
    followup = getattr(proof, "followup", None)
    if followup:
        return followup.country == profile.country
    # Old proofs have no index. Only open one owner's evidence in their own KYC view.
    try:
        return read_proof(proof)[0] == profile.country
    except Http404:
        return False


def can_submit(last, changed=False):
    return (not last or changed or last.state == ResidenceProof.State.REJECTED or expired(last)
            or (last.state == ResidenceProof.State.APPROVED
                and last.valid_until <= timezone.localdate() + timedelta(days=RENEW_DAYS)))


class ProofForm(forms.Form):
    previous = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    address = forms.CharField(min_length=5, max_length=240)
    issued = forms.DateField(input_formats=["%Y-%m-%d"], widget=forms.DateInput(
        format="%Y-%m-%d", attrs={"type": "date"}))
    image = forms.FileField(widget=forms.FileInput(attrs={"accept": "image/png,image/jpeg"}))

    def clean_issued(self):
        issued = self.cleaned_data["issued"]
        today = timezone.localdate()
        if issued > today or validity(issued) < today:
            raise forms.ValidationError("Comprueba la fecha de emisión y la vigencia del documento.")
        return issued

    @sensitive_variables()
    def clean_image(self):
        uploaded = self.cleaned_data["image"]
        if uploaded.size > LIMIT:
            raise forms.ValidationError("El archivo supera los 5 MB.")
        try:
            with Image.open(uploaded, formats=("PNG", "JPEG")) as image:
                if image.width * image.height > 16_000_000 or getattr(image, "is_animated", False):
                    raise ValueError
                # Decode and persist only pixels. Discard names, metadata and trailing content.
                pixels = ImageOps.exif_transpose(image).convert("RGB")
                pixels.info.clear()
                out = io.BytesIO()
                pixels.save(out, format="JPEG", quality=90)
                if out.tell() > LIMIT:
                    raise ValueError
                return out.getvalue()
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise forms.ValidationError("Usa una imagen JPG o PNG válida de hasta 5 MB.") from None


@sensitive_variables()
def seal(profile, issued, address, image):
    cipher = _cipher()
    if cipher is None:
        raise Http404
    metadata = json.dumps([profile.pk, profile.country, issued.isoformat(), address]).encode()
    return cipher.encrypt(metadata + b"\n" + image)


@sensitive_variables()
def read_proof(proof):
    cipher = _cipher()
    if cipher is None:
        raise Http404
    try:
        payload = cipher.decrypt(bytes(proof.evidence))
        header, image = payload.split(b"\n", 1)
        owner, country, issued, address = json.loads(header)
    except (InvalidToken, ValueError, TypeError):
        raise Http404 from None
    if (owner, issued) != (proof.profile_id, proof.issued.isoformat()):
        raise Http404
    return country, address, image


def residence_context(profile):
    if not enabled() or not profile.is_approved:
        return {}
    proofs = profile.residence_proofs.select_related("followup").defer("evidence")
    last = proofs.first()
    changed = bool(last and not expired(last) and not country_matches(last, profile))
    active = last if last and last.state == ResidenceProof.State.APPROVED else (
        proofs.filter(state=ResidenceProof.State.APPROVED).first() if last else None)
    if active and (expired(active) or (changed if active == last else not country_matches(active, profile))):
        active = None
    return {"residence": True, "latest": last, "expired": last and expired(last),
            "residence_days": DAYS, "residence_active": active, "residence_changed": changed,
            "residence_renew": bool(active and can_submit(active)),
            "residence_reason": REASONS.get(last.reason) if last else None,
            "residence_form": ProofForm(initial={"previous": last.pk if last else 0})
                              if can_submit(last, changed) else None}


@sensitive_variables()
@sensitive_post_parameters()
@login_required
@require_POST
@never_cache
def submit_proof(request):
    if not enabled():
        raise Http404
    if not KYCProfile.objects.filter(user=request.user, status=KYCProfile.STATUS_APPROVED).exists():
        raise Http404
    form = ProofForm(request.POST, request.FILES)
    valid = form.is_valid()
    with transaction.atomic():
        profile = get_object_or_404(KYCProfile.objects.select_for_update(),
                                    user=request.user, status=KYCProfile.STATUS_APPROVED)
        context = residence_context(profile)
        if not context:
            raise Http404
        if not context["residence_form"]:
            return redirect("simulator:kyc")
        if valid:
            data = form.cleaned_data
            if data["previous"] != context["residence_form"].initial["previous"]:
                return redirect("simulator:kyc")
            active = context["residence_active"]
            if active and data["issued"] <= active.issued:
                form.add_error("issued", "Usa un comprobante más reciente.")
        if valid and not form.errors:
            saved = profile.residence_proofs.create(
                issued=data["issued"], valid_until=validity(data["issued"]),
                evidence=seal(profile, data["issued"], data["address"], data["image"]))
            ResidenceFollowUp.objects.create(proof=saved, country=profile.country)
            return redirect("simulator:kyc")
    from .aml import customer_context
    context.update(customer_context(request, profile))
    context.update(kyc=profile, active_section="kyc", residence_form=form)
    return render(request, "simulator/kyc.html", context, status=400)
