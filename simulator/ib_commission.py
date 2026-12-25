"""
simulator/ib_commission.py
IB-COMMISSION-ENGINE-01 — rule resolution + PER_LOT commission calculation.

Approved design: IB-COMMISSION-RULES-DESIGN-01 /
IB-COMMISSION-RULES-DESIGN-01A / IB-PER-LOT-EXECUTION-EVENT-DESIGN-01.

Scope of this module:
  - resolve_applicable_rule() — the 3-tier precedence resolver
    (per-IB override -> global -> None), fail-closed on ambiguity.
  - generate_per_lot_obligation() — PER_LOT commission calculation from a
    single LotExecutionEvent (IB-COMMISSION-ENGINE-01).
  - generate_challenge_percent_obligation() — CHALLENGE_PERCENT
    commission from a single, deposit-backed ChallengeEnrollment
    (IB-COMMISSION-TRIGGERS-02A).
  - generate_deposit_percent_obligation() — DEPOSIT_PERCENT commission
    from a single credited, non-challenge Deposit
    (IB-COMMISSION-TRIGGERS-02A).
  - generate_trading_commission_revenue_share_obligation() —
    TRADING_COMMISSION_REVENUE_SHARE commission from a single
    BrokerLedger REV_COMMISSION row (IB-COMMISSION-TRIGGERS-02C).
    Consumes the already-calculated broker revenue amount directly —
    never recomputes qty/price/contract-size/commission-rate.
  - generate_spread_revenue_share_obligation() — SPREAD_REVENUE_SHARE
    commission from a single BrokerLedger REV_SPREAD row
    (IB-COMMISSION-PARITY-09C.1). Mirrors the TRADING_COMMISSION_
    REVENUE_SHARE generator's shape exactly — consumes
    broker_ledger.amount directly, never recomputes pips/bid/ask/
    contract-size. REV_SPREAD does not exist for every execution (see
    that function's own docstring) — no obligation is generated when it
    doesn't, never a fabricated/zero-basis one.

Every generate_*_obligation() function is idempotent (DB-constraint-
backed, never merely an in-process check) and creates an
IBCommissionObligation here NEVER moves money: no credit_wallet(), no
WalletTransaction, no LedgerEntry, no TreasuryOperationRequest. It is
purely a calculated PENDING liability record.

None of these functions is called automatically by any engine
(simulator/consumers.py, simulator/views.py, simulator/population_engine.py)
— they are invoked only by the additive sweep functions in
simulator/ib_commission_triggers.py, which read already-durable rows
those engines produce, unmodified. CPA_BONUS remains on HOLD /
POLICY_PENDING — no generator function exists yet for it.
"""
import logging
from decimal import ROUND_HALF_EVEN, Decimal

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .ib_network_controls import client_attribution
from .models import (
    BrokerLedger, ChallengeEnrollment, Deposit, IBCommissionObligation,
    IBCommissionRule, LotExecutionEvent, Referral, TradingAccount,
)

logger = logging.getLogger("simulator.ib_commission")


class AmbiguousCommissionRuleError(Exception):
    """Raised by resolve_applicable_rule() when more than one candidate
    rule is simultaneously active at the same precedence tier — a data-
    integrity situation the partial unique index on IBCommissionRule
    should normally prevent. Never guessed past: callers must treat this
    as "no rule resolved", not silently pick one."""


def _money_round(value: Decimal) -> Decimal:
    """Explicit, deterministic 2dp rounding for commission amounts —
    ROUND_HALF_EVEN, same convention consumers.py::_money_round()
    documents and pins for ledger-facing amounts (LEDGER-ROUNDING-
    RECONCILIATION-01) — made explicit here rather than left to the
    implicit default decimal context, so a future context change can
    never silently alter financial rounding. Not imported from
    consumers.py on purpose — this module has no WS dependency."""
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)


