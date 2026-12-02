"""Price the frozen book, before new subscriptions, in exact units and whole USD cents."""
from collections import defaultdict
from decimal import Decimal
from fractions import Fraction

from simulator.pamm_demo import FEE_RATE, OPENING_NAV, Stake, close_period


def dollars(cents):
    return Decimal(cents).scaleb(-2)


def distribute_cents(amounts):
    """Largest remainder, with stable lot order, conserves rounded aggregate cash."""
    floors = [x.numerator // x.denominator for x in amounts]
    target = int(sum(amounts) + Fraction(1, 2))
    for index in sorted(range(len(amounts)), key=lambda i: amounts[i] - floors[i], reverse=True)[:target - sum(floors)]:
        floors[index] += 1
    return floors


def statement(pool, gross, free_cash, movements):
    lots = list(pool.lots.order_by("pk"))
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
    if stakes and gross:
        close = close_period(stakes, Fraction(gross))
        nav = close.nav
        fees = [int(row.fee * 100) for row in close.rows]
        # Round the fee once per investor, including when earlier subscriptions
        # carry different high-water marks. Single lots use the reference calculation.
        for indexes in by_wallet.values():
            if len(indexes) > 1 and not stakes[indexes[0]].master:
                exact = [max(0, nav - stakes[i].high_water) * stakes[i].units * FEE_RATE * 100
                         for i in indexes]
                for i, fee in zip(indexes, distribute_cents([Fraction(x) for x in exact])):
                    fees[i] = fee
        net = distribute_cents([row.gross * 100 - fee for row, fee in zip(close.rows, fees)])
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
    return dict(nav=str(nav), opening=str(pool.equity), gross=str(gross), free_cash=str(free_cash),
                deposits=str(total_in), withdrawals=str(withdrawn), fee=str(fee), equity=str(ending),
                lots=rows, subscriptions=incoming, payouts=payouts)
