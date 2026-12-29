"""Server-side rules and manual decisions for identity submissions."""
import logging
from functools import partial
from pathlib import Path
from io import BytesIO

from PIL import Image
from django import forms
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from . import broker_audit as audit
from .models import KYCProfile, KYCReview, KYCRequirement, TOTPDevice
from .two_factor import totp_session_verified

log = logging.getLogger(__name__)
EXTRA = {"document_number": "number", "document_back": "back", "selfie": "selfie"}
CHECKS = {
    "identity": "El nombre, el tipo y los datos coinciden con el documento.",
    "visual": "Revisé la integridad, la legibilidad y los signos visibles de alteración.",
    "validity": "Verifiqué la vigencia del documento o que no tiene vencimiento.",
}
PHOTO = "Contrasté la selfie con la fotografía del documento."
SALT = "simulator.identity.submission.v1"


def requirements():
    return {r.document_type: [key for key, attr in EXTRA.items() if getattr(r, attr)]
            for r in KYCRequirement.objects.all()}


def validate_upload(upload, selfie=False):
    """Format and size checks. Authenticity always requires a reviewer."""
    if not upload or upload.size > 5 * 1024 * 1024:
        raise ValidationError("Adjunta un archivo de hasta 5 MB.")
    ext = Path(upload.name).suffix.lower()
    try:
        upload.seek(0)
        data = upload.read(5 * 1024 * 1024 + 1)
        if not data or len(data) > 5 * 1024 * 1024:
            raise ValueError
        if ext == ".pdf" and not selfie:
            if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
                raise ValueError
        else:
            fmt = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG"}.get(ext)
            with Image.open(BytesIO(data), formats=("JPEG", "PNG")) as photo:
                if (not fmt or photo.format != fmt or photo.width * photo.height > 25000000
                        or getattr(photo, "n_frames", 1) != 1):
                    raise ValueError
                photo.verify()
            with Image.open(BytesIO(data), formats=("JPEG", "PNG")) as photo:
                photo.load()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, EOFError) as exc:
        raise ValidationError("Usa una imagen JPG o PNG válida." if selfie else
                              "Usa una imagen JPG, PNG o un PDF válido.") from exc
    finally:
        upload.seek(0)


def snapshot(profile, required):
    from .privacy_vault import submitted
    submitted(profile)
    KYCReview.objects.create(profile_id=profile.pk, submitted_at=profile.submitted_at,
                             document_type=profile.document_type, required=required)


def verified(request):
    user = request.user
    return (user.is_active and user.is_staff and totp_session_verified(request)
            and TOTPDevice.objects.filter(user=user, confirmed=True).exists())


def revision(profile, reviewer):
    return [profile.pk, reviewer.pk, profile.submitted_at.isoformat() if profile.submitted_at else "",
            profile.updated_at.isoformat(), profile.status]


class Decision(forms.Form):
    ticket = forms.CharField(widget=forms.HiddenInput)
    outcome = forms.ChoiceField(label="Decisión", choices=(
        ("", "Selecciona una decisión"), ("approved", "Aprobar"), ("rejected", "Rechazar")))
    reason = forms.CharField(label="Motivo para el cliente", required=False, max_length=500,
                             widget=forms.Textarea(attrs={"rows": 2, "maxlength": 500}))

    def __init__(self, profile, reviewer, data=None, preset=None):
        super().__init__(data, prefix=str(profile.pk))
        self.profile = profile
        self.reviewer = reviewer
        self.initial["ticket"] = signing.dumps(revision(profile, reviewer), salt=SALT)
        self.initial["outcome"] = preset
        self.checks = dict(CHECKS)
        if profile.selfie:
            self.checks["photo"] = PHOTO
        for key, label in self.checks.items():
            self.fields[key] = forms.BooleanField(label=label, required=False)

    def clean(self):
        data = super().clean()
        try:
            self.version = signing.loads(data.get("ticket", ""), salt=SALT, max_age=1800)
        except (signing.BadSignature, ValueError, TypeError):
            raise ValidationError("Vuelve a abrir la revisión. La confirmación no es válida o ha caducado.")
        if self.version != revision(self.profile, self.reviewer):
            raise ValidationError("El expediente cambió. Vuelve a revisarlo.")
        if data.get("outcome") == "approved":
            for key in self.checks:
                if not data.get(key):
                    self.add_error(key, "Comprueba este punto para aprobar.")
            if data.get("reason"):
                self.add_error("reason", "Escribe un motivo solo si rechazas.")
        elif data.get("outcome") == "rejected" and not data.get("reason"):
            self.add_error("reason", "Explica al cliente qué debe corregir.")
        return data