def resolve_applicable_rule(referral, rule_type, at_time=None):
    """
    3-tier precedence resolver (IB-COMMISSION-RULES-DESIGN-01 section C):
      1. active per-IB override (referral=<referral>)
      2. otherwise active global rule (referral=None)
      3. otherwise None

    "Active" = enabled=True, effective_from <= at_time, and
    (effective_until is NULL or effective_until > at_time).

    A disabled or expired per-IB override is treated as ABSENT — falls
    through to the global tier, never to "zero commission". A future-
    dated rule is inactive (falls through) regardless of tier.

    Raises AmbiguousCommissionRuleError if more than one candidate
    resolves at a single tier — never guesses. Callers must treat that
    as "no rule", not attempt to pick one.
    """
    at_time = at_time or timezone.now()

    def _active_candidates(referral_filter):
        return IBCommissionRule.objects.filter(
            rule_type=rule_type,
            referral=referral_filter,
            enabled=True,
            effective_from__lte=at_time,
        ).filter(
            Q(effective_until__isnull=True) | Q(effective_until__gt=at_time)
        )

    if referral is not None:
        per_ib = list(_active_candidates(referral))
        if len(per_ib) > 1:
            raise AmbiguousCommissionRuleError(
                f"Ambiguous per-IB {rule_type} rule for referral={referral.pk} "
                f"at {at_time.isoformat()} — {len(per_ib)} candidates: "
                f"{[r.pk for r in per_ib]}"
            )
        if len(per_ib) == 1:
            return per_ib[0]

    global_candidates = list(_active_candidates(None))
    if len(global_candidates) > 1:
        raise AmbiguousCommissionRuleError(
            f"Ambiguous global {rule_type} rule at {at_time.isoformat()} — "
            f"{len(global_candidates)} candidates: {[r.pk for r in global_candidates]}"
        )
    if len(global_candidates) == 1:
        return global_candidates[0]

    return None


def _referral_is_active(referral: Referral) -> bool:
    """
    IB-RISK-HOLDS-07B — shared gate, called by all four generate_*_
    obligation() functions below (never from inside
    resolve_applicable_rule() itself — that function has a second,
    display-only caller, simulator/ib_admin_ops.py::ib_effective_rate(),
    that must keep showing an IB's configured rate even while frozen;
    injecting a freeze check there would silently break that display).

    Fail-closed per IB-RISK-HOLDS-07A section Q: only an EXACT match on
    Referral.RISK_ACTIVE passes. Any other value — including a future,
    not-yet-defined risk_status this function doesn't know about — is
    treated as inactive, never guessed past.
    """
    return referral.risk_status == Referral.RISK_ACTIVE


def settlement_start():
    """Prospective boundary shared by the sweeps and direct generation."""
    from datetime import datetime
    from pathlib import Path
    from django.conf import settings
    try:
        value = getattr(settings, "IB_SETTLEMENT_FROM", None)
        if value is None:
            value = (Path(settings.BASE_DIR) / ".env.ib-settlement-start").read_text().strip()
        start = datetime.fromisoformat(value)
        if not timezone.is_aware(start):
            raise ValueError("IB settlement date must have a timezone")
        return start
    except FileNotFoundError:
        return None


def _record_direct(*, referral, rule_type, source_event_type, source_event_id,
                   defaults, event_at, exact):
    """Called inside atomic(). Serialize by IB, as in the existing network.
    One unique receipt per event. Only completed cents can become PENDING.
    """
    key = dict(referral=referral, rule_type=rule_type, source_event_type=source_event_type,
               source_event_id=source_event_id)
    ib = Referral.objects.select_for_update().get(pk=referral.pk)
    rows = IBCommissionObligation.objects
    existing = rows.filter(**key).first()
    if existing:
        return existing, False
    if not _referral_is_active(ib) or not exact.is_finite() or exact <= 0:
        return None, False
    start = settlement_start()
    if start is None or event_at >= start:
        # Every new receipt freezes the amount even for an exact whole cent.
        # Rate revisions and other currencies have independent remainders.
        previous = rows.filter(
            referral=ib, rule=defaults["rule"], currency=defaults["currency"],
            rule_type=rule_type, metadata__ib_fraction_v=1,
        ).order_by("-pk").values_list("metadata", flat=True).first()
        before = Decimal(previous["carry_after"]) if previous else Decimal("0")
        if not Decimal("0") <= before < Decimal("0.01"):
            raise ValueError("Invalid IB fraction")
        total = before + exact
        amount = total.quantize(Decimal("0.01"), rounding="ROUND_DOWN")
        defaults["metadata"] = dict(ib_fraction_v=1, exact_increment=str(exact),
                                    carry_before=str(before), carry_after=str(total-amount))
        defaults["calculated_amount"] = amount
        if not amount:
            defaults["status"] = IBCommissionObligation.ST_ACCRUED
    elif not defaults["calculated_amount"]:
        # Close the legacy window without creating a payable zero or affecting
        # new fractional balances. No receipt is backfilled by this release.
        return None, False
    return rows.get_or_create(**key, defaults=defaults)


