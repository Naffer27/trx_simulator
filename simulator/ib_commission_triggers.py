"""
simulator/ib_commission_triggers.py
IB-COMMISSION-TRIGGERS-02A — additive reconciliation-sweep consumer layer.

Design Lock: IB-COMMISSION-TRIGGERS-02 — DESIGN LOCK V1 (revised, per
Owner engine-protection directive). Hard architectural rule this module
exists to satisfy: IB MAY CONSUME EXISTING DURABLE EVENTS. IB MUST NOT
CHANGE THE ENGINE THAT PRODUCES THEM.

This module contains ONLY read-then-generate sweep functions — it never
writes to LotExecutionEvent, Deposit, ChallengeEnrollment, or any
protected engine's own tables. It calls the shared
generator functions in simulator/ib_commission.py, which are themselves
idempotent (DB-constraint-backed) — running any sweep here twice, or
concurrently, or over overlapping time windows, converges on the same
set of IBCommissionObligation rows, never duplicates.

Scope: PER_LOT, CHALLENGE_PERCENT, DEPOSIT_PERCENT,
TRADING_COMMISSION_REVENUE_SHARE, SPREAD_REVENUE_SHARE
(IB-COMMISSION-PARITY-09C.1 — sweep_spread_revenue_share() below).
CPA_BONUS remains explicitly on HOLD / POLICY_PENDING — no sweep
function for it exists here (see IB-COMMISSION-TRIGGERS-02 Design Lock
V1, sections F/G/H/Q).

Every sweep function below returns a summary dict
{"scanned": int, "generated": int, "skipped": int} — "generated" counts
rows for which a NEW IBCommissionObligation was created this call;
"skipped" counts rows that already had one (idempotent no-op) or for
which the generator legitimately returned None (no attribution / no
rule / ambiguous rule / policy-excluded).
"""
import logging

from .ib_commission import (
    generate_challenge_percent_obligation, generate_deposit_percent_obligation,
    get_or_create_per_lot, generate_spread_revenue_share_obligation,
    generate_trading_commission_revenue_share_obligation,
)
from .models import (
    BrokerLedger, ChallengeEnrollment, Deposit, IBCommissionObligation,
    LotExecutionEvent, TradingAccount, IBCommissionRule, Referral,
)

logger = logging.getLogger("simulator.ib_commission_triggers")


def recovery_cutoff(cutoff):
    """Extend the normal sweep only for events after the installation boundary.

    Never infer a start date from historical accounts. A missing or unreadable
    marker retains the existing window. Replays with an explicit older cutoff
    still use the requested window.
    """
    from datetime import datetime
    from pathlib import Path
    from django.conf import settings
    from django.utils.timezone import is_aware
    try:
        raw = getattr(settings, "IB_LOT_RECOVERY_FROM", None)
        if raw is None:
            raw = (Path(settings.BASE_DIR) / ".env.ib-lot-start").read_text().strip()
        since = datetime.fromisoformat(raw)
        if not is_aware(since):
            raise ValueError
        return min(cutoff, since)
    except FileNotFoundError:
        return cutoff
    except (OSError, TypeError, ValueError):
        logger.warning("Invalid IB lot activation boundary; retaining the regular window")
        return cutoff


def sweep_per_lot(cutoff, batch_size=500, *, scheduled=False):
    """Select outstanding eligible openings *before* applying the batch limit.

    The cursor only rotates failures. PostgreSQL is authoritative for missing
    obligations. This function never credits a wallet or changes an execution.
    """
    import time
    from django.core.cache import cache
    from django.db.models import Exists, F, OuterRef, Q
    from django.utils import timezone

    result = {"scanned": 0, "generated": 0, "skipped": 0}
    if batch_size <= 0:
        return result
    start = recovery_cutoff(cutoff) if scheduled else cutoff
    existing = IBCommissionObligation.objects.filter(
        source_event_type="per_lot_execution", source_event_id=OuterRef("pk"))
    owner = "account__user__referral_attribution__referral_id"
    rates = IBCommissionRule.objects.filter(
        rule_type=IBCommissionRule.RULE_PER_LOT, enabled=True, fixed_amount__gt=0,
        effective_from__lte=OuterRef("created_at")
    ).filter(Q(referral=None) | Q(referral_id=OuterRef(owner))).filter(
        Q(effective_until=None) | Q(effective_until__gt=OuterRef("created_at")))
    eligible = LotExecutionEvent.objects.filter(
        created_at__gte=start, created_at__lte=timezone.now(),
        account__account_type__in=TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES,
        account__user__is_staff=False, account__user__is_superuser=False,
        account__user__referral_attribution__attributed_at__lte=F("created_at"),
        account__user__referral_attribution__referral__risk_status=Referral.RISK_ACTIVE,
    ).filter(Exists(rates))
    pending = eligible.filter(~Exists(existing)).select_related("account__user").order_by("pk")
    key = "ib:direct:sweep:after:v1"
    try:
        after = cache.get(key, 0)
    except Exception:
        logger.warning("IB direct retry cursor unavailable")
        after = 0
    rows = list(pending.filter(pk__gt=after)[:batch_size])
    if after and len(rows) < batch_size:
        rows.extend(pending.filter(pk__lte=after)[:batch_size-len(rows)])
    # Explicit reconciliation callers historically report already handled
    # events as skipped. Do not select or process them in the periodic task.
    if not scheduled and not rows:
        n = eligible.filter(Exists(existing))[:batch_size].count()
        result.update(scanned=n, skipped=n)
    deadline = time.monotonic() + 8
    for event in rows:
        if scheduled and time.monotonic() >= deadline:
            break
        after = event.pk
        result["scanned"] += 1
        try:
            _, created = get_or_create_per_lot(event)
        except Exception:
            logger.exception("IB direct event %s retained for retry", event.pk)
            created = False
        result["generated" if created else "skipped"] += 1
    if rows and result["scanned"]:
        try:
            cache.set(key, after, timeout=3600)
        except Exception:
            logger.warning("IB direct retry cursor could not be saved")
    logger.info("[ib_commission_triggers] sweep_per_lot %s", result)
    return result


