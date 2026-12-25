"""Eligibility and settlement checks shared by the IB network and Treasury."""
from fractions import Fraction

from django.core.exceptions import ValidationError

from .models import (
    IBCommissionObligation as Obligation, IBCommissionRule as Rule,
    IBNetworkAccrual, Referral, ReferralAttribution, TreasuryOperationRequest, Wallet,
)


class IBPaymentBlocked(ValidationError):
    """A linked IB payment requires review before it can proceed."""


def client_attribution(user_id, at_time):
    """Check current customer role in the database and the original event cutoff."""
    if not user_id or not at_time:
        return None
    return ReferralAttribution.objects.select_related('referral').filter(
        referred_user_id=user_id, attributed_at__lte=at_time,
        referred_user__is_staff=False, referred_user__is_superuser=False,
    ).first()


def require_direct(direct):
    if direct.is_held or direct.status not in (
        Obligation.ST_PENDING, Obligation.ST_APPROVED, Obligation.ST_CREDITED,
    ):
        raise IBPaymentBlocked('La comisión directa requiere revisión antes de pagar a la red.')


def _sources(obligation):
    """Track the original lot events, including FIFO sub-cent contributions.

    Each beneficiary has a serialized carry. Only the most recent increments
    accounting for carry_before can still contribute to the current cent.
    Never infer a parent from today's network or from a display label.
    """
    rows = IBNetworkAccrual.objects.filter(referral_id=obligation.referral_id)
    row = rows.select_related('execution').filter(obligation_id=obligation.pk).first()
    if (not row or row.execution_id != obligation.source_event_id or
            obligation.source_event_type != 'sub_ib_accrual'):
        raise IBPaymentBlocked('Revisar el vínculo de la comisión con su reparto.')
    if Fraction(row.carry_before) + Fraction(row.exact_amount) != (
            Fraction(obligation.calculated_amount) + Fraction(row.carry_after)):
        raise IBPaymentBlocked('El importe no coincide con el reparto y sus fracciones.')
    sources = {row.execution.event_id}
    remaining = Fraction(row.carry_before)
    if remaining:
        previous = rows.filter(pk__lt=row.pk).order_by('-pk').values_list(
            'execution__event_id', 'exact_amount', 'carry_after', 'carry_before',
        )
        expected = remaining
        for event_id, exact, after, before in previous.iterator(chunk_size=32):
            if Fraction(after) != expected:
                raise IBPaymentBlocked('Revisar las fracciones acumuladas del reparto.')
            sources.add(event_id)
            remaining -= Fraction(exact)
            if remaining <= 0:
                break
            expected = Fraction(before)
        if remaining > 0:
            raise IBPaymentBlocked('Faltan orígenes de la fracción acumulada.')
    return sources


def require_network_sources(obligation):
    """Called in the same transaction as approval, linking or wallet credit."""
    if obligation.rule_type != Rule.RULE_SUB_IB_PER_LOT:
        return
    sources = _sources(obligation)
    direct = Obligation.objects.select_for_update().filter(
        rule_type=Rule.RULE_PER_LOT, source_event_type='per_lot_execution',
        source_event_id__in=sources,
    ).order_by('pk')
    current_id = (obligation.metadata or {}).get('direct_obligation_id')
    matched = False
    for source in direct:
        if source.attribution_id == obligation.attribution_id and (
                current_id is None or source.pk == current_id):
            matched = True
        if source.source_event_id not in sources:
            raise IBPaymentBlocked('Revisar el origen duplicado de la comisión.')
        require_direct(source)
        sources.remove(source.source_event_id)
    if sources or not matched:
        raise IBPaymentBlocked('Falta la comisión directa de un reparto.')


def require_treasury_eligibility(operation):
    """Recheck linked IB obligations under lock, also after Treasury approval."""
    if operation.operation_type != TreasuryOperationRequest.OP_IB_COMMISSION:
        return
    linked = Obligation.objects.filter(treasury_operation_id=operation.pk)
    referral_id = linked.values_list('referral_id', flat=True).first()
    if referral_id is None:
        # Independent manual requests have no commission settlement.
        if (operation.reference or '').startswith('IBCommissionObligation #'):
            raise IBPaymentBlocked('Falta el vínculo con la comisión IB.')
        return
    referral = Referral.objects.select_for_update().get(pk=referral_id)
    obligation = linked.select_for_update().get()
    if (referral.risk_status != Referral.RISK_ACTIVE or obligation.is_held or
            obligation.status != Obligation.ST_APPROVED or
            obligation.referral_id != referral.pk or
            not Wallet.objects.filter(pk=operation.wallet_id, user_id=referral.user_id).exists() or
            operation.amount != obligation.calculated_amount):
        raise IBPaymentBlocked('La comisión IB está retenida o requiere revisión de Tesorería.')
    require_network_sources(obligation)