def generate_per_lot_obligation(lot_execution_event: LotExecutionEvent):
    """
    Calculate (never credit) the PER_LOT IB commission owed for a single
    LotExecutionEvent. Creates exactly one PENDING IBCommissionObligation,
    or returns None (no error) when there's nothing to generate:
      - the executing account has no user, or that user has no
        ReferralAttribution (not a referred trader — the common case)
      - no PER_LOT rule resolves for this referral at this event's time
      - the rule tier is ambiguous (fail-closed, logged)

    Idempotent: a second call for the SAME LotExecutionEvent returns the
    existing obligation, never creates a duplicate — enforced by the DB
    UniqueConstraint on (referral, rule_type, source_event_type,
    source_event_id), not merely by an in-process check, so this is safe
    across retries, duplicate signals, and process restarts.

    Never moves money: no credit_wallet(), no WalletTransaction, no
    LedgerEntry, no TreasuryOperationRequest. Only ever writes a PENDING
    IBCommissionObligation row.
    """
    return get_or_create_per_lot(lot_execution_event)[0]


def get_or_create_per_lot(lot_execution_event):
    """Report actual inserts, including races and the network's direct leg."""
    # Cash-funded trading accounts only. Demo/prop balances are synthetic;
    # an execution there must not create a cash-payable per-lot liability.
    if lot_execution_event.account.account_type not in TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES:
        return None, False

    user = lot_execution_event.account.user
    if user is None:
        return None, False

    attribution = client_attribution(user.pk, lot_execution_event.created_at)
    if attribution is None:
        return None, False

    referral = attribution.referral
    if not _referral_is_active(referral):
        return None, False

    try:
        rule = resolve_applicable_rule(
            referral, IBCommissionRule.RULE_PER_LOT,
            at_time=lot_execution_event.created_at,
        )
    except AmbiguousCommissionRuleError as exc:
        logger.error(
            "[ib_commission] PER_LOT rule resolution ambiguous for "
            "lot_execution_event=%d referral=%d — refusing to generate "
            "an obligation: %s",
            lot_execution_event.pk, referral.pk, exc,
        )
        return None, False

    if rule is None:
        return None, False

    basis_quantity = lot_execution_event.qty
    applied_fixed_rate = rule.fixed_amount
    calculated_amount = _money_round(basis_quantity * applied_fixed_rate)

    source_reference = (
        f"LotExecutionEvent #{lot_execution_event.pk} "
        f"{lot_execution_event.symbol} {lot_execution_event.side} "
        f"qty={lot_execution_event.qty} ({lot_execution_event.entry_path})"
    )

    # Idempotency: the DB UniqueConstraint on IBCommissionObligation
    # (referral, rule_type, source_event_type, source_event_id) is the
    # real guarantee — get_or_create() is the fast path for the common
    # case; the IntegrityError fallback covers a genuine race (two
    # concurrent callers for the same event), mirroring the exact
    # pattern already established for ReferralAttribution/PayoutAttempt
    # elsewhere in this codebase.
    try:
        with transaction.atomic():
            obligation, created = _record_direct(
                event_at=lot_execution_event.created_at, exact=basis_quantity * applied_fixed_rate,
                referral=referral,
                rule_type=IBCommissionRule.RULE_PER_LOT,
                source_event_type="per_lot_execution",
                source_event_id=lot_execution_event.pk,
                defaults={
                    "attribution": attribution,
                    "rule": rule,
                    "source_reference": source_reference,
                    "basis_quantity": basis_quantity,
                    "applied_fixed_rate": applied_fixed_rate,
                    "calculated_amount": calculated_amount,
                    "currency": "USD",
                    "status": IBCommissionObligation.ST_PENDING,
                },
            )
    except IntegrityError:
        created = False
        obligation = IBCommissionObligation.objects.get(
            referral=referral,
            rule_type=IBCommissionRule.RULE_PER_LOT,
            source_event_type="per_lot_execution",
            source_event_id=lot_execution_event.pk,
        )

    return obligation, created


