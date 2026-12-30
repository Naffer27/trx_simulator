"""Governance only. No deletion, mutation of evidence or effect on trading."""
import hashlib
import re
from datetime import timedelta
from django.contrib.sessions.models import Session
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import staff_access
from .identity import verified
from .models import (DueDiligence, KYCProfile, LoginPasskeyChallenge, LoginSessionLease,
                     ResidenceProof, SupportAttachment, TreasuryOperationRequest)
from .privacy_models import KINDS, PrivacyAccess, PrivacyCase, PrivacyRule, PrivacyVersion

PURPOSE = {
    "identity": ("Validar identidad", "Cumplimiento"),
    "residence": ("Acreditar domicilio", "Cumplimiento"),
    "aml": ("Revisar declaraciones", "Cumplimiento"),
    "support": ("Resolver incidencias", "Soporte"),
    "treasury": ("Justificar pagos", "Tesorería"),
    "session": ("Proteger el acceso", "Tecnología"),
    "backup": ("Recuperar información", "Tecnología"),
}


def trace(user, action, kind, subject=0, outcome="ok"):
    PrivacyAccess.objects.create(actor=user.pk, action=action, kind=kind,
                                 subject=subject, outcome=outcome)


def staff(request):
    return (request.user.is_authenticated and verified(request)
            and (not staff_access.enforced() or staff_access.fresh_session(request.user, request.session)))


def allowed(request, permission="view_privacy_center"):
    return (request.user.has_perm("simulator.view_privacy_center")
            and request.user.has_perm("simulator." + permission) and staff(request))


def can_read(request, profile, reveal=False):
    u = request.user
    if profile.user_id == u.pk:
        return u.is_active and not reveal
    if not staff(request):
        return False
    reviewer = u.has_perm("simulator.change_kycprofile")
    reader = u.has_perm("simulator.view_kycprofile")
    if reveal:
        return (reader or reviewer) and u.has_perm("simulator.reveal_kyc_number")
    return reviewer or (reader and u.has_perm("simulator.view_kyc_original"))


def technical():
    now = timezone.now()
    leases = LoginSessionLease.objects.filter(Q(expires_at__lte=now) | Q(absolute_expires_at__lte=now))
    challenges = LoginPasskeyChallenge.objects.filter(expires_at__lte=now)
    return {"leases": leases.count(), "challenges": challenges.count(),
            "sessions": Session.objects.filter(expire_date__lte=now).count()}


def summary():
    return dict(pending=PrivacyCase.objects.filter(state="pending").count(),
                holds=PrivacyCase.objects.filter(state="held").count(),
                rules=PrivacyRule.objects.filter(days__isnull=False).count(),
                failures=PrivacyAccess.objects.filter(at__gte=timezone.now()-timedelta(days=1),
                                                       outcome="error").count())


def inventory():
    from .backup_monitoring import inspect_backup_staleness
    from .media_monitoring import inspect_media_backup_staleness
    from .offsite_monitoring import inspect_offsite_backup_staleness
    backups = []
    for title, inspect in [("Base", inspect_backup_staleness), ("Archivos", inspect_media_backup_staleness),
                           ("Externa", inspect_offsite_backup_staleness)]:
        try:
            status = inspect().status
        except OSError:
            status = "error"
        backups.append((title, {"ok":"Al día","fresh":"Al día","stale":"Atrasado","missing":"Sin marca",
                               "failed":"Falló","empty":"Sin archivos","depleted":"Revisar cantidad",
                               "pending":"En espera","unlinked":"Origen sin verificar"}.get(status,"Sin confirmar")))
    counts = {"identity": KYCProfile.objects.exclude(document_front="").filter(document_front__isnull=False).count(),
              "residence": ResidenceProof.objects.count(), "aml": DueDiligence.objects.count(),
              "support": SupportAttachment.objects.count(),
              "treasury": TreasuryOperationRequest.objects.exclude(evidence="").filter(evidence__isnull=False).count(),
              "session": LoginSessionLease.objects.count()+LoginPasskeyChallenge.objects.count()+Session.objects.count(),
              "backup": len(backups)}
    rules = {r.kind:r for r in PrivacyRule.objects.all()}
    rows = [(k, title, *PURPOSE[k], counts[k], rules.get(k)) for k,title in KINDS]
    return dict(rows=rows, backups=backups, expired=technical(), versions=PrivacyVersion.objects.count(),
                encrypted=PrivacyVersion.objects.filter(encrypted_files=True).count(), stats=summary())


def natural(value, limit=10**18-1):
    if not re.fullmatch(r"[1-9][0-9]{0,17}", str(value)) or int(value)>limit:
        raise ValidationError("Revisa el identificador o el plazo.")
    return int(value)


