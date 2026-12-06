"""Value a marked open position and crystallize fees only on redeemed units."""
from collections import defaultdict
from fractions import Fraction

from . import watermarks
from .settlement import distribute_cents, dollars, lot_rate


def open_statement(pool, gross, free, movements, *, lots=None):
    if lots is None:
        lots = list(pool.lots.select_related("fee_version").order_by("pk"))
    units = [Fraction(lot.units) for lot in lots]
    total_units = sum(units)
    if total_units <= 0 or gross <= 0:
        raise ValueError("El oro abierto requiere participaciones y patrimonio positivos.")
    nav = Fraction(gross) / total_units
    exits = {m.wallet_id: m for m in movements if m.kind == "rescate"}
    subscriptions = [m for m in movements if m.kind == "aporte"]
    shared = watermarks.investor_method(pool)
    previous = watermarks.previous_nav(pool) if shared else 0
    gross_bases = watermarks.fee_bases(lots, units, nav, previous, shared=shared)
    charged_bases = [Fraction()] * len(lots)
    remaining = units.copy()
    redemptions = defaultdict(list)
    for index, lot in enumerate(lots):
        movement = exits.get(lot.wallet_id)
        if movement is None:
            continue
        redeemed = units[index] * Fraction(movement.value) / 100
        remaining[index] -= redeemed
        if lot.wallet_id != pool.master_id:
            charged_bases[index] = gross_bases[index] * Fraction(movement.value) / 100
        redemptions[lot.wallet_id].append((index, redeemed * nav * 100, charged_bases[index] * lot_rate(lot) * 100))

    # Round cash and commission once per investor before taking their difference.
    fees = [0] * len(lots)
    payouts = [0] * len(lots)
    by_request = {}
    for wallet, parts in redemptions.items():
        gross_cents = distribute_cents([amount for _, amount, _ in parts])
        fee_cents = distribute_cents([fee for _, _, fee in parts])
        for (index, _, _), paid, fee in zip(parts, gross_cents, fee_cents):
            fees[index], payouts[index] = fee, paid - fee
        by_request[str(exits[wallet].pk)] = str(dollars(sum(gross_cents) - sum(fee_cents)))

    fee = dollars(sum(fees))
    withdrawn = dollars(sum(payouts))
    if fee + withdrawn > free:
        raise ValueError("Rescate pendiente: el efectivo libre después del margen no cubre el rescate y la comisión.")
    if not sum(remaining) or gross <= fee + withdrawn:
        raise ValueError("Rescate pendiente: es necesario cerrar el oro antes de agotar el fondo.")

    # Settled cash moves in whole cents. Reprice the exact remaining units after that rounding.
    after_nav = Fraction(gross - fee - withdrawn) / sum(remaining)
    estimates = watermarks.fee_bases(lots, remaining, after_nav, previous, shared=shared)
    provisional = distribute_cents([base * lot_rate(lot) * 100 if lot.wallet_id != pool.master_id else Fraction()
                                    for lot, base in zip(lots, estimates)])
    net_values = distribute_cents([left * after_nav * 100 - estimate for left, estimate in zip(remaining, provisional)])
    rows = []
    by_wallet = defaultdict(int)
    for index, lot in enumerate(lots):
        rows.append(dict(lot=lot.pk, wallet=lot.wallet_id, before=lot.units, opening_high=lot.high_water,
                         units=str(remaining[index]), high=lot.high_water, fee=str(dollars(fees[index])),
                         redeemed=str(dollars(payouts[index])), net=str(dollars(net_values[index])),
                         provisional=str(dollars(provisional[index]))))
        by_wallet[lot.wallet_id] += net_values[index]

    incoming = []
    for movement in subscriptions:
        incoming.append(dict(movement=movement.pk, wallet=movement.wallet_id, cash=str(movement.value),
                             units=str(Fraction(movement.value) / after_nav)))
        by_wallet[movement.wallet_id] += int(movement.value * 100)
    deposits = sum((m.value for m in subscriptions), dollars(0))
    for row, lot in zip(rows, lots):
        if lot.fee_version_id:
            row.update(fee_version=lot.fee_version_id, fee_percent=str(lot.fee_version.percent))
    for item, movement in zip(incoming, subscriptions):
        if movement.fee_version_id:
            item.update(fee_version=movement.fee_version_id, fee_percent=str(movement.fee_version.percent))
    report = dict(nav=str(after_nav), opening=str(pool.equity), gross=str(gross), free_cash=str(free),
                deposits=str(deposits), withdrawals=str(withdrawn), fee=str(fee),
                equity=str(gross + deposits - fee - withdrawn), lots=rows, subscriptions=incoming,
                payouts=by_request, provisional=str(dollars(sum(provisional))),
                net_by_wallet={str(wallet): str(dollars(value)) for wallet, value in by_wallet.items()})
    if shared:
        for row, base in zip(rows, charged_bases):
            row["fee_base"] = str(base)
        watermarks.closing_basis(report, lots, exits, crystallize=False, previous=previous)
    return report