def generate_challenge_percent_obligation(enrollment: ChallengeEnrollment):
    """
    IB-COMMISSION-TRIGGERS-02A. Calculate (never credit) the
    CHALLENGE_PERCENT IB commission owed for a single ChallengeEnrollment.
    Creates exactly one PENDING IBCommissionObligation, or returns None
    (no error) when there's nothing to generate:
      - the enrollment has no linked Deposit (deposit_id is None —
        OWNER POLICY locked for this block: admin/manual enrollments
        never generate a commission, only real deposit-backed purchases)
      - the enrolling user has no ReferralAttribution
      - no CHALLENGE_PERCENT rule resolves for this referral at this
        enrollment's time (enrolled_at)
      - the rule tier is ambiguous (fail-closed, logged)

    The credited payment records the agreed price of the challenge. Idempotent — same DB-constraint-backed
    guarantee as generate_per_lot_obligation(). Never moves money.
    """
    if enrollment.deposit_id is None:
        return None

    user = enrollment.user
    if user is None:
        return None

    attribution = client_attribution(user.pk, enrollment.enrolled_at)
    if attribution is None:
        return None

    referral = attribution.referral
    if not _referral_is_active(referral):
        return None

    try:
        rule = resolve_applicable_rule(
            referral, IBCommissionRule.RULE_CHALLENGE_PERCENT,
            at_time=enrollment.enrolled_at,
        )
    except AmbiguousCommissionRuleError as exc:
        logger.error(
            "[ib_commission] CHALLENGE_PERCENT rule resolution ambiguous for "
            "enrollment=%d referral=%d — refusing to generate an obligation: %s",
            enrollment.pk, referral.pk, exc,
        )
        return None

    if rule is None:
        return None

    payment = enrollment.deposit
    if (not payment.credited or payment.user_id != enrollment.user_id
            or payment.challenge_product_id != enrollment.product_id or payment.amount_usd <= 0):
        return None
    basis_amount = payment.amount_usd
    applied_percentage_rate = rule.percentage
    calculated_amount = _money_round(basis_amount * applied_percentage_rate / Decimal("100"))

    source_reference = (
        f"ChallengeEnrollment #{enrollment.pk} product={enrollment.product_id} "
        f"deposit={enrollment.deposit_id}"
    )

    try:
        with transaction.atomic():
            obligation, created = _record_direct(
                event_at=enrollment.enrolled_at, exact=basis_amount * applied_percentage_rate / Decimal("100"),
                referral=referral,
                rule_type=IBCommissionRule.RULE_CHALLENGE_PERCENT,
                source_event_type="challenge_enrollment",
                source_event_id=enrollment.pk,
                defaults={
                    "attribution": attribution,
                    "rule": rule,
                    "source_reference": source_reference,
                    "basis_amount": basis_amount,
                    "applied_percentage_rate": applied_percentage_rate,
                    "calculated_amount": calculated_amount,
                    "currency": "USD",
                    "status": IBCommissionObligation.ST_PENDING,
                },
            )
    except IntegrityError:
        obligation = IBCommissionObligation.objects.get(
            referral=referral,
            rule_type=IBCommissionRule.RULE_CHALLENGE_PERCENT,
            source_event_type="challenge_enrollment",
            source_event_id=enrollment.pk,
        )

    return obligation


