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


def _already_obligated(source_event_type, source_event_id):
    """
    Cheap pre-check used only for this module's own "generated" vs.
    "skipped" bookkeeping below — NOT the idempotency guarantee itself
    (that remains entirely owned by IBCommissionObligation's own DB
    UniqueConstraint, enforced inside each generate_*_obligation() call
    regardless of this check). source_event_type/source_event_id alone
    are sufficient here: they're already known from the source row
    itself, before resolving which referral (if any) applies, and that
    tuple's uniqueness doesn't depend on the referral half of the real
    constraint — at most one obligation of a given rule_type can ever
    exist for a given source event, for any referral.
    """
    return IBCommissionObligation.objects.filter(
        source_event_type=source_event_type, source_event_id=source_event_id,
    ).exists()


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
        rule_type=IBCommissionRule.RULE_PER_LOT, enabled=True,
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


def sweep_challenge_percent(cutoff, batch_size=500):
    """
    Scan ChallengeEnrollment rows created (enrolled_at) at or after
    `cutoff` and generate any missing CHALLENGE_PERCENT
    IBCommissionObligation for each, via the unmodified
    generate_challenge_percent_obligation() — which itself enforces the
    locked Owner policy that deposit=None (admin/manual) enrollments
    never generate a commission. Never touches ChallengeEnrollment or the
    payment engine that writes it.
    """
    enrollments = list(
        ChallengeEnrollment.objects.filter(enrolled_at__gte=cutoff)
        .select_related("product")
        .order_by("id")[:batch_size]
    )
    generated = 0
    skipped = 0
    for enrollment in enrollments:
        if _already_obligated("challenge_enrollment", enrollment.pk):
            skipped += 1
            continue
        try:
            obligation = generate_challenge_percent_obligation(enrollment)
        except Exception:
            logger.exception(
                "[ib_commission_triggers] sweep_challenge_percent failed for "
                "enrollment=%d — skipping, next sweep will retry",
                enrollment.pk,
            )
            skipped += 1
            continue
        if obligation is None:
            skipped += 1
        else:
            generated += 1
    result = {"scanned": len(enrollments), "generated": generated, "skipped": skipped}
    logger.info("[ib_commission_triggers] sweep_challenge_percent %s", result)
    return result


def sweep_deposit_percent(cutoff, batch_size=500):
    """
    Scan credited, non-challenge Deposit rows (credited_at at or after
    `cutoff`) and generate any missing DEPOSIT_PERCENT
    IBCommissionObligation for each, via the unmodified
    generate_deposit_percent_obligation(). Never touches Deposit or
    deposit_callback.
    """
    deposits = list(
        Deposit.objects.filter(
            credited=True, challenge_product__isnull=True, credited_at__gte=cutoff,
        ).order_by("id")[:batch_size]
    )
    generated = 0
    skipped = 0
    for deposit in deposits:
        if _already_obligated("deposit", deposit.pk):
            skipped += 1
            continue
        try:
            obligation = generate_deposit_percent_obligation(deposit)
        except Exception:
            logger.exception(
                "[ib_commission_triggers] sweep_deposit_percent failed for "
                "deposit=%d — skipping, next sweep will retry",
                deposit.pk,
            )
            skipped += 1
            continue
        if obligation is None:
            skipped += 1
        else:
            generated += 1
    result = {"scanned": len(deposits), "generated": generated, "skipped": skipped}
    logger.info("[ib_commission_triggers] sweep_deposit_percent %s", result)
    return result


