"""Generate a read-only projection of the isolated SQLite rehearsal for the owner."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import re
import sqlite3


TRIAL_ACCOUNTS = {"ensayo-atlas-usd", "ensayo-oro-atlas-4", "prueba-cuatro-tarifas"}


def export(database, account):
    if account not in TRIAL_ACCOUNTS:
        raise ValueError("Cuenta de ensayo desconocida.")
    with closing(sqlite3.connect(database.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        pool = db.execute("SELECT * FROM pamm_wallet_pool WHERE execution_account=?", (account,)).fetchone()
        if pool is None:
            raise ValueError("Falta la cuenta ficticia esperada.")
        users = dict(db.execute("SELECT id,username FROM auth_user"))
        if not all(re.fullmatch(r"(?:inversor-[a-d]|prueba-[a-d]|master|operador|revisor)", n) for n in users.values()):
            raise ValueError("La base contiene usuarios ajenos al ensayo.")
        wallets = {r["id"]: r for r in db.execute("SELECT id,user_id,available_balance FROM simulator_wallet")}
        def alias(wallet):
            return users[wallets[wallet]["user_id"]]
        def rows(query, *params):
            return [dict(r) for r in db.execute(query, params)]
        fund = pool["id"]
        members = {r[0] for r in db.execute("SELECT wallet_id FROM pamm_wallet_pool_members WHERE pool_id=?", (fund,))}
        members.add(pool["master_id"])
        periods = []
        last = {}
        for record in db.execute("SELECT * FROM pamm_wallet_period WHERE pool_id=? ORDER BY number,revision", (fund,)):
            report = json.loads(record["statement"])
            gold = json.loads(record["fictitious_execution"]).get("gold_position") or {}
            if record["approved_at"]:
                last = report
            periods.append(dict(number=record["number"], revision=record["revision"],
                                status="Firmado" if record["approved_at"] else ("Retirado" if record["withdrawn_at"] else "Preparado"),
                                operator=users[record["prepared_by_id"]], reviewer=users.get(record["approved_by_id"], "—"),
                                time=record["approved_at"] or record["prepared_at"], gross=report["gross"],
                                deposits=report["deposits"], redemptions=report["withdrawals"],
                                master=report.get("master_fee",report["fee"]), broker=report.get("broker_fee","0"),
                                equity=report["equity"], free=report["free_cash"], provisional=report.get("provisional","0"),
                                ounces=gold.get("ounces"), mark=gold.get("mark")))
        strategy = (pool["strategy_key"] if "strategy_key" in pool.keys() else "") or "atlas"
        rates = []
        if "simulator_pammsuccessfee" in tables:
            rates = rows("SELECT id,strategy,percent,published_at FROM simulator_pammsuccessfee ORDER BY id DESC")
        rate_by_id = {r["id"]:r["percent"] for r in rates}
        public_rates = [{"strategy": title, "rate":next((r["percent"] for r in rates if r["strategy"]==key),20)}
                        for key,title in (("atlas","Atlas FX"),("oro","Oro Swing"),("cripto","Cripto Tendencia"))]
        contracts = rows("SELECT share_percent,from_period,recorded_at FROM pamm_wallet_mastercontract WHERE pool_id=? AND master_id=? ORDER BY from_period DESC,id DESC", fund,pool["master_id"]) if "pamm_wallet_mastercontract" in tables else []
        policy = rows("SELECT enabled,sides,funding,fixed_rate,effective_from FROM pamm_wallet_ibvolumepolicy WHERE pool_id=? AND replaced_by_id IS NULL ORDER BY effective_from DESC",fund) if "pamm_wallet_ibvolumepolicy" in tables else []
        personal_rates = dict(db.execute("SELECT id,percent FROM pamm_wallet_clientfeerule")) if "pamm_wallet_clientfeerule" in tables else {}
        movements = []
        for r in db.execute("SELECT * FROM pamm_wallet_movement WHERE pool_id=? ORDER BY id DESC",(fund,)):
            if "client_fee_id" in r.keys() and r["client_fee_id"]:
                rate = personal_rates[r["client_fee_id"]]
            else:
                rate = rate_by_id.get(r["fee_version_id"],20) if "fee_version_id" in r.keys() else 20
            movements.append(dict(period=r["period"], user=alias(r["wallet_id"]), kind=r["kind"], value=r["value"],
                                  rate=rate if r["kind"]=="aporte" else None,
                                  status="Cancelado" if r["cancelled"] else ("Liquidado" if r["settled"] else "Pendiente")))
        balances = []
        ledger = []
        deposits, withdrawals = [], []
        nav = Fraction(last.get("nav","0"))
        for wid in sorted(members, key=alias):
            w = wallets[wid]
            units = sum((Fraction(r[0]) for r in db.execute("SELECT units FROM pamm_wallet_lot WHERE wallet_id=? AND pool_id=?", (wid,fund))), Fraction())
            value = units * nav
            net = last.get("net_by_wallet",{}).get(str(wid))
            balances.append(dict(user=alias(wid), available=w["available_balance"], investment=net if net is not None else str((Decimal(value.numerator)/Decimal(value.denominator)).quantize(Decimal(".01")))))
            for tx in rows("SELECT id,created_at,tx_type,amount,balance_after FROM simulator_wallettransaction WHERE wallet_id=?",wid):
                ledger.append(dict(user=alias(wid), **tx))
            for row in rows("SELECT d.id,d.created_at,d.status,d.amount_usd FROM simulator_deposit d JOIN pamm_wallet_trialpayment t ON t.deposit_id=d.id WHERE d.user_id=?",w["user_id"]):
                deposits.append(dict(user=alias(wid), **row))
            for row in rows("SELECT d.id,d.created_at,d.status,d.amount_usd,d.fee_amount,d.net_amount FROM simulator_withdrawalrequest d JOIN pamm_wallet_trialpayment t ON t.withdrawal_id=d.id WHERE d.user_id=?",w["user_id"]):
                withdrawals.append(dict(user=alias(wid), **row))
        orders = rows("SELECT period,side,initial_fill,filled,scenario FROM pamm_wallet_trialvenueorder WHERE pool_id=? ORDER BY id DESC",fund)
        instructions = rows("SELECT period,symbol,side,quantity,filled,status FROM pamm_wallet_masterinstruction WHERE pool_id=? ORDER BY period DESC",fund) if "pamm_wallet_masterinstruction" in tables else []
        return dict(version=1, captured=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    fund=pool["name"], account=account, strategy=strategy, equity=pool["equity"], next_period=pool["next_period"],
                    balances=balances, periods=list(reversed(periods)), movements=movements, ledger=sorted(ledger,key=lambda r:r["id"],reverse=True),
                    deposits=deposits,withdrawals=withdrawals,orders=orders,instructions=instructions,rates=public_rates,contracts=contracts,ib_policies=policy)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database",type=Path)
    parser.add_argument("account",choices=sorted(TRIAL_ACCOUNTS))
    args = parser.parse_args()
    print(json.dumps(export(args.database,args.account),ensure_ascii=False,allow_nan=False))
