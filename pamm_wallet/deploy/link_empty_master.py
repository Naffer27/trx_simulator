"""Attach the isolated ECN master to an existing PAMM that has never held capital.

Run with the rehearsal Python environment. Supply the deployed rehearsal app,
its SQLite file, the approved offer UUID and its pool ID. The default is read-only.
"""
import argparse
import json
import os
import sys
from decimal import Decimal
from pathlib import Path
from uuid import UUID


def configure(app, database):
    base = (Path.home() / ".local/state/money-pamm-ensayos").resolve(strict=True)
    app = app.resolve(strict=True)
    database = database.resolve(strict=True)
    if not (database.is_file() and database.name == "pamm.sqlite3"
            and app.is_relative_to(base) and database.is_relative_to(base)):
        raise ValueError("Se requiere la aplicación y la base SQLite del ensayo PAMM.")
    sys.path.insert(0, str(app))
    os.environ["DJANGO_SETTINGS_MODULE"] = "pamm_wallet.settings"
    from django.conf import settings
    if settings.DATABASES["default"]["ENGINE"] != "django.db.backends.sqlite3":
        raise ValueError("El ensayo necesita SQLite.")
    settings.PAMM_LOCAL_DATABASE_DIR = database.parent
    settings.DATABASES["default"]["NAME"] = str(database)
    import django
    django.setup()


def financial_state(pool):
    from pamm_wallet.account_detail import snapshot
    report = snapshot(pool)
    fields = ("balance", "equity", "positions", "operations", "closes", "investors", "pending")
    return {key: report[key] for key in fields}


def check_product(account, offer):
    from pamm_wallet.native_demo import execution_symbols
    if (account is None or account.user_id != offer.owner_id
            or account.account_type != "ECN" or account.product_code_snapshot != "real-ecn"
            or account.leverage != 500 or account.currency != "USD"
            or account.allowed_symbols_snapshot != execution_symbols(account.account_product, offer)):
        raise ValueError("La cuenta no coincide con el titular, producto o instrumentos de la oferta.")


def run(reference, pool_id, apply):
    from django.db import transaction
    from django.conf import settings
    from pamm_wallet import native_demo, services
    from pamm_wallet.models import FundOffer
    from simulator.models import AuditLog

    services.local_only()
    with transaction.atomic():
        offer = FundOffer.objects.select_for_update().get(pk=reference, pool_id=pool_id, status="open")
        pool = services.locked_pool(pool_id)
        if (pool.retired_at or offer.owner_id != pool.master.user_id
                or pool.execution_account != "demo-" + reference.hex
                or settings.PAMM_NATIVE_MASTER_PRODUCT != "real-ecn"):
            raise ValueError("La oferta no corresponde a una cuenta maestra activa del ensayo ECN.")
        before = financial_state(pool)
        account = pool.trading_account
        if account:
            check_product(account, offer)
        else:
            services.require_open(pool, pool.next_period)
            if (pool.equity or before["balance"] != 0 or before["equity"] != 0
                    or before["positions"] or before["operations"] or before["pending"]
                    or pool.movements.exists() or pool.instructions.exists() or pool.lots.exists()
                    or any(row["active"] or row["balance"] or row["equity"] for row in before["investors"])):
                raise ValueError("El fondo tiene actividad financiera y necesita una migración de sus movimientos.")
            if apply:
                account = native_demo.provision(pool, offer)
                check_product(account, offer)
                if account.balance != 0 or account.equity != 0 or account.ledger.exists():
                    raise ValueError("La cuenta nueva debe empezar con saldo y patrimonio cero.")
                pool.refresh_from_db()
                if financial_state(pool) != before:
                    raise ValueError("La conciliación del fondo cambió. Se revierte la vinculación.")
                AuditLog.objects.create(
                    event_type="pamm.master.ecn_activated", account=account,
                    action="Vincular un fondo de pruebas sin movimientos a MB Charts ECN",
                    detail={"offer": str(reference), "pool": pool_id, "opening_balance": "0.00",
                            "leverage": account.leverage, "lp": False},
                )
        investor_equity = sum((row["equity"] for row in before["investors"]
                               if row["equity"] is not None), Decimal("0.00"))
        if investor_equity != before["equity"]:
            raise ValueError("El patrimonio no coincide con la suma de los inversionistas.")
        return {
            "fund": pool.name, "offer": str(reference), "pool": pool_id,
            "account": account.pk if account else None,
            "symbols": offer.terms["symbols"], "balance": before["balance"],
            "equity": before["equity"], "investor_equity": investor_equity,
            "positions": len(before["positions"]), "operations": len(before["operations"]),
            "closes": len(before["closes"]),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, type=Path)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--offer", required=True, type=UUID)
    parser.add_argument("--pool", required=True, type=int)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    configure(args.app, args.database)
    print(json.dumps(run(args.offer, args.pool, args.apply), default=str))
