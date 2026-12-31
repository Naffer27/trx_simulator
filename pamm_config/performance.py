"""Performance fees. Integer USD cents and basis points, no I/O."""
from collections import defaultdict

from .allocation import check, integer, percent, split


def terms(rate, manager, *, basis, mode, every, mixed, own):
    integer(rate, 0, 10000)
    integer(manager, 0, 10000)
    integer(own, 0, 2**63-1)
    integer(every, 1, 365)
    check(basis in ("member", "lot") and mode in ("share", "direct")
          and mixed in ("review", "defer"), "Condiciones de comisión incompletas.")
    check(mode != "direct" or manager <= rate,
          "El porcentaje del gestor sobre la ganancia supera la comisión total.")
    return dict(rate=rate, manager=manager, basis=basis, mode=mode, every=every,
                mixed=mixed, own=own)


def apportion(amount, weights):
    return split(amount, weights) if amount else dict.fromkeys(weights, 0)


def assess(rows, values, rules, index):
    """Allocate eligible gains, round the invoice once, then divide its cents.

    The investor basis offsets losses within the fund. Only positive vintages
    participate in the excess, each at its own agreed price. No implicit rate.
    """
    check(rows.keys() == rules.keys() == values.keys(), "Falta el contrato de un aporte.")
    integer(index, 1, 2**63-1)
    schedule = {(r["every"], r["mixed"], r["own"]) for r in rules.values()}
    check(len(schedule) <= 1, "El fondo tiene calendarios o políticas incompatibles.")
    every, mixed, own = next(iter(schedule), (1, "review", 0))
    groups, clients, invoices, splits = (defaultdict(list) for _ in range(4))
    detail = {}
    for key in sorted(rows):
        row = rows[key]
        rule = terms(**rules[key])
        who = row["member"]
        integer(values[key], 0)
        check((row["rate"], row["manager"]) == (rule["rate"], rule["manager"]),
              "La tarifa no coincide con la aceptación del aporte.")
        groups[(who, key if rule["basis"] == "lot" else None)].append(key)
        clients[who].append(key)
        detail[key] = dict(basis=rule["basis"], mode=rule["mode"], own=(who == own),
                           every=every, due=index % every == 0, base=0, fee=0, trader=0,
                           rate=rule["rate"], manager=rule["manager"])
    for keys in clients.values():
        check(len({rules[k]["basis"] for k in keys}) == 1,
              "Un inversor no puede mezclar máximos incompatibles en el fondo.")
    for (who, _), keys in groups.items():
        excess = {k: values[k] - rows[k]["peak"] for k in keys}
        base = 0 if who == own else max(0, sum(excess.values()))
        eligible = apportion(base, {k: max(0, v) for k, v in excess.items()})
        peak = sum(rows[j]["peak"] for j in keys)
        for k in keys:
            info = detail[k]
            info.update(base=eligible[k], group_peak=peak)
            # Conventional rates round per investor. A direct split is agreed
            # on a common gain pool, as in the practice wallet.
            cohort = (info["mode"], info["manager"], info["rate"])
            invoices[("member", who) if info["mode"] == "share" else cohort].append(k)
            splits[cohort if info["mode"] == "direct" else ("share", info["manager"])].append(k)
    for keys in invoices.values():
        exact = {k: detail[k]["base"] * detail[k]["rate"] for k in keys}
        for k, fee in apportion((sum(exact.values())+5000)//10000, exact).items():
            detail[k]["estimate"] = fee
            if detail[k]["due"]:
                detail[k]["fee"] = fee
    for keys in splits.values():
        r = detail[keys[0]]
        charged = {k: detail[k]["fee"] for k in keys}
        if r["mode"] == "direct":
            amount = min(sum(charged.values()), percent(sum(detail[k]["base"] for k in keys), r["manager"]))
        else:
            amount = percent(sum(charged.values()), r["manager"])
        for k, trader in apportion(amount, charged).items():
            detail[k]["trader"] = trader
    gross = sum(values.values()) - sum(r["capital"] for r in rows.values())
    charge = sum(x["fee"] for x in detail.values())
    short = charge > max(0, gross)
    if short and mixed == "review":
        raise ValueError("Revisión de comisión pendiente. La ganancia del fondo no cubre las comisiones individuales.")
    for keys in groups.values():
        peaks = {k: rows[k]["peak"] for k in keys}
        retained = {}
        for k in keys:
            x = detail[k]
            if short:
                x.update(fee=0, trader=0)
            x["state"] = ("exempt" if x["own"] else "scheduled" if not x["due"]
                          else "deferred" if short else "closed")
            x["broker"] = x["fee"] - x["trader"]
            check(x["broker"] >= 0 and x["trader"] >= 0 and values[k] >= x["fee"],
                  "La comisión individual supera el saldo del aporte.")
            retained[k] = values[k] - x["fee"]
        # Keep the exact aggregate loss to recover. A deferred profit must
        # remain eligible, even when the marked capital exceeds the old peak.
        total = sum(retained.values())
        peak = sum(peaks.values())
        if index % every == 0 and not short:
            peak = max(peak, total)
        following = apportion(peak, retained) if total else dict.fromkeys(keys, 0)
        for k in keys:
            detail[k]["next_peak"] = following[k]
            detail[k]["next_group_peak"] = peak if total else 0
    return detail
