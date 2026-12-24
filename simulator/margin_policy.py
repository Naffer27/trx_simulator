"""B-Book margin and loss protection. Only DEMO is enabled by default."""
from decimal import Decimal, ROUND_HALF_EVEN
from math import isfinite

CENT = Decimal("0.01")


# Server policy only. No setting is enabled by this release. Do not infer
# eligibility from wallet access, the current user or a client-supplied field.
_ELIGIBLE = frozenset({"RETAIL", "ECN", "STANDARD", "CRYPTO"})


def enabled(account_type):
    if account_type == "DEMO":
        return True
    if not isinstance(account_type, str) or account_type not in _ELIGIBLE:
        return False
    from django.conf import settings
    products = getattr(settings, "BBOOK_PROTECTED_PRODUCTS", frozenset())
    # Fail closed on configuration errors, including strings and wildcards.
    return (isinstance(products, frozenset) and products <= _ELIGIBLE
            and account_type in products)


def settlement_key(pnl, fee, position_id):
    """Settle net credits before losses so the zero floor cannot create money."""
    return (cents(fee) - cents(pnl), position_id)


def threshold(snapshot):
    return 50.0 if snapshot is None else float(snapshot)


def below(equity, used, limit):
    """Strict boundary, using account statement precision on both execution paths."""
    if used <= 0 or not all(isfinite(x) for x in (equity, used, limit)):
        return False
    return Decimal(str(equity)) * 100 < Decimal(str(used)) * Decimal(str(limit))


def valid_quote(bid, ask):
    return bid is not None and ask is not None and isfinite(bid) and isfinite(ask) and 0 < bid <= ask


def cents(value):
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_EVEN)


def protect(account, trade, unprotected):
    """Book the shortfall after PnL and fees, under the caller's two row locks.

    No cash movement. The provisional journal balance may be negative, but the
    persisted trading balance is floored at zero in the same transaction.
    """
    from django.db import transaction
    from .models import LedgerEntry, BrokerLedger

    if (not enabled(account.account_type) or account.pk != trade.account_id
            or not transaction.get_connection().in_atomic_block):
        raise ValueError("Invalid protected settlement scope")
    shortfall = -cents(unprotected)
    if shortfall <= 0:
        return
    meta = dict(reason="negative_balance_guard", trade_id=trade.pk,
                account_type=account.account_type, shortfall=float(shortfall),
                original_computed_balance=float(unprotected),
                realized_pnl=float(trade.profit_loss))
    adjustment = LedgerEntry.objects.create(
        account=account, event_type=LedgerEntry.EV_ADJUST, amount=shortfall,
        balance_after=Decimal("0.00"), meta=meta,
    )
    BrokerLedger.objects.create(
        revenue_type=BrokerLedger.REV_ADJUSTMENT, amount=-shortfall,
        source_account=account, source_trade=trade, source_ledger=adjustment,
        symbol=trade.symbol, economic_date=trade.closed_at.date(), meta=meta,
    )