def sweep_trading_commission_revenue_share(cutoff, batch_size=500):
    """
    IB-COMMISSION-TRIGGERS-02C. Scan BrokerLedger REV_COMMISSION rows
    created at or after `cutoff` and generate any missing
    TRADING_COMMISSION_REVENUE_SHARE IBCommissionObligation for each, via
    the unmodified generate_trading_commission_revenue_share_obligation().
    Reads BrokerLedger directly — the already-durable broker revenue
    record — and never scans/recomputes from Trade, Position,
    LotExecutionEvent, or LedgerEntry. Never touches BrokerLedger or the
    engine that writes it. Never consumes REV_SPREAD (excluded by the
    revenue_type filter below) — that is sweep_spread_revenue_share()'s
    own, separate domain (IB-COMMISSION-PARITY-09C.1).

    BROKER-ECONOMICS-05 — Backfill Safety Guard. Both created_at AND
    economic_date must be inside the window. economic_date=NULL (every
    pre-05 legacy row, or any future row a writer failed to set it on)
    never satisfies economic_date__gte=... — ordinary SQL NULL
    comparison semantics, identical on SQLite and PostgreSQL — so such
    rows are permanently excluded here, never swept.
    """
    rows = list(
        BrokerLedger.objects.filter(
            source_account__account_type__in=TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES,
            revenue_type=BrokerLedger.REV_COMMISSION,
            created_at__gte=cutoff,
            economic_date__gte=cutoff.date(),
        ).order_by("id")[:batch_size]
    )
    generated = 0
    skipped = 0
    for row in rows:
        if _already_obligated("broker_ledger_commission", row.pk):
            skipped += 1
            continue
        try:
            obligation = generate_trading_commission_revenue_share_obligation(row)
        except Exception:
            logger.exception(
                "[ib_commission_triggers] sweep_trading_commission_revenue_share "
                "failed for broker_ledger=%d — skipping, next sweep will retry",
                row.pk,
            )
            skipped += 1
            continue
        if obligation is None:
            skipped += 1
        else:
            generated += 1
    result = {"scanned": len(rows), "generated": generated, "skipped": skipped}
    logger.info("[ib_commission_triggers] sweep_trading_commission_revenue_share %s", result)
    return result


def sweep_spread_revenue_share(cutoff, batch_size=500):
    """
    IB-COMMISSION-PARITY-09C.1. Scan BrokerLedger REV_SPREAD rows
    created at or after `cutoff` and generate any missing
    SPREAD_REVENUE_SHARE IBCommissionObligation for each, via the
    unmodified generate_spread_revenue_share_obligation(). Reads
    BrokerLedger directly — the already-durable broker revenue record —
    and never scans/recomputes from Trade, Position, LotExecutionEvent,
    or LedgerEntry, never re-queries market data. Never touches
    BrokerLedger or the engine that writes it. Never consumes
    REV_COMMISSION (excluded by the revenue_type filter below) — that
    is sweep_trading_commission_revenue_share()'s own, separate domain.

    IB-COMMISSION-PARITY-09C's certified fact, unchanged by this
    function: REV_SPREAD rows simply do not exist for the pending/stop/
    limit-trigger execution path — this sweep only ever finds rows for
    executions where one was actually written, exactly mirroring the
    (already-shipped, already-certified) commission sweep's own
    "scan what's durable, never synthesize" discipline.

    BROKER-ECONOMICS-05 — Backfill Safety Guard. Same double-filter
    discipline as sweep_trading_commission_revenue_share() above — see
    its docstring for the NULL-exclusion rationale.
    """
    rows = list(
        BrokerLedger.objects.filter(
            source_account__account_type__in=TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES,
            revenue_type=BrokerLedger.REV_SPREAD,
            created_at__gte=cutoff,
            economic_date__gte=cutoff.date(),
        ).order_by("id")[:batch_size]
    )
    generated = 0
    skipped = 0
    for row in rows:
        if _already_obligated("broker_ledger_spread", row.pk):
            skipped += 1
            continue
        try:
            obligation = generate_spread_revenue_share_obligation(row)
        except Exception:
            logger.exception(
                "[ib_commission_triggers] sweep_spread_revenue_share "
                "failed for broker_ledger=%d — skipping, next sweep will retry",
                row.pk,
            )
            skipped += 1
            continue
        if obligation is None:
            skipped += 1
        else:
            generated += 1
    result = {"scanned": len(rows), "generated": generated, "skipped": skipped}
    logger.info("[ib_commission_triggers] sweep_spread_revenue_share %s", result)
    return result
