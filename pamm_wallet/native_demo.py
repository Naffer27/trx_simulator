"""Trial-only provisioning of a standard MB Charts account in the isolated account database."""
from decimal import Decimal
from django.conf import settings
from django.db import transaction
from django.db.models import F
from simulator.commercial_pricing import commercial_pricing_fields_from_account_product
from simulator.models import AccountProduct, LedgerEntry, TradingAccount
from . import services


def execution_symbols(product, offer):
    if product.code != "real-ecn":
        return offer.terms["symbols"]
    if product.allowed_symbols:
        return product.allowed_symbols
    # A fresh rehearsal may not yet have stored its ECN catalogue. The reader
    # lists all enabled instruments even when quotes are stale or markets closed.
    from . import master_market
    symbols = sorted({row["name"] for row in master_market.read("/quotes")})
    if not symbols:
        raise ValueError("El catálogo de instrumentos ECN no está disponible.")
    return symbols


@transaction.atomic
def provision(pool, offer):
    services.local_only()
    code = getattr(settings, "PAMM_NATIVE_MASTER_PRODUCT", None)
    if not code:
        return None
    locked = services.locked_pool(pool.pk)
    if locked.trading_account_id:
        return locked.trading_account
    product = AccountProduct.objects.get(code=code, is_active=True)
    if product.family not in ("REAL", "DEMO"):
        raise ValueError("Producto de cuenta inválido.")
    master = TradingAccount.objects.create(
        user=offer.owner, account_type=product.product_type, initial_balance=Decimal(0),
        account_product=product, product_code_snapshot=product.code, product_name_snapshot=product.name,
        leverage=product.max_leverage, leverage_snapshot=product.max_leverage,
        commercial_profile_snapshot=commercial_pricing_fields_from_account_product(product),
        spread_pips_snapshot=product.typical_spread_pips, commission_per_lot_snapshot=product.commission_per_lot,
        max_lot_size_snapshot=product.max_lot_size, margin_call_level_snapshot=product.margin_call_level,
        stopout_level_snapshot=product.stopout_level, allowed_symbols_snapshot=execution_symbols(product, offer),
        max_margin_per_trade_pct_snapshot=product.max_margin_per_trade_pct,
        max_total_margin_pct_snapshot=product.max_total_margin_pct)
    locked.trading_account = master
    locked.save(update_fields=["trading_account"])
    pool.trading_account = master
    return master


def post_deposit(pool, movement):
    # The original, locked Movement is the idempotency key. This call shares
    # its transaction with the wallet debit and the issuance of units.
    services.local_only()
    account = TradingAccount.objects.select_for_update().get(pk=pool.trading_account_id,
                 user_id=pool.master.user_id, account_type=F("account_product__product_type"), currency="USD")
    account.balance += movement.value
    account.equity += movement.value
    account.peak_balance = max(account.balance, account.peak_balance)
    account.save(update_fields=["balance","equity","peak_balance"])
    LedgerEntry.objects.create(account=account, event_type=LedgerEntry.EV_DEPOSIT,
        amount=movement.value, balance_after=account.balance,
        meta={"source":"pamm_subscription", "movement":movement.pk, "pool":pool.pk})
