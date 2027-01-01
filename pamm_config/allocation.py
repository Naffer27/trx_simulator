"""Libro A. Pure accounting in USD cents. No Django, accounts or transport."""
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
import re

MAX = 10**16
LOT = {"lot", "member", "capital", "peak", "contract", "rate", "manager"}


def check(ok, message):
    if not ok:
        raise ValueError(message)


def token(value):
    check(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value),
          "Referencia incompleta.")
    return value


def integer(value, low=-MAX, high=MAX):
    check(type(value) is int and low <= value <= high, "Se requieren importes enteros dentro de los límites.")
    return value


def instant(value):
    check(isinstance(value, str) and len(value) <= 40, "Falta la hora de valoración.")
    dt = datetime.fromisoformat(value)
    check(dt.utcoffset() is not None, "Falta la zona horaria.")
    return dt


def lots(rows):
    check(isinstance(rows, list) and len(rows) <= 2000, "Revisa las participaciones.")
    result = {}
    for row in rows:
        check(isinstance(row, dict) and row.keys() == LOT, "Falta el contrato o la base del lote.")
        key = token(row["lot"])
        token(row["contract"])
        integer(row["member"], 1, 2**63-1)
        integer(row["capital"], 1)
        integer(row["peak"], 0)
        for name in ("rate", "manager"):
            integer(row[name], 0, 10000)
        check(key not in result, "Lote repetido.")
        result[key] = row.copy()
    return result


def percent(amount, bps):
    return (amount * bps + 5000) // 10000


def split(total, weights):
    """Largest remainders with stable lot IDs. Call on cumulative segment equity."""
    denominator = sum(weights.values())
    check(denominator > 0 and total >= 0, "Valoración sin respaldo de capital.")
    pieces = {k: divmod(total * n, denominator) for k, n in weights.items()}
    extra = total - sum(n for n, r in pieces.values())
    winners = set(sorted(pieces, key=lambda k: (-pieces[k][1], k))[:extra])
    return {k: n + int(k in winners) for k, (n, _) in pieces.items()}


