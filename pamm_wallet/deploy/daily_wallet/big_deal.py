"""Enable the daily payout for the named isolated ECN fund, or inspect its state."""
import json
import os
import sys
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

REF = "b321f444-7b4d-4ee7-a354-fec35067f5f2"
NY = ZoneInfo("America/New_York")


def inspect_or_enable(mode):
    from decimal import Decimal
    from django.db import transaction
    from django.db.models import Sum
    from django.utils import timezone
    from pamm_wallet import services, weekly_calendar
    from pamm_wallet.models import FundOffer
    from pamm_wallet.settlement import current_contract

    services.local_only()
    with transaction.atomic():
        pool = services.locked_pool(FundOffer.objects.get(pk=REF, status="open").pool_id)
        offer = FundOffer.objects.select_for_update().get(pk=REF, pool=pool)
        account = pool.trading_account
        if pool.name != "Big deal" or not account or account.user_id != pool.master.user_id or account.account_type != "ECN":
            raise ValueError("La oferta y la cuenta maestra ECN no coinciden.")
        rule = weekly_calendar.rule_for(weekly_calendar.rules_for(pool), pool.next_period)
        if (rule.zone_name, rule.local_time, rule.interval_days) != (NY.key, time(17), 1):
            raise ValueError("El calendario del fondo no coincide con el ensayado.")
        cutoff = weekly_calendar.cutoff([rule], pool.next_period)
        contract = current_contract(pool, pool.next_period)
        if not contract or contract.share_percent != offer.trader_share:
            raise ValueError("El contrato y el reparto de la oferta no coinciden.")
        signed = pool.periods.filter(approved_at__isnull=False).order_by("-number").first()
        if not signed or signed.number != pool.next_period - 1 or pool.periods.filter(number=pool.next_period).exists():
            raise ValueError("Se esperaba un único período abierto después del último firmado.")
        total = account.ledger.aggregate(total=Sum("amount"))["total"] or Decimal(0)
        if (account.initial_balance + total).quantize(Decimal(".01")) != account.balance:
            raise ValueError("El saldo ECN no concilia con sus asientos.")
        if offer.terms.get("profit_mode") != "wallet" and mode in ("enable", "rehearse"):
            if cutoff <= timezone.now():
                raise ValueError("El corte ya venció; verificar primero el cierre pendiente.")
            if account.positions.filter(opened_at__lt=signed.valued_at).exists():
                raise ValueError("Hace falta conciliar la exposición que viene del último cierre firmado.")
            if any(not (p or {}).get("lot_id") for p in pool.movements.filter(
                    kind="aporte", period=pool.next_period, settled=True, cancelled=False).values_list("participation", flat=True)):
                raise ValueError("Hace falta identificar el lote de un aporte anterior en el período actual.")
            offer.terms = {**offer.terms, "profit_mode": "wallet", "wallet_profit_from_period": pool.next_period}
            offer.version += 1
            offer.save(update_fields=["terms", "version", "changed"])
        return dict(fondo=pool.name, oferta=str(offer.pk), cuenta=account.pk, periodo=pool.next_period,
                    modo=offer.terms.get("profit_mode", "reinvest"), desde=offer.terms.get("wallet_profit_from_period"),
                    corte=cutoff.astimezone(NY).isoformat(), zona=NY.key, ultimo_firmado=signed.number,
                    contrato=contract.pk, porcentaje_trader=str(contract.share_percent),
                    saldo_ecn=str(account.balance), posiciones=account.positions.count())


def rehearse_cut(state):
    # Only the separately copied database can run a future clock or simulate trades.
    from datetime import datetime
    from decimal import Decimal
    from unittest.mock import patch
    from pamm_wallet import daily_offers
    from pamm_wallet.models import FundOffer
    from simulator.models import WalletTransaction, BrokerLedger
    from simulator.wallet_ledger import reconcile_wallet

    pool = FundOffer.objects.get(pk=REF).pool
    cutoff = datetime.fromisoformat(state["corte"])
    with patch("django.utils.timezone.now", return_value=cutoff):
        if not daily_offers.close_one(pool.pk, now=cutoff):
            raise RuntimeError("El primer cierre no se ejecutó en la copia.")
        period = pool.periods.get(number=state["periodo"], approved_at__isnull=False)
        book = period.statement
        before = (WalletTransaction.objects.count(), BrokerLedger.objects.count())
        if daily_offers.close_one(pool.pk, now=cutoff) or before != (WalletTransaction.objects.count(), BrokerLedger.objects.count()):
            raise RuntimeError("El reintento duplicó un asiento.")
        for wallet_id in {pool.master_id, *(lot["wallet"] for lot in book["lots"])}:
            if not reconcile_wallet(wallet_id)["ok"]:
                raise RuntimeError("La Wallet no concilia.")
        profit = sum(map(Decimal, book["wallet_profits"].values()), Decimal("0"))
        if profit != Decimal(book["wallet_profit_total"]):
            raise RuntimeError("Los abonos no cuadran.")
        return dict(cierre_en_copia=period.number, beneficio_clientes=str(profit), comision=book["fee"],
                    trader=book["master_fee"], broker=book["broker_fee"], reintento="sin duplicados")


def main():
    mode, app, database = sys.argv[1:]
    if mode not in ("inspect", "enable", "rehearse"):
        raise ValueError("Acción desconocida")
    app, database = Path(app).resolve(strict=True), Path(database).resolve(strict=True)
    stage = Path.cwd().resolve()
    if mode == "rehearse" and (database != stage/"trial"/"pamm.sqlite3" or app != stage/"trial"/"app"):
        raise RuntimeError("El ensayo necesita su copia privada.")
    if mode != "rehearse" and database != app.parent/"estado"/"estado-reparto"/"pamm.sqlite3":
        raise RuntimeError("Se requiere la base aislada del servicio de ofertas.")
    def isolated(event, args):
        if event in ("socket.connect", "socket.sendto", "socket.getaddrinfo"):
            raise RuntimeError("La activación de la modalidad usa únicamente SQLite local.")
    sys.addaudithook(isolated)
    sys.path.insert(0, str(app))
    os.environ["DJANGO_SETTINGS_MODULE"] = "pamm_wallet.settings"
    from django.conf import settings
    settings.PAMM_LOCAL_DATABASE_DIR = database.parent
    settings.DATABASES["default"]["NAME"] = str(database)
    import django
    django.setup()
    state = inspect_or_enable(mode)
    if mode == "rehearse":
        state.update(rehearse_cut(state))
    print(json.dumps(state, ensure_ascii=False))

if __name__ == "__main__":
    main()