def notify(record_id, profile):
    from .kyc_emails import send_kyc_approved_email, send_kyc_rejected_email
    try:
        send = send_kyc_approved_email if profile.is_approved else send_kyc_rejected_email
        send(profile)
        state = "queued"
    except Exception:
        log.warning("No se pudo encolar el aviso de identidad, revisión %s", record_id)
        state = "failed"
    KYCReview.objects.filter(pk=record_id, notice="pending").update(notice=state)


@transaction.atomic
def decide(request, forms_by_id):
    """Sorted locks, immutable evidence, one decision and one post-commit notice per attempt."""
    actor = request.user
    if not verified(request) or not actor.has_perm("simulator.change_kycprofile"):
        raise PermissionDenied
    records = list(KYCProfile.objects.select_for_update().filter(pk__in=forms_by_id).order_by("pk"))
    if not records or len(records) != len(forms_by_id):
        raise ValidationError("La selección cambió. Recarga los expedientes.")
    for profile in records:
        form = forms_by_id[profile.pk]
        if profile.user_id == actor.pk:
            raise PermissionDenied
        if (not form.is_valid() or form.version != revision(profile, actor) or
                not profile.is_pending or not profile.submitted_at):
            raise ValidationError("El expediente cambió. Revisa la versión actual.")
        record, _ = KYCReview.objects.select_for_update().get_or_create(
            profile_id=profile.pk, submitted_at=profile.submitted_at,
            defaults={"document_type": profile.document_type})
        if record.decision or profile.document_type != record.document_type:
            raise ValidationError("El expediente ya se revisó o cambió.")
        data = form.cleaned_data
        approved = data["outcome"] == "approved"
        if approved:
            from .privacy_vault import number, VaultUnavailable
            try:
                if "document_number" in record.required and not number(profile).strip():
                    raise ValidationError("Falta el número de documento.")
            except VaultUnavailable:
                raise ValidationError("No se pudo validar el documento protegido.")
            required = ["legal_name", "country", "document_front", *record.required]
            if (profile.document_type not in dict(KYCProfile.DOCUMENT_TYPE_CHOICES)
                    or any(not str(getattr(profile, k) or "").strip() for k in required)):
                raise ValidationError("Falta documentación obligatoria. Solicita la corrección al cliente.")
        now = timezone.now()
        profile.status = record.decision = data["outcome"]
        profile.reviewed_by_id = record.reviewer_id = actor.pk
        profile.reviewed_at = record.decided_at = now
        profile.rejection_reason = record.reason = data["reason"]
        record.checks = [k for k in form.checks if data.get(k)] if approved else []
        record.notice = "pending"
        record.save()
        profile.save(update_fields=["status", "reviewed_by", "reviewed_at", "rejection_reason", "updated_at"])
        metadata = {"kyc_profile_id": profile.pk, "status_before": "pending", "status_after": profile.status}
        if not approved:
            metadata["rejection_reason"] = record.reason
        audit.record_compliance_event(
            event_type=audit.EV_KYC_APPROVED if approved else audit.EV_KYC_REJECTED,
            severity=audit.Severity.INFO if approved else audit.Severity.WARNING,
            actor_id=actor.pk, user=profile.user, source_module="simulator.admin",
            description=f"KYC profile #{profile.pk} {profile.status}", metadata=metadata)
        transaction.on_commit(partial(notify, record.pk, profile), robust=True)
    return len(records)