def ticket(value):
    if not re.fullmatch(r"[A-Z]{2,8}-[0-9]{1,16}", value):
        raise ValidationError("Usa una referencia interna como PD-123, sin datos personales.")
    return value


def lock_rule(kind):
    if kind not in dict(KINDS):
        raise ValidationError("Categoría incorrecta.")
    # Serializes new holds and simulated dispositions even when no policy exists.
    return PrivacyRule.objects.select_for_update().get_or_create(kind=kind)[0]


def assess(case, rule):
    if not rule.days or rule.proposal or rule.version != case.rule_version:
        raise ValidationError("Se necesita un plazo vigente, aprobado y sin cambios.")
    cases = PrivacyCase.objects.filter(kind=case.kind, subject=case.subject).exclude(pk=case.pk)
    if cases.filter(state__in=["held","pending"]).exists():
        raise ValidationError("Hay una reserva o solicitud pendiente.")
    # No inferred start of retention for an active client or a financial record.
    if case.kind == "identity":
        row = KYCProfile.objects.filter(pk=case.subject, status="rejected").values_list(
            "reviewed_at","updated_at","submitted_at").first()
    elif case.kind == "residence":
        row = ResidenceProof.objects.filter(pk=case.subject, state="rejected").values_list(
            "reviewed_at","submitted_at").first()
    else:
        row = None
    if not row or not all(row) or max(row) + timedelta(days=rule.days) > timezone.now():
        raise ValidationError("Sin fecha final válida, pendiente, en conservación o fuera del ensayo.")
    return hashlib.sha256(repr((case.kind, case.subject, row, rule.version)).encode()).hexdigest()


@transaction.atomic
def apply(request):
    data = request.POST
    op = data.get("op")
    signing = op in ("accept", "decline", "sign", "reject")
    if not allowed(request, "approve_privacy" if signing else "manage_privacy"):
        raise PermissionDenied
    actor = request.user
    rule = lock_rule(data.get("kind"))
    kind = rule.kind
    if op == "propose":
        if rule.proposal:
            raise ValidationError("Hay un plazo pendiente.")
        rule.proposal = natural(data.get("days"),36500)
        rule.proposal_ref = ticket(data.get("reference",""))
        rule.proposed_by = actor.pk
        rule.version += 1
        rule.save()
    elif op in ("accept", "decline"):
        if not rule.proposal or natural(data.get("version")) != rule.version:
            raise ValidationError("La propuesta cambió.")
        if actor.pk == rule.proposed_by:
            raise PermissionDenied
        if op == "accept":
            rule.days, rule.approved_by, rule.reference = rule.proposal, actor.pk, rule.proposal_ref
        rule.proposal, rule.proposal_ref = None, ""
        rule.save()
    elif op == "open":
        action = data.get("action")
        if action not in dict(PrivacyCase.ACTIONS):
            raise ValidationError("Solicitud inválida.")
        case = PrivacyCase(kind=kind, subject=natural(data.get("subject")), action=action,
                           reference=ticket(data.get("reference","")), rule_version=rule.version, proposer=actor.pk)
        held = PrivacyCase.objects.filter(kind=kind, subject=case.subject, state="held")
        if action == "hold":
            if held.exists():
                raise ValidationError("Ya hay una reserva activa.")
            case.state = "held"
        elif action == "release":
            case.hold_id = held.values_list("pk",flat=True).first()
            if not case.hold_id:
                raise ValidationError("No hay reserva.")
        elif action in ("erase","mask"):
            case.binding = assess(case, rule)
        case.save()
        trace(actor, action, kind, case.pk)
        return
    elif op in ("sign", "reject"):
        case = PrivacyCase.objects.select_for_update().filter(
            pk=natural(data.get("case")), kind=kind, state="pending").first()
        if not case:
            raise ValidationError("Ya no está pendiente.")
        if case.proposer == actor.pk:
            raise PermissionDenied
        case.signer, case.decided = actor.pk, timezone.now()
        case.state = "rejected" if op == "reject" else "reviewed"
        if op == "sign":
            if case.action == "release":
                changed = PrivacyCase.objects.filter(pk=case.hold_id, state="held", kind=kind,
                                                     subject=case.subject).update(state="released")
                if not changed:
                    raise ValidationError("La reserva cambió.")
            elif case.action in ("erase","mask"):
                if assess(case, rule) != case.binding:
                    raise ValidationError("El expediente cambió.")
                case.state = "simulated"
        case.save()
        trace(actor, op, kind, case.pk, case.state)
        return
    else:
        raise ValidationError("Acción desconocida.")
    trace(actor, op, kind, rule.version)
