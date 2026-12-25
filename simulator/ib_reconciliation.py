"""IB settlement. Only Treasury may create movements. Never retry a payment here."""
import logging
from django.contrib import messages
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone

from .models import (
    IBCommissionAdjustment as Adjustment, IBCommissionObligation as Obligation,
    TreasuryOperationRequest as Treasury, WalletTransaction as Movement, Wallet,
)
from .treasury_requests import TREASURY_REVIEW_PERMISSION

log = logging.getLogger(__name__)
TERMINAL = (Treasury.ST_REJECTED, Treasury.ST_CANCELLED, Treasury.ST_FAILED)


def remember_position(key, pk):
    try:
        cache.set("ib:reconcile:v2:" + key, pk, timeout=None)
    except Exception:
        log.warning("IB cursor not saved: %s", key)


def rotating_batch(qs, size, key, *, advance=True):
    """The cursor is a hint only. Never discard a row after a failed attempt."""
    if size <= 0:
        return []
    qs = qs.order_by("pk")
    try:
        last = int(cache.get("ib:reconcile:v2:" + key, 0) or 0)
    except Exception:
        log.warning("IB cursor unavailable: %s", key)
        last = 0
    rows = list(qs.filter(pk__gt=last)[:size])
    if last and len(rows) < size:
        rows.extend(qs.filter(pk__lte=last)[:size-len(rows)])
    if rows and advance:
        remember_position(key, rows[-1].pk)
    return rows


def reconciliation_batch(model, size):
    linked = model.objects.filter(status=model.ST_APPROVED, treasury_operation__isnull=False)
    done = linked.filter(treasury_operation__status=Treasury.ST_EXECUTED)
    key = model._meta.model_name
    rows = rotating_batch(done, size, key + ":executed")
    if len(rows) < size:
        other = linked.exclude(treasury_operation__status=Treasury.ST_EXECUTED).exclude(
            pk__in=[row.pk for row in rows])
        rows.extend(rotating_batch(other, size-len(rows), key + ":other"))
    return rows


def matches_request(item, op):
    debit = isinstance(item, Adjustment)
    source = item.obligation if debit else item
    return (
        item.treasury_operation_id == op.pk
        and op.operation_type == (Treasury.OP_MANUAL_DEBIT if debit else Treasury.OP_IB_COMMISSION)
        and op.reference == f"{item.__class__.__name__} #{item.pk}"
        and item.referral_id == source.referral_id
        and (not debit or source.status == Obligation.ST_CREDITED)
        and op.currency == source.currency == "USD"
        and Wallet.objects.filter(pk=op.wallet_id, currency=op.currency,
                                  user_id=source.referral.user_id).exists()
        and op.amount == (item.amount if debit else item.calculated_amount)
        and op.amount > 0
    )


def verified(item, op):
    if (op.status != Treasury.ST_EXECUTED or not op.executed_at
            or not op.wallet_transaction_id or not matches_request(item, op)):
        return False
    tx = op.wallet_transaction
    debit = isinstance(item, Adjustment)
    return (
        tx.wallet_id == op.wallet_id
        and tx.amount == (-op.amount if debit else op.amount)
        and tx.tx_type == (Movement.TX_CORRECTION if debit else Movement.TX_REBATE)
        and not tx.deposit_id and not tx.internal_transfer_id
        and (tx.note or "").startswith(f"Treasury Request #{op.pk} — ")
        and (tx.note or "").endswith(" — " + op.reference)
    )


def lock_pair(model, pk):
    # Same order as Treasury execution. A concurrent relink must start a new check.
    op_id = model.objects.values_list("treasury_operation_id", flat=True).get(pk=pk)
    op = None
    if op_id:
        op = Treasury.objects.select_for_update().get(pk=op_id)
    item = model.objects.select_for_update().get(pk=pk)
    if item.treasury_operation_id != op_id:
        raise ValidationError("Cambió la solicitud de Tesorería. Vuelve a revisar el registro.")
    return item, op


