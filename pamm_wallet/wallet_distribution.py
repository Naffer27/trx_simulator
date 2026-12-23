"""Optional end-of-day cash settlement for the isolated PAMM ledger."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_EVEN
from fractions import Fraction

from simulator.models import WalletTransaction
from simulator.wallet_ledger import credit_wallet

from . import settlement, watermarks


def check_native_cash(account):
    """Compare exact stored decimals and the signed USD-cent cash used for payouts."""
    from django.db.models import CharField
    from django.db.models.functions import Cast

    text = CharField()
    initial, balance = type(account).objects.filter(pk=account.pk).values_list(
        Cast("initial_balance", text), Cast("balance", text)).get()
    booked = Decimal(initial or "0")
    last = booked
    for amount, after in account.ledger.order_by("pk").values_list(
            Cast("amount", text), Cast("balance_after", text)).iterator():
        booked += Decimal(amount)
        last = Decimal(after)
    stored = Decimal(balance)
    cent = Decimal("0.01")
    residual = booked - stored
    if (booked.quantize(cent, rounding=ROUND_HALF_EVEN) != account.balance
            or stored.quantize(cent, rounding=ROUND_HALF_EVEN) != account.balance
            or abs(residual) >= cent or last != stored):
        raise ValueError("El saldo ECN difiere de su libro.")
    return {"booked": str(booked), "stored": str(stored), "usd": str(account.balance),
            "subcent_difference": str(residual)}


def open_by_lot(pool, previous, positions, cutoff):
    """Keep prior earned marks and assign only new price changes to today's participants."""
    from types import SimpleNamespace
    from .account_detail import split
    from .participation import Ownership

    per_position = {}
    total = defaultdict(Decimal)
    if not positions:
        return per_position, total
    history = previous.fictitious_execution.get("open_lots", {}) if previous else {}
    ownership = Ownership(pool, [], by_lot=True)
    for pk, opened, mark in positions:
        carried = {int(lot): Decimal(amount) for lot, amount in history.get(str(pk), {}).items()}
        if previous and opened < previous.valued_at and str(pk) not in history:
            raise ValueError("Falta el detalle de la posición en el cierre anterior.")
        start = max(opened, previous.valued_at) if previous else opened
        source = SimpleNamespace(pk=pk, ticket=SimpleNamespace(period=pool.next_period), executed_at=start)
        end = (pool.next_period, cutoff.timestamp() + 0.000001)
        parts = ownership.parts(source, end, mark, split, opening_value=sum(carried.values()))
        if parts is None:
            raise ValueError("Falta la valoración por aporte de una posición abierta.")
        for lot, amount in carried.items():
            parts[lot] = parts.get(lot, Decimal(0)) + amount
        if sum(parts.values()) != mark:
            raise ValueError("La posición abierta no cuadra con su reparto.")
        for lot, amount in parts.items():
            total[lot] += amount
        per_position[pk] = parts
    return per_position, total


def carry_open(per_position, report, movements):
    """Transfer the open exposure left by redemptions to the units that remain."""
    from .account_detail import split
    exits = {m.wallet_id: Fraction(m.value) / 100 for m in movements if m.kind == "rescate"}
    rows = {r["lot"]: r for r in report["lots"]}
    weights = {lot: Fraction(r["units"]) for lot, r in rows.items() if Fraction(r["units"]) > 0}
    if per_position and not weights:
        raise ValueError("La posición abierta requiere participaciones que respalden su exposición.")
    result = {}
    for pk, parts in per_position.items():
        carry = {}
        for lot, amount in parts.items():
            if lot in weights:
                remaining = 1 - exits.get(rows[lot]["wallet"], 0)
                kept = settlement.distribute_cents([abs(Fraction(amount)) * remaining * 100])[0]
                carry[lot] = settlement.dollars(kept) * (-1 if amount < 0 else 1)
        transferred = sum(parts.values()) - sum(carry.values())
        for lot, value in split(transferred, weights).items():
            carry[lot] = carry.get(lot, Decimal(0)) + value
        result[str(pk)] = {str(lot): str(value) for lot, value in carry.items()}
    return result


