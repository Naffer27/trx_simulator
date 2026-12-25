"""Multilevel commissions. Exact arithmetic, immutable links, existing Treasury settlement."""
from decimal import Decimal
from django.core.cache import cache
from fractions import Fraction
import logging
import time
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.db.models import Exists, OuterRef, Q
from .models import (Referral, ReferralAttribution, IBCommissionRule, IBCommissionObligation,
                     IBNetworkLink, IBNetworkExecution, IBNetworkCarry, IBNetworkAccrual,
                     LotExecutionEvent, TradingAccount, IBNetworkPercentagePlan)
from .ib_commission import get_or_create_per_lot, resolve_applicable_rule

from .ib_network_controls import IBPaymentBlocked, client_attribution, require_direct

logger = logging.getLogger(__name__)


def _lock_network():
    # One global lock serializes hierarchy changes and accruals, preventing cycles
    # and overlapping ancestor lock deadlocks. Never acquires a trading account lock.
    ct = ContentType.objects.get_for_model(IBNetworkLink)
    ContentType.objects.select_for_update().get(pk=ct.pk)


def ancestors(referral, at_time=None):
    seen = {referral.pk}
    links = IBNetworkLink.objects.select_related('parent')
    if at_time is not None:
        links = links.filter(created_at__lte=at_time)
    current = referral
    result = []
    while True:
        link = links.filter(child=current).first()
        if link is None:
            return result
        if link.parent_id in seen:
            raise ValidationError('La red contiene un ciclo; no se calcularán comisiones.')
        seen.add(link.parent_id)
        current = link.parent
        result.append(current)


def link_sub_ib(child, parent, *, actor=None, reason):
    if not reason.strip():
        raise ValidationError('Indica el motivo del vínculo.')
    with transaction.atomic():
        _lock_network()
        existing = IBNetworkLink.objects.filter(child=child).first()
        if existing:
            if existing.parent_id == parent.pk:
                return existing
            raise ValidationError('Este IB ya tiene un superior. El vínculo histórico no se reemplaza.')
        if child.pk == parent.pk or child.pk in {r.pk for r in ancestors(parent)}:
            raise ValidationError('No se permiten autorreferencias ni ciclos.')
        return IBNetworkLink.objects.create(child=child, parent=parent, created_by=actor, reason=reason)


def attach_from_attribution(referral):
    """When a referred customer becomes an IB, preserve their original introducer."""
    attribution = ReferralAttribution.objects.filter(referred_user_id=referral.user_id).first()
    if attribution:
        return link_sub_ib(referral, attribution.referral, reason='Registro mediante enlace de referido')


def _fraction(value):
    return Fraction(str(value))


def process_execution(event):
    return _process_execution(event)[0]


def _process_execution(event):
    """Return a receipt and the outcome of this attempt while holding the lock."""

    with transaction.atomic():
        inserted = False
        _lock_network()
        done = IBNetworkExecution.objects.filter(event=event).first()
        if done:
            return done, "duplicate", 0, False
        # Lock beneficiaries in ascending PK order, matching risk/settlement locks.
        attr = client_attribution(event.account.user_id, event.created_at)
        chain = ancestors(attr.referral, event.created_at) if attr else []
        beneficiaries = [attr.referral] + chain if attr else []
        refs = {r.pk: r for r in Referral.objects.select_for_update().filter(pk__in=[r.pk for r in beneficiaries]).order_by('pk')}
        done = IBNetworkExecution.objects.create(event=event)
        if event.account.account_type not in TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES or not attr:
            return done, "excluded", 0, inserted
        if refs[attr.referral_id].risk_status != Referral.RISK_ACTIVE:
            return done, "excluded", 0, inserted
        # Surface ambiguous rules as retryable rather than permanently skipping.
        resolve_applicable_rule(attr.referral, IBCommissionRule.RULE_PER_LOT, event.created_at)
        direct, inserted = get_or_create_per_lot(event)
        if not direct:
            return done, "excluded", 0, inserted
        from .ib_percentage import resolve_percentage_plan
        plan = resolve_percentage_plan(attr.referral, event.created_at)
        budget_rule = None
        if plan is None:
            budget_rule = resolve_applicable_rule(attr.referral, IBCommissionRule.RULE_SUB_IB_BUDGET, event.created_at)
            if not budget_rule or budget_rule.fixed_amount is None:
                return done, "excluded", 0, inserted
        direct = IBCommissionObligation.objects.select_for_update().get(pk=direct.pk)
        require_direct(direct)
        generated = 0
        accrued = 0
        if plan is not None:
            # Percentages use the direct obligation's frozen monetary amount,
            # including its original rounding and any earlier rate version.
            for level, ancestor in enumerate(chain[:5], start=1):
                if refs[ancestor.pk].risk_status != Referral.RISK_ACTIVE:
                    continue  # no compression or redistribution
                percentage = plan.percentages[level - 1]
                amount = _fraction(direct.calculated_amount) * _fraction(percentage) / 100
                if amount <= 0:
                    continue
                accrued += 1
                generated += _record_accrual(done, attr, ancestor, direct.rule, level, amount, event,
                    plan=plan, basis_amount=direct.calculated_amount,
                    applied_fixed_rate=direct.applied_fixed_rate,
                    applied_percentage_rate=percentage,
                    metadata={'calculation_method': 'direct_commission_percentage',
                              'percentage_plan_id': plan.pk,
                              'direct_obligation_id': direct.pk,
                              'direct_commission': str(direct.calculated_amount),
                              'percentage': str(percentage)})
        else:
            # Historical events and scopes without an activated percentage
            # program retain the exact legacy budget/divisor calculation.
            remaining = _fraction(budget_rule.fixed_amount) * _fraction(event.qty)
            for level, ancestor in enumerate(chain, start=1):
                if refs[ancestor.pk].risk_status != Referral.RISK_ACTIVE:
                    continue
                rule = resolve_applicable_rule(ancestor, IBCommissionRule.RULE_SUB_IB_PER_LOT, event.created_at)
                if not rule or rule.fixed_amount is None:
                    continue
                amount = min(remaining, _fraction(rule.fixed_amount) * _fraction(event.qty) / (2 ** (level - 1)))
                if amount <= 0:
                    continue
                remaining -= amount
                accrued += 1
                generated += _record_accrual(done, attr, ancestor, rule, level, amount, event,
                    metadata={'budget_rule_id': budget_rule.pk,
                              'base_rate': str(rule.fixed_amount),
                              'divisor': str(2 ** (level - 1))})
        return done, ("accrued" if accrued else "excluded"), generated, inserted


