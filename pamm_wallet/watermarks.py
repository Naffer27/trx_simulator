"""Investor high-water marks, in exact units until the ledger posts USD cents."""
from collections import defaultdict
from decimal import Decimal
from fractions import Fraction

from django.conf import settings


def configured_mode(pool, period):
    rule = pool.watermark_rules.filter(from_period__lte=period).order_by("-from_period", "-pk").first()
    if rule:
        return rule.mode
    return "investor" if pool.fee_strategy in settings.PAMM_INVESTOR_HWM_STRATEGIES else "lot"


def investor_method(pool):
    # A prepared revision or a fixed redemption already carries binding terms.
    draft = pool.periods.filter(number=pool.next_period).order_by("revision").values_list("statement", flat=True).first()
    if draft is not None:
        return draft.get("hwm_method") == "investor"
    quote = (pool.movements.filter(period=pool.next_period, cancelled=False, redemption_quote__isnull=False)
             .order_by("pk").values_list("redemption_quote", flat=True).first())
    if quote is not None:
        return quote.get("hwm_method") == "investor"
    return configured_mode(pool, pool.next_period) == "investor"


def previous_nav(pool):
    last = pool.periods.filter(approved_at__isnull=False).order_by("-number").values_list("statement", flat=True).first()
    return Fraction(last["nav"]) if last else Fraction()


def fee_bases(lots, quantities, nav, previous, *, shared):
    """USD above the hurdle belonging to each vintage, before its accepted fee rate."""
    if not shared:
        return [n * max(0, nav - Fraction(lot.high_water)) for lot, n in zip(lots, quantities)]
    result = [Fraction()] * len(lots)
    by_wallet = defaultdict(list)
    for i, qty in enumerate(quantities):
        if qty:
            by_wallet[lots[i].wallet_id].append(i)
    for indexes in by_wallet.values():
        count = sum(quantities[i] for i in indexes)
        peak = sum(quantities[i] * Fraction(lots[i].high_water) for i in indexes)
        excess = max(Fraction(), count * nav - peak)
        carried = max(Fraction(), count * previous - peak)
        credits = [quantities[i] * max(0, previous - Fraction(lots[i].high_water)) for i in indexes]
        credit_total = sum(credits)
        # Prior floating gains belong to the vintages that earned them. Losses
        # consume those credits proportionally. Fresh gains follow current units.
        fresh = max(0, excess - carried)
        for i, credit in zip(indexes, credits):
            retained = min(carried, excess) * credit / credit_total if credit_total else 0
            result[i] = retained + fresh * quantities[i] / count
    return result


def closing_basis(report, lots, exits, *, crystallize, previous):
    retained_peak = defaultdict(Fraction)
    units = defaultdict(Fraction)
    nav = Fraction(report["nav"])
    for lot in lots:
        retained_peak[lot.wallet_id] += Fraction(lot.units) * Fraction(lot.high_water)
    for wallet, movement in exits.items():
        retained_peak[wallet] *= 1 - Fraction(movement.value) / 100
    for row in report["lots"]:
        units[row["wallet"]] += Fraction(row["units"])
    if crystallize:
        for wallet, count in units.items():
            retained_peak[wallet] = max(retained_peak[wallet], count * nav)
    for item in report["subscriptions"]:
        retained_peak[item["wallet"]] += Fraction(item["cash"])
        units[item["wallet"]] += Fraction(item["units"])

    credits = {}
    if not crystallize:
        remaining = [Fraction(row["units"]) for row in report["lots"]]
        credits = dict(zip((lot.pk for lot in lots), fee_bases(lots, remaining, nav, previous, shared=True)))
    for item in report["lots"] + report["subscriptions"]:
        wallet = item["wallet"]
        count = Fraction(item["units"])
        if not count:
            continue
        if not crystallize and units[wallet] * nav > retained_peak[wallet]:
            # New subscriptions carry zero of the pre-subscription floating gain.
            item["high"] = str(nav - credits.get(item.get("lot"), 0) / count)
        else:
            item["high"] = str(retained_peak[wallet] / units[wallet])
    report["hwm_method"] = "investor"


def investor_receipts(pool, report):
    """Freeze per-client signed figures, including exits priced ahead of the close."""
    from .settlement import distribute_cents, dollars
    opening = defaultdict(Fraction)
    for wallet, units, high in pool.lots.values_list("wallet_id", "units", "high_water"):
        opening[wallet] += Fraction(units) * Fraction(high)
    peak = defaultdict(Fraction)
    values = defaultdict(Fraction)
    fees = defaultdict(Decimal)
    outflows = defaultdict(Decimal)
    deposits = defaultdict(Decimal)
    parts = defaultdict(list)
    nav = Fraction(report["nav"])
    for item in report["lots"] + report["subscriptions"]:
        wallet = item["wallet"]
        units = Fraction(item["units"])
        values[wallet] += units * nav
        peak[wallet] += units * Fraction(item.get("high", report["nav"]))
        if "lot" in item:
            fees[wallet] += Decimal(item["fee"])
            outflows[wallet] += Decimal(item["redeemed"])
            parts[wallet].append({"rate": item.get("fee_percent", "20"), "base": item["fee_base"], "fee": item["fee"]})
        else:
            deposits[wallet] += Decimal(item["cash"])
    wallets = sorted(values)
    net_values = distribute_cents([values[w]*100 for w in wallets])
    report["investors"] = {}
    for wallet, net_cents in zip(wallets, net_values):
        net = dollars(net_cents)
        wallet_profit = Decimal(report.get("wallet_profits", {}).get(str(wallet), "0.00"))
        report["investors"][str(wallet)] = dict(
            opening_peak=str(opening[wallet]), peak=str(peak[wallet]), value=str(net),
            gross=str(net + fees[wallet] + outflows[wallet] - deposits[wallet] + wallet_profit),
            fee=str(fees[wallet]), parts=parts[wallet],
        )
        if "wallet_profits" in report:
            report["investors"][str(wallet)]["wallet_profit"] = str(wallet_profit)
        if "net_by_wallet" in report:
            report["investors"][str(wallet)]["estimated_net"] = report["net_by_wallet"].get(str(wallet), "0.00")

    for investor_key, total_key in (("gross", "gross"), ("fee", "fee"), ("value", "equity")):
        if sum(Decimal(row[investor_key]) for row in report["investors"].values()) != Decimal(report[total_key]):
            raise ValueError("El detalle por inversor no cuadra con los totales del cierre.")
