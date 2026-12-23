"""Reserve units and a USD liability when a redemption is priced before settlement."""
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from django.conf import settings
from django.utils import timezone

from . import certification, watermarks
from .settlement import contribution_fees, distribute_cents, dollars, lot_rate


def available_book(pool, movements, receipt):
    """Remove prior fixed claims from the assets and units used to price the remainder."""
    lots = {lot.pk: lot for lot in pool.lots.select_related("fee_version__total_gain_split", "client_fee").order_by("pk")}
    reserved = Decimal("0.00")
    if receipt.get("source") != "provider_sandbox" or receipt.get("account") != pool.execution_account:
        raise ValueError("Los rescates con precio fijado requieren el extracto conciliado de la cuenta.")
    at = datetime.fromisoformat(receipt["as_of"])
    for movement in movements:
        quote = movement.redemption_quote
        if not quote:
            continue
        earlier = quote["receipt"]
        if (earlier["adapter"] != receipt["adapter"] or earlier["account"] != receipt["account"] or
                earlier["period"] != receipt["period"] or at < datetime.fromisoformat(earlier["as_of"]) or
                ((earlier["as_of"] == receipt["as_of"] or earlier["source_reference"] == receipt["source_reference"])
                 and earlier != receipt)):
            raise ValueError("El extracto debe ser coherente con los precios fijados y posterior o igual a ellos.")
        for part in quote["parts"]:
            lot = lots[part["lot"]]
            if lot.wallet_id != movement.wallet_id or lot.units != part["before"]:
                raise ValueError("Las unidades del rescate cambiaron después de fijar su precio.")
            lot.units = str(Fraction(lot.units) - Fraction(part["units"]))
        reserved += Decimal(quote["gross"])
    return lots, reserved


def capture(pool, number, wallet_id, percent, policy):
    certified = certification.read_cutoff(pool, number)
    valuation = certified.valuation
    now = timezone.now()
    max_age = timedelta(seconds=getattr(settings, "PAMM_REQUEST_QUOTE_MAX_AGE_SECONDS", 60))
    if not valuation.reconciled or not now - max_age <= valuation.as_of <= now:
        raise ValueError("Hace falta una valoración actual del proveedor para fijar el precio del rescate.")
    if pool.periods.filter(approved_at__isnull=False, valued_at__gte=valuation.as_of).exists():
        raise ValueError("La valoración debe ser posterior al último cierre firmado.")
    previous = pool.movements.filter(period=number, settled=False, cancelled=False, redemption_quote__isnull=False)
    lots, reserved = available_book(pool, previous, certified.receipt)
    total = sum(Fraction(lot.units) for lot in lots.values())
    assets = valuation.equity - reserved
    if total <= 0 or assets <= 0:
        raise ValueError("El patrimonio disponible no permite fijar el rescate.")
    nav = Fraction(assets) / total
    owned = [lot for lot in lots.values() if lot.wallet_id == wallet_id]
    units = [Fraction(lot.units) * Fraction(percent) / 100 for lot in owned]
    if not sum(units) or (sum(units) == total and not valuation.is_flat):
        raise ValueError("Para fijar el último rescate del fondo hay que cerrar la posición abierta.")
    gross = distribute_cents([n * nav * 100 for n in units])
    shared = watermarks.investor_method(pool)
    previous_nav = watermarks.previous_nav(pool) if shared else 0
    bases = watermarks.fee_bases(owned, units, nav, previous_nav, shared=shared)
    fees = contribution_fees(owned, [base * lot_rate(lot) * 100 if wallet_id != pool.master_id else Fraction()
                             for base, lot in zip(bases, owned)])
    parts = [dict(lot=lot.pk, before=lot.units, units=str(n), gross=str(dollars(g)), fee=str(dollars(f)))
             for lot, n, g, f in zip(owned, units, gross, fees)]
    quote = dict(policy=policy.pk, nav=str(nav), receipt=certified.receipt, parts=parts,
                gross=str(dollars(sum(gross))), fee=str(dollars(sum(fees))), net=str(dollars(sum(gross)-sum(fees))))
    for part, lot, base in zip(parts, owned, bases):
        if lot.fee_snapshot().get("total_gain_split"):
            part["fee_base"] = str(base if wallet_id != pool.master_id else 0)
    if shared:
        quote["hwm_method"] = "investor"
        for part, base in zip(parts, bases):
            part["fee_base"] = str(base if wallet_id != pool.master_id else 0)
    return quote


def settle(calculate, pool, gross, free_cash, movements, receipt):
    fixed = [m for m in movements if m.redemption_quote]
    lots, reserved = available_book(pool, fixed, receipt)
    if reserved > free_cash or reserved > gross:
        raise ValueError("Rescate pendiente: el efectivo libre no cubre los importes fijados y sus comisiones.")
    active = [lot for lot in lots.values() if Fraction(lot.units)]
    report = calculate(pool, gross - reserved, free_cash - reserved, [m for m in movements if not m.redemption_quote],
                       lots=active)
    rows = {row["lot"]: row for row in report["lots"]}
    for movement in fixed:
        quote = movement.redemption_quote
        report["payouts"][str(movement.pk)] = quote["net"]
        for part in quote["parts"]:
            lot = lots[part["lot"]]
            row = rows.get(lot.pk)
            if row is None:
                row = dict(lot=lot.pk, wallet=lot.wallet_id, units="0", high=lot.high_water, opening_high=lot.high_water,
                           redeemed="0.00", fee="0.00", net="0.00")
                row.update(lot.fee_snapshot())
                rows[lot.pk] = row
            net_part = Decimal(part["gross"]) - Decimal(part["fee"])
            if report.get("hwm_method") == "investor" or row.get("total_gain_split"):
                row["fee_base"] = str(Fraction(row.get("fee_base", 0)) + Fraction(part["fee_base"]))
            row["before"] = part["before"]
            row["redeemed"] = str(Decimal(row["redeemed"]) + net_part)
            row["fee"] = str(Decimal(row["fee"]) + Decimal(part["fee"]))
            if "net_by_wallet" not in report:
                row["net"] = str(Decimal(row["net"]) + net_part)
    report["lots"] = [rows[k] for k in sorted(rows)]
    report["gross"], report["free_cash"] = str(gross), str(free_cash)
    report["withdrawals"] = str(Decimal(report["withdrawals"]) + sum(Decimal(m.redemption_quote["net"]) for m in fixed))
    report["fee"] = str(Decimal(report["fee"]) + sum(Decimal(m.redemption_quote["fee"]) for m in fixed))
    return report