def reconcile_opening(doc, book, opening, previous, refs, start):
    prior = {} if previous is None else lots(previous["ending"])
    fee = 0 if previous is None else previous["fee"]
    cash = 0 if previous is None else previous["closing"]
    if previous is None:
        check(not book["bridge"], "El primer corte debe declarar el capital inicial.")
        check(all(v["peak"] == v["capital"] for v in opening.values()), "Máximo inicial no acreditado.")
    moved = set()
    for flow in book["bridge"]:
        check(isinstance(flow, dict) and set(flow) == {"ref", "kind", "lot", "amount", "at"}
              and instant(previous["cutoff"]) <= instant(flow["at"]) <= start,
              "Movimiento de apertura sin soporte o fuera de plazo.")
        ref = "flow:" + token(flow["ref"])
        check(ref not in refs, "Movimiento repetido.")
        refs.add(ref)
        key, kind = flow["lot"], flow["kind"]
        check(key not in moved, "Usa un movimiento neto por lote en la apertura.")
        moved.add(key)
        amount = integer(flow["amount"])
        if kind == "fees":
            check(key == "" and fee > 0 and amount == -fee, "Comisión anterior sin conciliar.")
            fee = 0
        elif kind == "deposit":
            check(key in opening and key not in prior and amount == opening[key]["capital"]
                  == opening[key]["peak"], "Aporte sin justificar.")
            prior[key] = opening[key]
            refs.add("lot:" + key)
        else:
            check(kind == "withdraw" and key in prior and -prior[key]["capital"] <= amount < 0,
                  "Rescate no respaldado.")
            row = prior[key]
            old = row["capital"]
            check(row["member"] not in previous.get("pending_fee", [
                x["member"] for x in previous["ending"] if x["capital"] > x["peak"]]),
                  "El rescate requiere liquidar antes la comisión pendiente en la fecha pactada.")
            row["capital"] += amount
            row["peak"] = (row["peak"] * row["capital"] + old // 2) // old
            if not row["capital"]:
                del prior[key]
        cash += amount
    if previous is not None:
        check(not fee and cash == doc["opening"] and prior == opening,
              "La apertura no enlaza con los lotes, comisiones y movimientos del cierre anterior.")
    else:
        refs.update("lot:" + k for k in opening)
    check(sum(v["capital"] for v in opening.values()) == doc["opening"], "El capital inicial no cuadra.")


def calculate(doc, days, previous=None, *, rules=None, index=1, evidence=None):
    book = doc.get("distribution")
    check(isinstance(book, dict) and book.keys() == {"opening", "bridge", "joins"} and
          all(isinstance(v, list) and len(v) <= 2000 for v in book.values()),
          "Falta el reparto individual firmado.")
    end = instant(doc["cutoff"])
    start = end - timedelta(days=days)
    if previous is not None:
        check(instant(previous["cutoff"]) == start and previous["master"] == doc["master"],
              "Falta un corte o cambió la cuenta maestra.")
    rows = lots(book["opening"])
    refs = set()
    reconcile_opening(doc, book, rows, previous, refs, start)
    weights = {k: v["capital"] for k, v in rows.items()}
    values = weights.copy()
    detail = defaultdict(list)
    members = defaultdict(list)
    positions = defaultdict(Decimal)
    carried = {}
    deposited = result = 0
    events = []
    last = start
    for order in doc["orders"]:
        when = instant(order["at"])
        check(start < when <= end and when >= last, "Orden fuera de su período o desordenada.")
        last = when
        for field in ("id", "ref"):
            identifier = field + ":" + token(order[field])
            check(identifier not in refs, "Ejecución repetida.")
            refs.add(identifier)
        events.append((when, False, order))
    seen_times = {t for t, _, _ in events}
    for join in book["joins"]:
        when = instant(join["at"])
        check(start < when < end and when not in seen_times and
              set(join) == {"at", "ref", "marks", "lots"}, "Alta fuera de plazo o ambigua.")
        seen_times.add(when)
        events.append((when, True, join))
    check((len(rows) + sum(len(j["lots"]) for j in book["joins"])) * max(1, len(events)) <= 100000,
          "El lote de liquidación excede la capacidad de revisión.")
    for when, is_join, event in sorted(events, key=lambda a: a[0]):
        row_ref = token(event["ref"])
        if is_join:
            check("flow:" + row_ref not in refs, "Aporte repetido.")
            refs.add("flow:" + row_ref)
            marks = event["marks"]
            check(isinstance(marks, dict) and set(marks) == {s for s, q in positions.items() if q},
                  "Falta valorar cada instrumento abierto antes del alta.")
            mark = sum(integer(n) for n in marks.values())
            change = mark - sum(carried.values())
            carried = marks.copy()
            symbol = "Valoración"
        else:
            symbol = token(event["symbol"])
            positions[symbol] += Decimal(event["units"]) * (1 if event["side"] == "buy" else -1)
            change = integer(event["cash"]) - integer(event["cost"], 0) + integer(event.get("swap", 0))
            # Account for a signed valuation exactly once, even across partial fills.
            if not positions[symbol]:
                change -= carried.pop(symbol, 0)
            check("release" not in event, "La liberación se calcula con las valoraciones firmadas.")
        result += change
        check(bool(weights), "Faltan participaciones vigentes.")
        total = sum(weights.values())
        after = split(sum(values.values()) + change, weights)
        standalone = split(abs(change), weights)
        for k, weight in weights.items():
            part = after[k] - values[k]
            delta = part - (1 if change >= 0 else -1) * standalone[k]
            detail[k].append(dict(ref=row_ref, symbol=symbol, at=event["at"], units=weight,
                                  total=total, gross=part, rounding=delta))
        values = after
        if is_join:
            new = lots(event["lots"])
            check(new and not rows.keys() & new.keys() and all(r["peak"] == r["capital"] for r in new.values()),
                  "Un alta exige lotes nuevos con valoración inicial.")
            for k, row in new.items():
                values[k] = row["capital"]
                deposited += values[k]
                refs.add("lot:" + k)
            rows.update(new)
            weights = values.copy()
    check(not any(positions.values()) and not carried and result == doc["gross_cents"]
          and sum(values.values()) == doc["closing"] == doc["opening"] + deposited + result,
          "Hay posiciones abiertas o diferencias pendientes.")
    from .performance import assess, terms
    if rules is None:
        check(doc.get("scope") != "REAL", "Se requieren aceptaciones verificadas.")
        rules = {k: terms(v["rate"], v["manager"], basis="lot", mode="share",
                          every=1, mixed="review", own=0) for k, v in rows.items()}
    priced = assess(rows, values, rules, index)
    ending = []
    fee = manager = 0
    for k in sorted(rows):
        row = rows[k]
        gain = values[k] - row["capital"]
        bill = priced[k]
        charge = bill["fee"]
        manager += bill["trader"]
        fee += charge
        net = values[k] - charge
        check(sum(d["gross"] for d in detail[k]) == gain, "Diferencia por lote.")
        if net:
            ending.append(dict(row, capital=net, peak=bill["next_peak"]))
        members[row["member"]].append(dict(lot=k, contract=row["contract"], start=row["capital"],
            peak=row["peak"], rate=row["rate"], manager=row["manager"], gross=gain, fee=charge,
            net=gain-charge, balance=net, parts=detail[k], calculation=bill,
            agreement=evidence[k] if evidence is not None else {}))
    net = sum(x["net"] for entries in members.values() for x in entries)
    check(fee <= doc.get("available", doc["closing"]), "Falta efectivo libre para la comisión.")
    check((fee, manager, fee - manager, net) == (doc["fee_cents"], doc["manager_cents"],
          doc["broker_cents"], doc["net_cents"]) and net + fee == result,
          "Los importes individuales y las comisiones no coinciden con el fondo.")
    pending = sorted({rows[k]["member"] for k, x in priced.items()
                      if x["state"] in ("scheduled", "deferred") and x["estimate"] > 0})
    return dict(ending=ending, pending_fee=pending, cutoff=doc["cutoff"], master=doc["master"], fee=fee, closing=doc["closing"],
                gross=result, deposited=deposited, count=len(members)), dict(members), sorted(refs)
