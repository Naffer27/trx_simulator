"""Dashboard "Balance total real" (read-only).

Sums what is really the trader's money: the wallet's available balance plus
the balance of their REAL trading accounts. DEMO, CHALLENGE and FUNDED
accounts hold virtual capital, so they never add to the total. Only reads
values already loaded by the view: no queries that write, no engine, no
ledger access.
"""
from decimal import Decimal

ZERO = Decimal("0")
REAL_TYPES = frozenset({"RETAIL", "ECN", "STANDARD", "CRYPTO"})


def build_real_balance(wallet_available, accounts):
    """Total real balance and its breakdown.

    wallet_available: Wallet.available_balance (Decimal or None).
    accounts: iterable of TradingAccount (any status, any type).
    """
    wallet = wallet_available if wallet_available is not None else ZERO
    real, virtual = [], 0
    for acc in accounts:
        if acc.account_type in REAL_TYPES:
            real.append({"id": acc.id, "type": acc.account_type,
                         "balance": acc.balance if acc.balance is not None else ZERO})
        else:
            virtual += 1
    accounts_total = sum((r["balance"] for r in real), ZERO)
    return {
        "total": wallet + accounts_total,
        "wallet": wallet,
        "accounts_total": accounts_total,
        "real_accounts": real,
        "virtual_count": virtual,
    }


def group_accounts(accounts):
    """Split accounts into real ones and the rest (demo / challenge / funded).

    Returns {"real": [...], "other": [...], "other_label": "Demo" | "Demo y challenge"}.
    The label is "Demo" when every non-real account is a DEMO one.
    """
    real, other = [], []
    for acc in accounts:
        (real if acc.account_type in REAL_TYPES else other).append(acc)
    only_demo = all(a.account_type == "DEMO" for a in other)
    return {"real": real, "other": other,
            "other_label": "Demo" if only_demo else "Demo y challenge"}
