"""One pending handoff per reviewed proof. No scanning or mailing historical clients."""
import logging
from datetime import datetime, time, timedelta
from functools import partial

from django.db import transaction
from django.utils import timezone

from .models import EmailVerification, ResidenceFollowUp
from .onboarding import _audience
from .residence_status import RENEW_DAYS


def schedule_decision(proof, decision, profile, country):
    ResidenceFollowUp.objects.update_or_create(
        proof=proof, defaults={"audience": _audience(profile.user), "country": country,
                               "event": decision, "due_at": timezone.now(), "attempts": 0})
    transaction.on_commit(partial(handoff, proof.pk), robust=True)


def _message(row):
    proof = row.proof
    profile = proof.profile
    user = profile.user
    today = timezone.localdate()
    if (not user.is_active or not user.email or row.audience != _audience(user)
            or not EmailVerification.objects.filter(user_id=user.pk, verified=True).exists()
            or not profile.is_approved or proof.valid_until < today
            or profile.residence_proofs.filter(pk__gt=proof.pk).exclude(state="rejected").exists()):
        return None
    if row.event == "rejected" and proof.state == "rejected":
        if profile.residence_proofs.filter(pk__gt=proof.pk).exists():
            return None
        return "No pudimos aprobar tu comprobante. Consulta el motivo en tu perfil."
    if (proof.state != "approved" or not row.country or row.country != profile.country
            or row.event not in ("approved", "reminder")):
        return None
    near = proof.valid_until <= today + timedelta(days=RENEW_DAYS)
    text = "Aprobamos tu comprobante de domicilio. " if row.event == "approved" else ""
    text += f"Tu comprobante vence el {proof.valid_until:%d/%m/%Y}."
    if near:
        text += " Ya puedes renovarlo en tu perfil."
    return text


@transaction.atomic
def handoff(pk):
    from .tasks import send_email_async
    now = timezone.now()
    row = (ResidenceFollowUp.objects.select_related("proof__profile__user")
           .defer("proof__evidence").select_for_update(of=("self",), skip_locked=True)
           .filter(pk=pk, due_at__lte=now).first())
    if not row:
        return
    failed = False
    message = _message(row)
    event = row.event
    row.due_at = None
    row.event = ""
    if message:
        try:
            send_email_async.delay(subject="Verificación de domicilio · Money Broker",
                                   message=message + " La verificación de domicilio es opcional.",
                                   recipient_list=[row.proof.profile.user.email])
        except Exception:
            failed = True
            row.attempts += 1
            row.event = event
            if row.attempts < 6:
                row.due_at = now + timedelta(minutes=15 * 2 ** (row.attempts - 1))
            logging.getLogger(__name__).warning("Aviso de domicilio pendiente de entrega a la cola.")
        else:
            row.attempts = 0
            remind = row.proof.valid_until - timedelta(days=RENEW_DAYS)
            if event == "approved" and remind > timezone.localdate():
                row.event = "reminder"
                row.due_at = timezone.make_aware(datetime.combine(remind, time(9)))
    row.save(update_fields=["event", "attempts", "due_at"])
    return failed


def dispatch_due(limit=100):
    ids = (ResidenceFollowUp.objects.filter(due_at__lte=timezone.now())
           .order_by("due_at", "pk").values_list("pk", flat=True)[:limit])
    return sum(handoff(pk) is True for pk in list(ids))