def generate_deposit_percent_obligation(deposit: Deposit):
    """
    IB-COMMISSION-TRIGGERS-02A. Calculate (never credit) the
    DEPOSIT_PERCENT IB commission owed for a single credited, non-
    challenge Deposit. Creates exactly one PENDING IBCommissionObligation,
    or returns None (no error) when:
      - the deposit is not yet credited, or is a challenge-purchase
        deposit (challenge_product_id is not None — that's
        generate_challenge_percent_obligation()'s domain, not this one)
      - the depositing user has no ReferralAttribution
      - no DEPOSIT_PERCENT rule resolves for this referral at this
        deposit's credited time
      - the rule tier is ambiguous (fail-closed, logged)

    Existing optional DEPOSIT_PERCENT terms use the requested amount
    on credited traditional deposits. Portal cash flow uses confirmed
    amounts instead. A different payout basis requires a separate policy.

    Idempotent — same DB-constraint-backed guarantee as
    generate_per_lot_obligation(). Never moves money.
    """
    if not deposit.credited or deposit.challenge_product_id is not None:
        return None

    user = deposit.user
    if user is None:
        return None

    attribution = client_attribution(user.pk, deposit.credited_at or deposit.created_at)
    if attribution is None:
        return None

    referral = attribution.referral
    if not _referral_is_active(referral):
        return None
    at_time = deposit.credited_at or deposit.created_at

    try:
        rule = resolve_applicable_rule(
            referral, IBCommissionRule.RULE_DEPOSIT_PERCENT,
            at_time=at_time,
        )
    except AmbiguousCommissionRuleError as exc:
        logger.error(
            "[ib_commission] DEPOSIT_PERCENT rule resolution ambiguous for "
            "deposit=%d referral=%d — refusing to generate an obligation: %s",
            deposit.pk, referral.pk, exc,
        )
        return None

    if rule is None:
        return None

    basis_amount = deposit.amount_usd
    applied_percentage_rate = rule.percentage
    calculated_amount = _money_round(basis_amount * applied_percentage_rate / Decimal("100"))

    source_reference = f"Deposit #{deposit.pk} amount_usd={deposit.amount_usd}"

    try:
        with transaction.atomic():
            obligation, created = _record_direct(
                event_at=at_time, exact=basis_amount * applied_percentage_rate / Decimal("100"),
                referral=referral,
                rule_type=IBCommissionRule.RULE_DEPOSIT_PERCENT,
                source_event_type="deposit",
                source_event_id=deposit.pk,
                defaults={
                    "attribution": attribution,
                    "rule": rule,
                    "source_reference": source_reference,
                    "basis_amount": basis_amount,
                    "applied_percentage_rate": applied_percentage_rate,
                    "calculated_amount": calculated_amount,
                    "currency": "USD",
                    "status": IBCommissionObligation.ST_PENDING,
                },
            )
    except IntegrityError:
        obligation = IBCommissionObligation.objects.get(
            referral=referral,
            rule_type=IBCommissionRule.RULE_DEPOSIT_PERCENT,
            source_event_type="deposit",
            source_event_id=deposit.pk,
        )

    return obligation