def _sweep_other(cutoff, batch_size, scheduled, *, source, rule_type, generate,
                 field, owner, queryset):
    """Give outstanding eligible events the first slots, even after downtime."""
    import time
    from django.db.models import Exists, F, OuterRef, Q
    from django.utils import timezone
    from .ib_commission import settlement_start
    from .ib_reconciliation import rotating_batch, remember_position
    result = dict(scanned=0, generated=0, skipped=0)
    if batch_size <= 0:
        return result
    start = settlement_start() if scheduled else None
    if start:
        cutoff = min(cutoff, start)
    now = timezone.now()
    qs = queryset.filter(**{field + "__gte": cutoff, field + "__lte": now})
    if queryset.model == BrokerLedger:
        qs = qs.filter(economic_date__gte=cutoff.date(), economic_date__lte=now.date())
    existing = IBCommissionObligation.objects.filter(
        source_event_type=source, source_event_id=OuterRef("pk"))
    attr = owner + "__referral_attribution"
    rates = IBCommissionRule.objects.filter(
        rule_type=rule_type, enabled=True, percentage__gt=0, effective_from__lte=OuterRef(field),
    ).filter(Q(referral=None) | Q(referral_id=OuterRef(attr + "__referral_id"))).filter(
        Q(effective_until=None) | Q(effective_until__gt=OuterRef(field)))
    eligible = qs.filter(~Exists(existing), Exists(rates), **{
        owner + "__is_staff": False, owner + "__is_superuser": False,
        attr + "__attributed_at__lte": F(field),
        attr + "__referral__risk_status": Referral.RISK_ACTIVE,
    })
    if scheduled:
        if queryset.model == ChallengeEnrollment:
            eligible = eligible.filter(deposit__credited=True, deposit__user_id=F("user_id"),
                                       deposit__challenge_product_id=F("product_id"), deposit__amount_usd__gt=0)
        elif queryset.model == BrokerLedger:
            eligible = eligible.filter(amount__gt=0)
        else:
            eligible = eligible.filter(amount_usd__gt=0)
    rows = rotating_batch(eligible, batch_size, source, advance=False)
    deadline = time.monotonic() + 1.3
    for event in rows:
        if scheduled and time.monotonic() >= deadline:
            break
        result["scanned"] += 1
        try:
            item = generate(event)
        except Exception:
            logger.exception("Retained for IB retry %s #%s", source, event.pk)
            item = None
        result["generated" if item else "skipped"] += 1
    if result["scanned"]:
        remember_position(source, rows[result["scanned"] - 1].pk)
    if not scheduled and not rows:
        # Explicit reports count already handled and ineligible items as skipped.
        result["scanned"] = result["skipped"] = qs[:batch_size].count()
    return result


def sweep_challenge_percent(cutoff, batch_size=500, *, scheduled=False):
    return _sweep_other(
        cutoff, batch_size, scheduled, source="challenge_enrollment",
        rule_type=IBCommissionRule.RULE_CHALLENGE_PERCENT,
        generate=generate_challenge_percent_obligation, field="enrolled_at", owner="user",
        queryset=ChallengeEnrollment.objects.select_related("user", "deposit", "product"),
    )


def sweep_deposit_percent(cutoff, batch_size=500, *, scheduled=False):
    return _sweep_other(
        cutoff, batch_size, scheduled, source="deposit",
        rule_type=IBCommissionRule.RULE_DEPOSIT_PERCENT,
        generate=generate_deposit_percent_obligation, field="credited_at", owner="user",
        queryset=Deposit.objects.filter(credited=True, challenge_product__isnull=True).select_related("user"),
    )


def _ledger_rows(revenue_type):
    return BrokerLedger.objects.filter(
        source_account__account_type__in=TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES,
        revenue_type=revenue_type,
    ).select_related("source_account__user")


def sweep_trading_commission_revenue_share(cutoff, batch_size=500, *, scheduled=False):
    return _sweep_other(
        cutoff, batch_size, scheduled, source="broker_ledger_commission",
        rule_type=IBCommissionRule.RULE_TRADING_COMMISSION_REVENUE_SHARE,
        generate=generate_trading_commission_revenue_share_obligation,
        field="created_at", owner="source_account__user",
        queryset=_ledger_rows(BrokerLedger.REV_COMMISSION),
    )


def sweep_spread_revenue_share(cutoff, batch_size=500, *, scheduled=False):
    return _sweep_other(
        cutoff, batch_size, scheduled, source="broker_ledger_spread",
        rule_type=IBCommissionRule.RULE_SPREAD_REVENUE_SHARE,
        generate=generate_spread_revenue_share_obligation,
        field="created_at", owner="source_account__user",
        queryset=_ledger_rows(BrokerLedger.REV_SPREAD),
    )
