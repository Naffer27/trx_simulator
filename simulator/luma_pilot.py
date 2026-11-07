"""Fail-closed scope for the owner's internal Lumayra trial."""
import os
from decimal import Decimal, InvalidOperation

def allowed(user):
    ids={x.strip() for x in os.getenv('LUMA_PILOT_USER_IDS','').split(',') if x.strip()}
    return bool(user.is_authenticated and user.is_active and str(user.pk) in ids)

def amount_allowed(value):
    try:
        amount=Decimal(str(value));limit=Decimal(os.getenv('LUMA_PILOT_MAX_USDT','0'))
        return amount.is_finite() and limit.is_finite() and 0<amount<=limit
    except (InvalidOperation,TypeError,ValueError):
        return False


def deposit_allowed(user):
    """Deposits are open to active customers; withdrawals retain pilot scope."""
    return bool(user.is_authenticated and user.is_active)