def generate_trading_commission_revenue_share_obligation(broker_ledger: BrokerLedger):
    """
    IB-COMMISSION-TRIGGERS-02C. Calculate (never credit) the
    TRADING_COMMISSION_REVENUE_SHARE IB commission owed for a single
    BrokerLedger REV_COMMISSION row. Creates exactly one PENDING
    IBCommissionObligation, or returns None (no error) when:
      - the row's revenue_type is not REV_COMMISSION (e.g. REV_SPREAD —
        that is a separate, on-HOLD rule type, not this one)
      - amount is not positive (defensive — real REV_COMMISSION rows are
        always created with amount > 0 by consumers.py, but BrokerLedger
        itself has no DB-level CheckConstraint enforcing that, unlike
        IBCommissionRule; this generator does not trust the absence of a
        schema guarantee it does not itself own)
      - source_account_id is None (defensive — schema-legal via SET_NULL
        on TradingAccount delete, never hit by a live REV_COMMISSION row
        in practice)
      - the executing account has no user, or that user has no
        ReferralAttribution
      - no TRADING_COMMISSION_REVENUE_SHARE rule resolves for this
        referral at this row's created_at
      - the rule tier is ambiguous (fail-closed, logged)

    basis_amount is broker_ledger.amount — the broker's own,
    already-calculated commission revenue for this execution. This
    function NEVER recomputes qty/price/contract_size/commission-rate;
    IB-COMMISSION-TRIGGERS-02C's authorized architecture is to consume
    the durable broker revenue record, not re-derive it. Idempotent —
    same DB-constraint-backed guarantee as the other three generators in
    this module. Never moves money.
    """
    if broker_ledger.revenue_type != BrokerLedger.REV_COMMISSION:
        return None

    # BROKER-ECONOMICS-05 — Backfill Safety Guard. A row with no
    # economic_date (every pre-05 legacy row, or any row a writer
    # somehow failed to set it on) never reaches this function in
    # practice — the sweep's own economic_date__gte filter already
    # excludes it. This is a second, independent guard for any other
    # caller of this generator, so a missing economic date can never
    # silently resolve a commission rule by any other timestamp.
    if broker_ledger.economic_date is None:
        return None

    if broker_ledger.amount is None or broker_ledger.amount <= 0:
        return None

    # Ledger rows also exist for practice and prop products. The same
    # eligibility boundary applies here as for per-lot compensation.
    if (broker_ledger.source_account_id is None or
            broker_ledger.source_account.account_type not in TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES):
        return None

    user = broker_ledger.source_account.user
    if user is None:
        return None

    attribution = client_attribution(user.pk, broker_ledger.created_at)
    if attribution is None:
        return None

    referral = attribution.referral
    if not _referral_is_active(referral):
        return None

    try:
        # BROKER-ECONOMICS-05 note: rule resolution deliberately still
        # uses created_at, NOT economic_date, here. effective_from/
        # effective_until are DateTimeFields; economic_date is a bare
        # DateField, so using it would silently compare against midnight
        # of that date instead of the row's real moment, breaking
        # same-day rate-versioning precision (confirmed against
        # test_ib_commission_parity_09b.py's own same-day rate-change
        # test). Since economic_date is always set to created_at.date()
        # by every current writer (no backfill tool exists — see
        # BROKER-ECONOMICS-05A), the two never diverge today, so this
        # loses nothing while avoiding a real precision regression.
        rule = resolve_applicable_rule(
            referral, IBCommissionRule.RULE_TRADING_COMMISSION_REVENUE_SHARE,
            at_time=broker_ledger.created_at,
        )
    except AmbiguousCommissionRuleError as exc:
        logger.error(
            "[ib_commission] TRADING_COMMISSION_REVENUE_SHARE rule resolution "
            "ambiguous for broker_ledger=%d referral=%d — refusing to generate "
            "an obligation: %s",
            broker_ledger.pk, referral.pk, exc,
        )
        return None

    if rule is None:
        return None

    basis_amount = broker_ledger.amount
    applied_percentage_rate = rule.percentage
    calculated_amount = _money_round(basis_amount * applied_percentage_rate / Decimal("100"))

    source_reference = (
        f"BrokerLedger #{broker_ledger.pk} REV_COMMISSION "
        f"account={broker_ledger.source_account_id} amount={broker_ledger.amount}"
    )

    try:
        with transaction.atomic():
            obligation, created = _record_direct(
                event_at=broker_ledger.created_at, exact=basis_amount * applied_percentage_rate / Decimal("100"),
                referral=referral,
                rule_type=IBCommissionRule.RULE_TRADING_COMMISSION_REVENUE_SHARE,
                source_event_type="broker_ledger_commission",
                source_event_id=broker_ledger.pk,
                defaults={
                    "attribution": attribution,
                    "rule": rule,
                    "source_reference": source_reference,
                    "basis_amount": basis_amount,
                    "applied_percentage_rate": applied_percentage_rate,
                    "calculated_amount": calculated_amount,
                    "currency": "USD",
                    "status": IBCommissionObligation.ST_PENDING,
                },
            )
    except IntegrityError:
        obligation = IBCommissionObligation.objects.get(
            referral=referral,
            rule_type=IBCommissionRule.RULE_TRADING_COMMISSION_REVENUE_SHARE,
            source_event_type="broker_ledger_commission",
            source_event_id=broker_ledger.pk,
        )

    return obligation


