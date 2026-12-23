"""SQLite SUM may leave a binary residue on an otherwise exact trial wallet."""
from decimal import Decimal

from django.db import connection
from django.db.models import CharField
from django.db.models.functions import Cast
from simulator.models import Wallet, WalletTransaction
from simulator.wallet_ledger import reconcile_wallet as reconcile_core


def reconcile_wallet(wallet_id):
    if connection.vendor != "sqlite":
        return reconcile_core(wallet_id)
    # Read decimal text before aggregating. Reject fractions of a cent rather than
    # tolerating or rounding away real differences. Only the isolated trial uses this.
    values = WalletTransaction.objects.filter(wallet_id=wallet_id).values_list(
        Cast("amount", CharField()), flat=True)
    stored = Decimal(Wallet.objects.values_list(Cast("available_balance", CharField()), flat=True).get(pk=wallet_id))
    computed = Decimal('0.00')
    valid = stored == stored.quantize(Decimal('.01'))
    for value in values.iterator():
        amount = Decimal(value)
        valid &= amount == amount.quantize(Decimal('.01'))
        computed += amount
    return dict(wallet_id=wallet_id, stored=stored, computed=computed,
                drift=computed - stored, ok=valid and computed == stored)