def realized_bases(stakes, lots, nav, floating):
    """Remove open P&L earned by each vintage before netting one investor's day."""
    by_wallet = defaultdict(list)
    excess = []
    marked = settlement.distribute_cents([stake.units * nav * 100 for stake in stakes])
    for index, (stake, lot) in enumerate(zip(stakes, lots)):
        by_wallet[lot.wallet_id].append(index)
        excess.append(Fraction(marked[index], 100) - stake.units * stake.high_water - Fraction(floating.get(lot.pk, 0)))
    bases = [Fraction()] * len(lots)
    for indexes in by_wallet.values():
        profit = sum(excess[i] for i in indexes)
        if profit <= 0:
            continue
        positives = sum(max(0, excess[i]) for i in indexes)
        for i in indexes:
            bases[i] = profit * max(0, excess[i]) / positives
    return bases


def daily_statement(pool, number, equity, free_cash, movements, floating):
    if any(m.redemption_quote for m in movements):
        raise ValueError("La oferta con abono diario requiere un rescate valorado al cierre.")
    report = settlement.statement(pool, equity, free_cash, movements, floating_by_lot=floating)
    exits = {m.wallet_id: Fraction(m.value) / 100 for m in movements if m.kind == "rescate"}
    nav = Fraction(report["nav"])
    by_wallet = defaultdict(list)
    for row in report["lots"]:
        by_wallet[row["wallet"]].append(row)
    payments = {}
    for wallet, rows in by_wallet.items():
        retained = 1 - exits.get(wallet, 0)
        # A redemption may already have paid the last fractional cent. Only
        # distribute whole cents above the remaining capital and its open P&L.
        surpluses = [
            Fraction(row["net"]) - Fraction(row["redeemed"]) -
            retained * (Fraction(row["before"]) * Fraction(row["opening_high"]) +
                        Fraction(floating.get(row["lot"], 0))) for row in rows]
        pay_cents = max(0, (sum(surpluses) * 100) // 1)
        weights = [max(0, gain) for gain in surpluses]
        weight = sum(weights)
        amounts = settlement.distribute_cents([pay_cents * w / weight for w in weights]) if weight else [0] * len(rows)
        if sum(amounts) != pay_cents:
            raise ValueError("El reparto por aporte no cuadra con la ganancia del cliente.")
        for row, cents in zip(rows, amounts):
            cash = settlement.dollars(cents)
            remaining = Fraction(row["units"]) * nav - Fraction(cash)
            if remaining < 0:
                raise ValueError("La participación disponible no cubre el abono.")
            units = remaining / nav if nav else Fraction()
            basis = Fraction(row["before"]) * Fraction(row["opening_high"]) * retained
            row.update(units=str(units), high=str(basis / units if units else 0), wallet_profit=str(cash))
        if pay_cents:
            payments[str(wallet)] = str(settlement.dollars(pay_cents))
    total = sum(map(Decimal, payments.values()), Decimal("0.00"))
    if Decimal(report["fee"]) + Decimal(report["withdrawals"]) + total > free_cash:
        raise ValueError("El efectivo libre no cubre los rescates, las comisiones y las ganancias a abonar.")
    report.update(wallet_profits=payments, wallet_profit_total=str(total),
                  equity=str(Decimal(report["equity"]) - total))
    watermarks.investor_receipts(pool, report)
    return settlement.split_commission(report, pool, number)


def credit_distribution(pool, period, report, actor):
    from django.db import connection
    from .services import local_only

    local_only()
    if not connection.in_atomic_block or period.pool_id != pool.pk or period.approved_at:
        raise ValueError("Se requiere un cierre de ensayo en curso.")
    note = f"Ganancia PAMM · fondo {pool.pk} · cierre {period.pk}"
    if "profit_entries" in report or WalletTransaction.objects.filter(note=note).exists():
        raise ValueError("El reparto de este cierre ya tiene movimientos.")
    entries = {}
    for wallet, cash in report["wallet_profits"].items():
        entry = credit_wallet(int(wallet), Decimal(cash), WalletTransaction.TX_TRANSFER_IN,
                              note=note, initiated_by=actor)
        entries[wallet] = entry.pk
    report["profit_reference"] = note
    report["profit_entries"] = entries