def generate_spread_revenue_share_obligation(broker_ledger: BrokerLedger):
    """
    IB-COMMISSION-PARITY-09C.1. Calculate (never credit) the
    SPREAD_REVENUE_SHARE IB commission owed for a single BrokerLedger
    REV_SPREAD row. Creates exactly one PENDING IBCommissionObligation,
    or returns None (no error) when:
      - the row's revenue_type is not REV_SPREAD (e.g. REV_COMMISSION —
        that is generate_trading_commission_revenue_share_obligation()'s
        domain, not this one)
      - amount is not positive (defensive — real REV_SPREAD rows are
        always created with amount > 0 by consumers.py, but BrokerLedger
        itself has no DB-level CheckConstraint enforcing that, unlike
        IBCommissionRule; this generator does not trust the absence of a
        schema guarantee it does not itself own)
      - source_account_id is None (defensive — schema-legal via SET_NULL
        on TradingAccount delete, never hit by a live REV_SPREAD row in
        practice)
      - the executing account has no user, or that user has no
        ReferralAttribution
      - no SPREAD_REVENUE_SHARE rule resolves for this referral at this
        row's created_at
      - the rule tier is ambiguous (fail-closed, logged)

    basis_amount is broker_ledger.amount — the broker's own,
    already-captured spread revenue for this execution (IB-COMMISSION-
    PARITY-09C's certified SSOT: REV_SPREAD.amount is written verbatim
    from the same Decimal the trader was charged via LedgerEntry(EV_FEE)
    in the same statement, in simulator/consumers.py — see that
    module's own O.6c-1aa comment). This function NEVER recomputes
    qty/price/contract_size/pips/bid/ask; it consumes the durable
    broker revenue record exactly as generate_trading_commission_
    revenue_share_obligation() already does for REV_COMMISSION —
    mirrors that function's shape line-for-line, not a second
    architecture. Idempotent — same DB-constraint-backed guarantee as
    the other generators in this module. Never moves money.

    IB-COMMISSION-PARITY-09C's certified, deliberate consequence: the
    pending/stop/limit-trigger execution path never writes REV_SPREAD
    at all (no live pricing data to compute a markup from at trigger
    time — see simulator/consumers.py::_trigger_pending_order_core's
    own docstring) — this generator is never even called for that path,
    since no REV_SPREAD row exists to sweep. This is correct, existing,
    unmodified engine behavior, not a gap this block closes.
    """
    if broker_ledger.revenue_type != BrokerLedger.REV_SPREAD:
        return None

    # BROKER-ECONOMICS-05 — Backfill Safety Guard. See the identical
    # guard in generate_trading_commission_revenue_share_obligation()
    # above.
    if broker_ledger.economic_date is None:
        return None

    if broker_ledger.amount is None or broker_ledger.amount <= 0:
        return None

    # Ledger rows also exist for practice and prop products. The same
    # eligibility boundary applies here as for per-lot compensation.
    if (broker_ledger.source_account_id is None or
            broker_ledger.source_account.account_type not in TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES):
        return None

    user = broker_ledger.source_account.user
    if user is None:
        return None

    attribution = client_attribution(user.pk, broker_ledger.created_at)
    if attribution is None:
        return None

    referral = attribution.referral
    if not _referral_is_active(referral):
        return None

    try:
        # BROKER-ECONOMICS-05 note: see the identical rationale in
        # generate_trading_commission_revenue_share_obligation() above —
        # rule resolution deliberately keeps using created_at (full
        # datetime precision), not economic_date (date-only), to avoid
        # a same-day rate-versioning regression.
        rule = resolve_applicable_rule(
            referral, IBCommissionRule.RULE_SPREAD_REVENUE_SHARE,
            at_time=broker_ledger.created_at,
        )
    except AmbiguousCommissionRuleError as exc:
        logger.error(
            "[ib_commission] SPREAD_REVENUE_SHARE rule resolution "
            "ambiguous for broker_ledger=%d referral=%d — refusing to generate "
            "an obligation: %s",
            broker_ledger.pk, referral.pk, exc,
        )
        return None

    if rule is None:
        return None

    basis_amount = broker_ledger.amount
    applied_percentage_rate = rule.percentage
    calculated_amount = _money_round(basis_amount * applied_percentage_rate / Decimal("100"))

    source_reference = (
        f"BrokerLedger #{broker_ledger.pk} REV_SPREAD "
        f"account={broker_ledger.source_account_id} amount={broker_ledger.amount}"
    )

    try:
        with transaction.atomic():
            obligation, created = _record_direct(
                event_at=broker_ledger.created_at, exact=basis_amount * applied_percentage_rate / Decimal("100"),
                referral=referral,
                rule_type=IBCommissionRule.RULE_SPREAD_REVENUE_SHARE,
                source_event_type="broker_ledger_spread",
                source_event_id=broker_ledger.pk,
                defaults={
                    "attribution": attribution,
                    "rule": rule,
                    "source_reference": source_reference,
                    "basis_amount": basis_amount,
                    "applied_percentage_rate": applied_percentage_rate,
                    "calculated_amount": calculated_amount,
                    "currency": "USD",
                    "status": IBCommissionObligation.ST_PENDING,
                },
            )
    except IntegrityError:
        obligation = IBCommissionObligation.objects.get(
            referral=referral,
            rule_type=IBCommissionRule.RULE_SPREAD_REVENUE_SHARE,
            source_event_type="broker_ledger_spread",
            source_event_id=broker_ledger.pk,
        )

    return obligation