def _record_accrual(done, attr, ancestor, rule, level, amount, event, *,
                    plan=None, metadata, **snapshots):
    carry, _ = IBNetworkCarry.objects.get_or_create(referral=ancestor)
    before = _fraction(carry.remainder)
    total = before + amount
    cents = (total * 100).numerator // (total * 100).denominator
    after = total - Fraction(cents, 100)
    obligation = None
    if cents:
        obligation = IBCommissionObligation.objects.create(
            referral=ancestor, attribution=attr, rule=rule,
            rule_type=IBCommissionRule.RULE_SUB_IB_PER_LOT,
            source_event_type='sub_ib_accrual', source_event_id=done.pk,
            source_reference=f'Red IB evento {event.pk}, nivel {level}, incluye fracciones acumuladas',
            basis_quantity=event.qty, calculated_amount=Decimal(cents)/100,
            metadata={**metadata, 'level': level, 'direct_referral_id': attr.referral_id,
                      'exact_increment': str(amount), 'carry_before': str(before),
                      'carry_after': str(after), 'includes_prior_subcent_accruals': bool(before)},
            **snapshots)
    IBNetworkAccrual.objects.create(
        execution=done, referral=ancestor, rule=rule, level=level,
        percentage_plan=plan, exact_amount=str(amount), carry_before=str(before),
        carry_after=str(after), obligation=obligation)
    carry.remainder = str(after)
    carry.save(update_fields=['remainder'])
    return int(obligation is not None)


def sweep_network(batch_size=500):
    """Prefer eligible events. Receipts are authoritative; the cursor only rotates retries."""
    result = dict(scanned=0, generated=0, direct_created=0, accrued=0, excluded=0, duplicate=0, waiting=0, failed=0)
    first = IBCommissionRule.objects.filter(rule_type=IBCommissionRule.RULE_SUB_IB_BUDGET).order_by('effective_from').first()
    plan = IBNetworkPercentagePlan.objects.order_by('effective_from').first()
    starts = [row.effective_from for row in (first, plan) if row is not None]
    if not starts or batch_size <= 0:
        return result
    blocked = IBCommissionObligation.objects.filter(
        source_event_type='per_lot_execution', source_event_id=OuterRef('pk'),
        rule_type=IBCommissionRule.RULE_PER_LOT,
    ).filter(Q(is_held=True) | Q(status__in=(
        IBCommissionObligation.ST_CANCELLED, IBCommissionObligation.ST_REVERSED,
    )))
    pending = LotExecutionEvent.objects.filter(created_at__gte=min(starts), created_at__lte=timezone.now()).filter(
        ~Exists(IBNetworkExecution.objects.filter(event_id=OuterRef('pk')))
    )
    # Holds are reviewed on every pass, without taking a slot or writing a receipt.
    result['waiting'] = pending.filter(Exists(blocked)).count()
    ready = pending.filter(~Exists(blocked)).select_related('account').order_by('pk')
    key = 'ib:network:sweep:after:v1'
    try:
        after = cache.get(key, 0)
    except Exception:
        logger.warning('IB network retry cursor unavailable')
        after = 0
    events = list(ready.filter(pk__gt=after)[:batch_size])
    if after and len(events) < batch_size:
        events.extend(ready.filter(pk__lte=after)[:batch_size - len(events)])
    deadline = time.monotonic() + 8
    for event in events:
        if time.monotonic() >= deadline:
            break
        after = event.pk
        result['scanned'] += 1
        try:
            _, outcome, created, direct_created = _process_execution(event)
            result["direct_created"] += int(direct_created)
            result[outcome] += 1
            result['generated'] += created  # new, payable network obligations only
        except IBPaymentBlocked:
            result['waiting'] += 1
        except Exception:
            logger.exception('IB network failed event=%s; retained for retry', event.pk)
            result['failed'] += 1
    if result['scanned']:
        try:
            cache.set(key, after, timeout=3600)
        except Exception:
            logger.warning('IB network retry cursor could not be saved')
    return result
