"""Price the frozen book, before new subscriptions, in exact units and whole USD cents."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction

from simulator.pamm_demo import OPENING_NAV, Stake
from simulator.models import PammSuccessFee
from . import watermarks


def lot_rate(lot):
    return Fraction(PammSuccessFee.percent_for(lot.fee_version)) / 100


def current_contract(pool, number):
    return pool.master_contracts.filter(master_id=pool.master_id, from_period__lte=number).order_by("-from_period", "-pk").first()


def split_commission(report, pool, number):
    contract = current_contract(pool, number)
    if contract:
        fee = Decimal(report["fee"])
        earned = (fee * contract.share_percent / 100).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        report.update(master_fee=str(earned), broker_fee=str(fee - earned), master_share=str(contract.share_percent),
                      contract=contract.pk, contract_master=pool.master_id)
    return report


def dollars(cents):
    return Decimal(cents).scaleb(-2)


def distribute_cents(amounts):
    """Largest remainder, with stable lot order, conserves rounded aggregate cash."""
    floors = [x.numerator // x.denominator for x in amounts]
    target = int(sum(amounts) + Fraction(1, 2))
    for index in sorted(range(len(amounts)), key=lambda i: amounts[i] - floors[i], reverse=True)[:target - sum(floors)]:
        floors[index] += 1
    return floors


def statement(pool, gross, free_cash, movements, *, lots=None):
    if lots is None:
        lots = list(pool.lots.select_related("fee_version").order_by("pk"))
    stakes = [Stake(str(lot.pk), Fraction(lot.units), Fraction(lot.high_water), lot.wallet_id == pool.master_id)
              for lot in lots]
    by_wallet = defaultdict(list)
    for index, lot in enumerate(lots):
        by_wallet[lot.wallet_id].append(index)
    if not stakes and gross:
        raise ValueError("El primer cierre debe empezar con patrimonio previo cero.")
    subscriptions = [m for m in movements if m.kind == "aporte"]
    exits = {m.wallet_id: m for m in movements if m.kind == "rescate"}
    if stakes and not gross and subscriptions:
        raise ValueError("Con el patrimonio agotado, devuelve o cancela los aportes antes de preparar el cierre.")
    shared = watermarks.investor_method(pool)
    previous = watermarks.previous_nav(pool) if shared else 0
    bases = [Fraction()] * len(lots)
    if stakes and gross:
        nav = Fraction(gross) / sum(stake.units for stake in stakes)
        bases = watermarks.fee_bases(lots, [stake.units for stake in stakes], nav, previous, shared=shared)
        fees = [0] * len(stakes)
        for indexes in by_wallet.values():
            if not stakes[indexes[0]].master:
                exact = [bases[i] * lot_rate(lots[i]) * 100
                         for i in indexes]
                for i, amount in zip(indexes, distribute_cents(exact)):
                    fees[i] = amount
        net = distribute_cents([stake.units * nav * 100 - fee for stake, fee in zip(stakes, fees)])
    else:
        nav = Fraction(0) if stakes else OPENING_NAV
        fees = [0] * len(lots)
        net = [0] * len(lots)

    # A redemption percentage applies to all existing vintages of that investor.
    redeemed = [0] * len(lots)
    for wallet, movement in exits.items():
        indexes = by_wallet[wallet]
        amounts = [Fraction(net[i]) * Fraction(movement.value) / 100 for i in indexes]
        for i, value in zip(indexes, distribute_cents(amounts)):
            redeemed[i] = value

    rows = []
    for i, (lot, stake) in enumerate(zip(lots, stakes)):
        remaining = dollars(net[i] - redeemed[i])
        rows.append(dict(lot=lot.pk, wallet=lot.wallet_id, before=lot.units, opening_high=lot.high_water,
                         units=str(Fraction(remaining) / nav if nav else 0), high=str(max(stake.high_water, nav)),
                         net=str(dollars(net[i])), fee=str(dollars(fees[i])), redeemed=str(dollars(redeemed[i]))))
    payouts = {str(m.pk): str(dollars(sum(redeemed[i] for i in by_wallet[w]))) for w, m in exits.items()}
    incoming = [{"movement": m.pk, "wallet": m.wallet_id, "cash": str(m.value),
                 "units": str(Fraction(m.value) / nav)} for m in subscriptions]
    fee = dollars(sum(fees))
    withdrawn = dollars(sum(redeemed))
    if fee + withdrawn > free_cash:
        raise ValueError("El efectivo libre no cubre los rescates y la comisión del cierre.")
    total_in = sum((m.value for m in subscriptions), Decimal("0.00"))
    ending = gross + total_in - fee - withdrawn
    for row, lot in zip(rows, lots):
        if lot.fee_version_id:
            row.update(fee_version=lot.fee_version_id, fee_percent=str(lot.fee_version.percent))
    for item, movement in zip(incoming, subscriptions):
        if movement.fee_version_id:
            item.update(fee_version=movement.fee_version_id, fee_percent=str(movement.fee_version.percent))
    report = dict(nav=str(nav), opening=str(pool.equity), gross=str(gross), free_cash=str(free_cash),
                deposits=str(total_in), withdrawals=str(withdrawn), fee=str(fee), equity=str(ending),
                lots=rows, subscriptions=incoming, payouts=payouts)
    if shared:
        for row, base in zip(rows, bases):
            row["fee_base"] = str(base if row["wallet"] != pool.master_id else 0)
        watermarks.closing_basis(report, lots, exits, crystallize=True, previous=previous)
    return report
