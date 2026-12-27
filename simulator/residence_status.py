"""A review decision is immutable. Validity and the current attempt are dated."""
from datetime import timedelta

from django.db.models import Case, CharField, Exists, F, OuterRef, Q, Value, When
from django.utils import timezone

from .models import KYCProfile, ResidenceProof

RENEW_DAYS = 15
LABELS = {
    "pending": "En revisión", "current": "Vigentes", "soon": "Vencen en 15 días o menos",
    "expired": "Vencidos", "changed": "País distinto", "rejected": "Rechazados",
    "identity": "Identidad sin aprobar", "legacy": "Contrastar país en detalle",
    "history": "Históricos",
}


def annotate_status(qs):
    """No document access in lists. A rejected/pending renewal does not replace an approval."""
    today = timezone.localdate()
    newer = ResidenceProof.objects.filter(profile_id=OuterRef("profile_id"), pk__gt=OuterRef("pk"))
    approved = ResidenceProof.State.APPROVED
    return qs.annotate(
        latest_attempt=~Exists(newer),
        validity_code=Case(
            When(Exists(newer.filter(state=approved)), then=Value("history")),
            When(~Q(state=approved) & Exists(newer), then=Value("history")),
            When(~Q(profile__status=KYCProfile.STATUS_APPROVED), then=Value("identity")),
            When(state="rejected", then=Value("rejected")),
            When(valid_until__lt=today, then=Value("expired")),
            When(followup__isnull=True, then=Value("legacy")),
            When(~Q(followup__country=F("profile__country")) | Q(profile__country=""),
                 then=Value("changed")),
            When(state="pending", then=Value("pending")),
            When(valid_until__lte=today + timedelta(days=RENEW_DAYS), then=Value("soon")),
            default=Value("current"), output_field=CharField(),
        ),
    )
