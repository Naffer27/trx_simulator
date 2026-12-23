"""Price the frozen book, before new subscriptions, in exact units and whole USD cents."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction

from simulator.pamm_demo import OPENING_NAV, Stake
from . import watermarks


def lot_rate(lot):
    return Fraction(lot.accepted_percent) / 100


def current_contract(pool, number):
    return pool.master_contracts.filter(master_id=pool.master_id, from_period__lte=number).order_by("-from_period", "-pk").first()


def split_commission(report, pool, number):
    contract = current_contract(pool, number)
    exact = [row for row in report["lots"] if row.get("total_gain_split")]
    if not contract and not exact:
        return report
    fee = Decimal(report["fee"])
    by_contract = fee
    by_gain = Decimal("0.00")
    if exact:
        # Amounts in signed reports created before editable terms used a 50% trader share.
        cohorts = defaultdict(list)
        for row in exact:
            rates = (Decimal(row.get("gain_trader_percent", "50")), Decimal(row.get("fee_percent", "55")))
            cohorts[rates].append(row)
        exact_fee, base = Decimal("0.00"), Fraction()
        for (trader_rate, total_rate), rows in cohorts.items():
            cohort_fee = sum(Decimal(row["fee"]) for row in rows)
            eligible = sum(Fraction(row["fee_base"]) for row in rows)
            # Earlier redemptions can have rounded independently. If Money's
            # agreed share is zero, every charged cent belongs to the trader.
            trader_amount = dollars(distribute_cents([eligible * Fraction(trader_rate)])[0])
            by_gain += cohort_fee if trader_rate == total_rate else min(cohort_fee, trader_amount)
            exact_fee += cohort_fee
            base += eligible
        by_contract -= exact_fee
        report["total_gain_split"] = {"base": str(base), "fee": str(exact_fee), "trader": str(by_gain),
                                      "broker": str(exact_fee - by_gain), "legacy_fee": str(by_contract)}
    share = contract.share_percent if contract else Decimal(100)
    earned = (by_contract * share / 100).quantize(Decimal(".01"), rounding=ROUND_HALF_UP) + by_gain
    report.update(master_fee=str(earned), broker_fee=str(fee-earned), master_share=str(share),
                  contract=contract.pk if contract else None, contract_master=pool.master_id)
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


def contribution_fees(lots, amounts):
    """Keep rounding of existing contracts independent of new fixed-split lots."""
    groups = defaultdict(list)
    for index, lot in enumerate(lots):
        # Exact terms use the total eligible gain. Other vintages retain
        # the original per-investor rounding across their conventional lots.
        split = getattr(lot.fee_version, "total_gain_split", None) if lot.fee_version_id else None
        bucket = (split.trader_percent, lot.accepted_percent) if split else lot.wallet_id
        groups[bucket].append(index)
    result = [0] * len(lots)
    for indexes in groups.values():
        allocated = distribute_cents([amounts[i] for i in indexes])
        for index, fee in zip(indexes, allocated):
            result[index] = fee
    return result


def statement(pool, gross, free_cash, movements, *, lots=None, floating_by_lot=None):
    if lots is None:
        lots = list(pool.lots.select_related("fee_version__total_gain_split", "client_fee").order_by("pk"))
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
    exit_fee = [0] * len(lots)
    if stakes and gross:
        nav = Fraction(gross) / sum(stake.units for stake in stakes)
        if floating_by_lot is None:
            bases = watermarks.fee_bases(lots, [stake.units for stake in stakes], nav, previous, shared=shared)
        else:
            from .wallet_distribution import realized_bases
            bases = realized_bases(stakes, lots, nav, floating_by_lot)
            marked_bases = realized_bases(stakes, lots, nav, {}) if exits else bases
            realized = bases.copy()
            for wallet, movement in exits.items():
                part = Fraction(movement.value) / 100
                for i in by_wallet[wallet]:
                    bases[i] = part * marked_bases[i] + (1 - part) * realized[i]
        fees = contribution_fees(lots, [base * lot_rate(lot) * 100 if lot.wallet_id != pool.master_id else Fraction()
                                         for lot, base in zip(lots, bases)])
        if floating_by_lot is not None:
            for wallet, movement in exits.items():
                part = Fraction(movement.value) / 100
                for i in by_wallet[wallet]:
                    if bases[i]:
                        exit_fee[i] = distribute_cents([fees[i] * part * marked_bases[i] / bases[i]])[0]
        net = distribute_cents([stake.units * nav * 100 - fee for stake, fee in zip(stakes, fees)])
    else:
        nav = Fraction(0) if stakes else OPENING_NAV
        fees = [0] * len(lots)
        net = [0] * len(lots)

    # A redemption percentage applies to all existing vintages of that investor.
    redeemed = [0] * len(lots)
    for wallet, movement in exits.items():
        indexes = by_wallet[wallet]
        amounts = [Fraction(net[i] if floating_by_lot is None else net[i] + fees[i]) *
                   Fraction(movement.value) / 100 for i in indexes]
        for i, value in zip(indexes, distribute_cents(amounts)):
            redeemed[i] = value - exit_fee[i]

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
    for row, lot, base in zip(rows, lots, bases):
        row.update(lot.fee_snapshot())
        if row.get("total_gain_split"):
            row["fee_base"] = str(base if row["wallet"] != pool.master_id else 0)
    for item, movement in zip(incoming, subscriptions):
        item.update(movement.fee_snapshot())
    report = dict(nav=str(nav), opening=str(pool.equity), gross=str(gross), free_cash=str(free_cash),
                deposits=str(total_in), withdrawals=str(withdrawn), fee=str(fee), equity=str(ending),
                lots=rows, subscriptions=incoming, payouts=payouts)
    if floating_by_lot is not None:
        for i, (row, base) in enumerate(zip(rows, bases)):
            row["realized_base"] = str(realized[i] if stakes and gross else 0)
            row["fee_base"] = str(base if row["wallet"] != pool.master_id else 0)
    elif shared:
        for row, base in zip(rows, bases):
            row["fee_base"] = str(base if row["wallet"] != pool.master_id else 0)
        watermarks.closing_basis(report, lots, exits, crystallize=True, previous=previous)
    return report