def needs_review(item):
    if item.status != item.ST_APPROVED or not item.treasury_operation_id:
        return False
    op = item.treasury_operation
    return op.status in TERMINAL or (op.status == Treasury.ST_EXECUTED and not verified(item, op))


@transaction.atomic
def resolve_failure(model, pk, op_id, reason, *, request):
    """Reset a failed credit to manual review, or release an unsuccessful debit.
    Never create, execute, approve or modify a Treasury request.
    """
    user = request.user
    if not (user.is_authenticated and user.is_active and user.is_staff
            and user.has_perm(TREASURY_REVIEW_PERMISSION)):
        raise PermissionDenied
    reason = (reason or "").strip()
    if not 6 <= len(reason) <= 300:
        raise ValidationError("Indica el motivo de la revisión en 6 a 300 caracteres.")
    item, op = lock_pair(model, pk)
    debit = model == Adjustment
    if (not op or str(op.pk) != str(op_id) or item.status != model.ST_APPROVED
            or op.status not in TERMINAL or not matches_request(item, op)):
        raise ValidationError("El caso ha cambiado o requiere conciliación manual.")
    if user.pk in (op.requested_by_id, op.executed_by_id, item.referral.user_id):
        raise PermissionDenied
    if (op.wallet_transaction_id or op.executed_at or Movement.objects.filter(
            note__startswith=f"Treasury Request #{op.pk} — ").exists()):
        raise ValidationError("Hay un movimiento asociado. Revisa Tesorería sin repetir el pago.")
    now = timezone.now()
    history = dict(item.metadata or {})
    entry = dict(request_id=op.pk, outcome=op.status, actor=user.pk,
                 reason=reason, at=now.isoformat(), previous_approver=item.approved_by_id,
                 previous_approval=item.approved_at.isoformat() if item.approved_at else None)
    history.setdefault("ib_resolutions", []).append(entry)
    item.metadata = history
    if debit:
        item.status = Adjustment.ST_REJECTED
        item.rejected_by, item.rejected_at, item.rejection_reason = user, now, reason
        fields = ["rejected_by", "rejected_at", "rejection_reason"]
    else:
        item.status = Obligation.ST_PENDING
        item.approved_by = item.approved_at = item.treasury_operation = None
        fields = ["approved_by", "approved_at", "treasury_operation"]
    item.save(update_fields=["status", "metadata", *fields])
    from django.contrib.admin.models import LogEntry, CHANGE
    LogEntry.objects.log_actions(
        user_id=user.pk, queryset=[item], action_flag=CHANGE,
        change_message=f"Resolución IB. Tesorería #{op.pk} ({op.status}). {reason}",
    )
    return item


def detail_context(request, item):
    debit = isinstance(item, Adjustment)
    if not needs_review(item):
        return {}
    op = item.treasury_operation
    allowed = (op.status in TERMINAL and not op.wallet_transaction_id and not op.executed_at
               and matches_request(item, op)
               and request.user.has_perm(TREASURY_REVIEW_PERMISSION)
               and request.user.pk not in (op.requested_by_id, op.executed_by_id, item.referral.user_id))
    return dict(ib_exception=True, ib_debit=debit, ib_case=op,
                ib_resolution_url=reverse("admin:ib_resolve_" + item._meta.model_name,
                                          args=[item.pk]) if allowed else None)


class ResolutionAdmin:
    def resolve_ib_view(self, request, pk):
        if request.method != "POST":
            raise Http404
        if not self.has_view_permission(request) or not request.user.has_perm(TREASURY_REVIEW_PERMISSION):
            raise PermissionDenied
        if request.POST.get("reviewed") != "yes":
            raise PermissionDenied
        try:
            resolve_failure(self.model, pk, request.POST.get("operation"),
                            request.POST.get("reason"), request=request)
        except self.model.DoesNotExist as exc:
            raise Http404 from exc
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, "Caso resuelto sin mover fondos. Consulta el historial de revisión.")
        return redirect("admin:simulator_" + self.model._meta.model_name + "_change", pk)
