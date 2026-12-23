from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import transaction
from simulator.models import OpsAdminProfile, OwnerRoot, WalletTransaction
from simulator.wallet_ledger import credit_wallet, get_or_create_wallet
from .control.ledger import reconcile_wallet
from . import services
from .models import Pool
from .venue_rehearsal import rehearse


@transaction.atomic
def seed(passwords):
    services.local_only()
    users = {}
    for name, password in passwords.items():
        users[name] = get_user_model().objects.create_user(
            username=name, password=password, is_staff=name in ("operador", "revisor"))
    OwnerRoot.objects.create(user=users["revisor"], established_by="ensayo local")
    OpsAdminProfile.objects.create(user=users["operador"], assigned_by=users["revisor"])
    wallets = {name: get_or_create_wallet(user)[0] for name, user in users.items()}
    credit_wallet(wallets["inversor-c"].pk, 2000, WalletTransaction.TX_CORRECTION, note="Saldo ficticio para nuevos aportes")
    pool = Pool.objects.create(name="Atlas FX", strategy_key="atlas", execution_account="ensayo-atlas-usd", master=wallets["master"])
    pool.members.add(*(wallets[name] for name in ("inversor-a", "inversor-b", "inversor-c", "master")))
    for name, value in (("inversor-a", 10000), ("inversor-b", 5000), ("master", 1000)):
        credit_wallet(wallets[name].pk, value, WalletTransaction.TX_CORRECTION, note="Saldo ficticio inicial")
        services.request_movement(pool.pk, users[name], 1, "aporte", value, uuid4())
    services.prepare(pool.pk, users["operador"], 1, 0, 0)
    services.approve(pool.pk, users["revisor"], 1)
    pool.refresh_from_db()
    return pool, users


def example_close(pool, users, scenario="partial"):
    pool.refresh_from_db()
    period = pool.next_period
    result = rehearse(pool.execution_account, period, pool.equity, scenario)
    if result.valuation is None:
        raise RuntimeError(result.reason)
    services.prepare_valuation(pool.pk, users["operador"], period, result.valuation)
    return services.approve(pool.pk, users["revisor"], period)


def verify(pool, users):
    if pool.equity != 16000:
        raise RuntimeError("El fondo de apertura no cuadra.")
    closed = example_close(pool, users)
    services.approve(pool.pk, users["revisor"], 2)
    totals = closed.statement
    if Decimal(totals["fee"]) != 300 or Decimal(totals["equity"]) != 17300:
        raise RuntimeError("El cierre no cuadra.")
    services.request_movement(pool.pk, users["inversor-a"], 3, "rescate", 100, uuid4())
    example_close(pool, users, "flat")
    pool.refresh_from_db()
    for name, balance in (("inversor-a", 10800), ("inversor-b", 0), ("master", 300)):
        wallet = get_or_create_wallet(users[name])[0]
        if wallet.available_balance != balance or not reconcile_wallet(wallet.pk)["ok"]:
            raise RuntimeError("Diferencia en la billetera de "+name)
    if pool.equity != 6500:
        raise RuntimeError("El rescate no cuadra.")
    print("Aportes $16.000. Cierre bruto $17.600 = fondo $17.300 + billetera del master $300.")
    print("Reintento del cierre verificado. Rescate $10.800. Fondo restante $6.500. Billeteras conciliadas.")
