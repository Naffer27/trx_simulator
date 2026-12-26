"""Read-only monetary projections. UTC windows include their start, never their end."""
from decimal import Decimal

from django.db.models import Exists, F, Max, OuterRef, Q, Sum
from django.db.models.functions import Coalesce

from .luma_models import LumaQuote
from .models import Deposit, PayoutAttempt, WalletTransaction as Tx, WithdrawalRequest as Withdrawal

ZERO = Decimal("0.00")


def within(qs, field, start, end):
    if start is not None:
        qs = qs.filter(**{field + "__gte": start})
    if end is not None:
        qs = qs.filter(**{field + "__lt": end})
    return qs


def deposit_sources(user_ids, end, start=None):
    """One economic credit per matching wallet entry. Split or missing links need review."""
    luma = LumaQuote.objects.filter(
        status="CREDITED", credited_at__isnull=False, credit_usd__gt=0,
        wallet_transaction__wallet__user_id=F("user_id"),
        wallet_transaction__wallet__currency="USD",
        wallet_transaction__tx_type=Tx.TX_DEPOSIT,
        wallet_transaction__amount=F("credit_usd"),
        wallet_transaction__internal_transfer__isnull=True,
        wallet_transaction__deposit__challenge_product__isnull=True,
    ).filter(Q(wallet_transaction__deposit__isnull=True) |
             Q(wallet_transaction__deposit__user_id=F("user_id")))
    postings = Tx.objects.filter(deposit_id=OuterRef("pk"), tx_type=Tx.TX_DEPOSIT).order_by("pk")
    valid = postings.filter(
        wallet__user_id=OuterRef("user_id"), wallet__currency="USD", internal_transfer__isnull=True,
        amount=OuterRef("confirmed_usd"), lumaquote__isnull=True,
    )
    legacy = Deposit.objects.filter(
        credited=True, credited_at__isnull=False, challenge_product__isnull=True,
    ).annotate(confirmed_usd=Coalesce("confirmed_amount_usd", "amount_usd")).filter(
        Exists(valid), ~Exists(postings[1:]), confirmed_usd__gt=0)
    if user_ids is not None:
        luma = luma.filter(user_id__in=user_ids)
        legacy = legacy.filter(user_id__in=user_ids)
    return ((within(luma, "credited_at", start, end), "credit_usd", "Luma"),
            (within(legacy, "credited_at", start, end), "confirmed_usd", "Histórico"))


def payments(qs):
    return qs.annotate(paid_on=Max(
        "payout_attempts__completed_at", filter=Q(payout_attempts__status=PayoutAttempt.STATUS_COMPLETED)
    ))


def unmatched_credits(wallet):
    """Count discrepancies in either direction on explicit staff review only."""
    (luma, _, _), (legacy, _, _) = deposit_sources([wallet.user_id], None)
    credits = Tx.objects.filter(wallet=wallet, tx_type=Tx.TX_DEPOSIT,
                                internal_transfer__isnull=True, deposit__challenge_product__isnull=True)
    linked = luma.filter(wallet_transaction__deposit_id__isnull=False)
    missing = Deposit.objects.filter(user_id=wallet.user_id, credited=True, challenge_product__isnull=True
        ).exclude(pk__in=legacy.values("pk")).exclude(pk__in=linked.values("wallet_transaction__deposit_id"))
    unlinked = LumaQuote.objects.filter(user_id=wallet.user_id, status="CREDITED").exclude(pk__in=luma.values("pk"))
    orphaned = credits.exclude(pk__in=luma.values("wallet_transaction_id")).exclude(deposit_id__in=legacy.values("pk"))
    return missing.count() + unlinked.count() + orphaned.count()


def cash_totals(*, user_id=None, start=None, end=None):
    ids = None if user_id is None else [user_id]
    (luma, _, _), (legacy, _, _) = deposit_sources(ids, end, start)
    credits = Tx.objects.filter(tx_type=Tx.TX_DEPOSIT).filter(
        Q(pk__in=luma.values("wallet_transaction_id")) | Q(deposit_id__in=legacy.values("pk")))
    incoming = credits.aggregate(total=Sum("amount", default=ZERO))["total"]
    paid = Withdrawal.objects.filter(status=Withdrawal.STATUS_COMPLETED)
    if user_id is not None:
        paid = paid.filter(user_id=user_id)
    dated = within(payments(paid).filter(paid_on__isnull=False), "paid_on", start, end)
    outgoing = dated.aggregate(total=Sum("amount_usd", default=ZERO))["total"]
    return incoming, outgoing


def pending_deposits():
    return Deposit.objects.filter(
        credited=False, challenge_product__isnull=True,
        status__in=(Deposit.STATUS_PENDING, Deposit.STATUS_WAITING, Deposit.STATUS_CONFIRMING,
                    Deposit.STATUS_PARTIALLY_PAID, Deposit.STATUS_SENDING, Deposit.STATUS_CONFIRMED,
                    Deposit.STATUS_FINISHED),
    )


def aging_withdrawals(cutoff):
    active = PayoutAttempt.objects.filter(
        withdrawal_request_id=OuterRef("pk"), status__in=[
            PayoutAttempt.STATUS_CREATED, PayoutAttempt.STATUS_SUBMITTED,
            PayoutAttempt.STATUS_PROCESSING, PayoutAttempt.STATUS_UNKNOWN,
        ], updated_at__gt=cutoff)
    completed = PayoutAttempt.objects.filter(
        withdrawal_request_id=OuterRef("pk"), status=PayoutAttempt.STATUS_COMPLETED)
    return Withdrawal.objects.filter(created_at__lte=cutoff).annotate(
        approved_on=Coalesce("second_approved_at", "first_approved_at", "reviewed_at", "created_at")
    ).filter(
        Q(status__in=[Withdrawal.STATUS_PENDING, Withdrawal.STATUS_PROCESSING]) |
        (Q(status=Withdrawal.STATUS_APPROVED) &
         (Exists(completed) | (Q(approved_on__lte=cutoff) & ~Exists(active)))))


def wallet_check(wallet_id):
    """One SQL snapshot, including the first broken running balance."""
    from .models import Wallet
    from django.db.models import DecimalField, Subquery, Window
    ordered = Tx.objects.filter(wallet_id=OuterRef("pk")).order_by()
    total = ordered.values("wallet_id").annotate(v=Sum("amount")).values("v")
    # Window comparison is scoped to this wallet. Keep final balance and movements
    # in one statement even under PostgreSQL READ COMMITTED.
    bad = ordered.annotate(expected=Window(
        Sum("amount"), order_by=[F("created_at").asc(), F("pk").asc()]
    )).exclude(expected=F("balance_after")).order_by("created_at", "pk")
    wallet = Wallet.objects.annotate(
        computed=Coalesce(Subquery(total), ZERO, output_field=DecimalField(max_digits=18, decimal_places=2)),
        broken=Subquery(bad.values("pk")[:1]),
    ).get(pk=wallet_id)
    drift = wallet.computed - wallet.available_balance
    return dict(wallet_id=wallet_id, stored=wallet.available_balance, computed=wallet.computed,
                drift=drift, first_mismatch=wallet.broken, ok=not drift and wallet.broken is None)
