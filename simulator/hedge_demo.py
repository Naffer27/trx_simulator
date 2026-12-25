"""Net DEMO hedge rehearsal. No order gateway and no client-side writes.

Positive inventory means a simulated broker buy against net long clients.
One desk = one fictitious venue, one shared USD budget across symbols.
"""
from collections import defaultdict
from decimal import Decimal as D, ROUND_DOWN, localcontext
import time

from django.db import transaction
from django.utils import timezone
from market_data.contracts import OrderPolicy
from market_data.sessions.service import evaluate_market_session_for_symbol
from market_data.symbol_specs import get_spec
from . import fix_rehearsal as fix
from .demo_terms import DEMO_SYMBOLS
from .hedge_prices import marks, position_usd, MAX_AGE
from .liquidity_engine import number, valuation
from .models import HedgeDesk, HedgeEvent, Position

ZERO = D(0)


def text(x):
    return format(x, "f")


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def record(desk, action, detail, actor=None):
    HedgeEvent.objects.create(revision=desk.revision, action=action, detail=detail,
                              actor_id=actor.pk if actor else None)


def locked():
    return HedgeDesk.objects.select_for_update().get(pk=1)


@transaction.atomic
def configure(actor, revision, action, **options):
    require(actor.is_active and actor.is_staff and actor.is_superuser, "Sin permiso.")
    HedgeDesk.objects.get_or_create(pk=1)
    desk = locked()
    if action != "pause":
        require(desk.revision == revision, "La configuración cambió. Actualiza la página.")
    if action == "rule":
        sym, pct = options["symbol"], options["percent"]
        require(sym in DEMO_SYMBOLS and type(pct) is int and 0 <= pct <= 100, "Regla inválida.")
        cap = number(options["capacity"], positive=True)
        limit = number(options["limit"])
        require(max(limit, cap) < D("1e16") and min(cap.as_tuple().exponent, limit.as_tuple().exponent) >= -2,
                "Importe inválido.")
        require(options["scenario"] in fix.SCENARIOS, "Respuesta desconocida.")
        desk.capacity = cap
        desk.rules[sym] = {"limit": text(limit), "percent": pct, "scenario": options["scenario"]}
    elif action == "pause":
        desk.paused = True
    elif action == "resume":
        require(desk.rules and desk.capacity > 0, "Configura primero el límite y el cupo.")
        desk.paused = False
    else:
        raise ValueError("Acción no permitida.")
    desk.revision += 1
    desk.last_check = None
    desk.save()
    record(desk, action, {"capacity": text(desk.capacity), "rules": desk.rules,
                          "paused": desk.paused}, actor)
    return desk


def rounded(spec, raw):
    step, minimum = D(str(spec.lot_step)), D(str(spec.min_lot))
    require(step > 0 and minimum > 0 and minimum % step == 0, "Paso de lote incompatible.")
    lots = (raw / step).to_integral_value(rounding=ROUND_DOWN) * step
    return lots if abs(lots) >= minimum else ZERO


def tradable(sym):
    return evaluate_market_session_for_symbol(sym).order_policy == OrderPolicy.OPEN_NORMAL


def measure(desk):
    symbols = set(desk.rules)
    require(symbols <= DEMO_SYMBOLS and set(desk.inventory) <= symbols, "Inventario sin regla.")
    positions = defaultdict(list)
    for p in Position.objects.filter(account__account_type="DEMO", symbol__in=symbols).only(
            "symbol", "qty", "side", "execution_terms"):
        positions[p.symbol].append(p)
    prices = marks(symbols)
    rows = {}
    for sym in sorted(symbols):
        rule, mark = desk.rules[sym], prices.get(sym)
        old = desk.inventory.get(sym, {})
        held = D(old.get("lots", "0"))
        row = rows[sym] = dict(symbol=sym, lots=held, before=held, status="Estable", alert=False)
        try:
            require(held.is_finite(), "Inventario inválido.")
            if old.get("blocked"):
                row.update(status=old["blocked"], alert=True)
                continue
            if not mark or not tradable(sym):
                row.update(status="Precio ausente o mercado cerrado", alert=True)
                continue
            unit = valuation(sym, D(1), mark.mid)
            # Use each position's original contract. Net the same underlying units first.
            units = ZERO
            for p in positions[sym]:
                quote = position_usd(p, mark)
                units += (1 if p.side == "BUY" else -1) * quote.contract * quote.lots
            net = units / unit.contract * unit.notional_usd
            excess = max(ZERO, abs(net) - D(rule["limit"])) * D(rule["percent"]) / 100
            target = rounded(get_spec(sym), excess.copy_sign(net) / unit.notional_usd)
            row.update(net=net, unit=unit.notional_usd, target=target, price=mark.mid,
                       excess=excess, contract=unit.contract)
            if abs(target) * unit.notional_usd < excess:
                row.update(status="Redondeo por lote", alert=True)
        except (ArithmeticError, ValueError, TypeError, KeyError):
            row.update(status="Valoración incompleta", alert=True)
    return rows, prices


def execute(desk, row, mark, delta):
    """Only local FIX messages. A rejected/uncertain/partial attempt latches until review."""
    sym = row["symbol"]
    spec = get_spec(sym)
    require(0 <= time.time() - mark.at <= MAX_AGE and tradable(sym), "Precio vencido.")
    require(delta and rounded(spec, delta) == delta and abs(delta) <= D(str(spec.max_lot)),
            "Tramo fuera de límites.")
    scenario = desk.rules[sym]["scenario"]
    partial = None
    if scenario == "partial":
        partial = rounded(spec, abs(delta) / 2)
        require(0 < partial < abs(delta), "Parcial inferior al mínimo.")
    side = "BUY" if delta > 0 else "SELL"
    result = fix.run(symbol=sym, side=side, lots=abs(delta), contract=row["contract"],
                     bid=mark.bid, ask=mark.ask, scenario=scenario, partial=partial)
    filled = result["filled"]
    require(ZERO <= filled <= abs(delta) and rounded(spec, filled) == filled,
            "Confirmación incompatible.")
    require(result["confirmed"] or filled == 0, "Respuesta incierta.")
    row["lots"] += filled.copy_sign(delta)
    item = {"lots": text(row["lots"])}
    if not result["confirmed"] or filled != abs(delta):
        item["blocked"] = result["status"]
        item["order_id"] = result["order_id"]
        row.update(status=result["status"], alert=True)
    elif not row["alert"]:
        row["status"] = "Ajustada"
    desk.inventory[sym] = item
    record(desk, "FIX", dict(symbol=sym, side=side, requested=text(abs(delta)), filled=text(filled),
           before=text(row["before"]), after=item["lots"], net=text(row["net"]), target=text(row["target"]),
           **{k: result[k] for k in ("order_id", "status", "confirmed", "duplicates", "recovered")}))
    row["attempted"] = True


@transaction.atomic
def reconcile(actor, symbol, order_id):
    """The offline toy venue disconnects before any fill. Never replay that request."""
    require(actor.is_active and actor.is_superuser and actor.is_staff, "Sin permiso.")
    desk = locked()
    leg = desk.inventory.get(symbol)
    require(desk.paused and leg and leg.get("blocked") and leg["order_id"] == order_id,
            "Pausa la simulación y revisa la incidencia vigente.")
    event = HedgeEvent.objects.filter(action="FIX", detail__order_id=order_id).first()
    require(event and event.detail["symbol"] == symbol and event.detail["after"] == leg["lots"]
            and (event.detail["confirmed"] or event.detail["filled"] == "0"),
            "No se pudo conciliar el simulador.")
    desk.inventory[symbol] = {"lots": leg["lots"]}
    desk.revision += 1
    desk.save()
    record(desk, "conciliar", {"symbol": symbol, "order_id": order_id, "lots": leg["lots"]}, actor)


def attempt(desk, row, mark, delta):
    # One bounded child per instrument per cycle. Recompute from inventory next time.
    spec = get_spec(row["symbol"])
    size = min(abs(delta), D(str(spec.max_lot)))
    leg = rounded(spec, size).copy_sign(delta)
    if abs(leg) < abs(delta):
        row.update(status="Pendiente por máximo de lote", alert=True)
    if not leg or (abs(row["lots"] + leg) < D(str(spec.min_lot)) and row["lots"] + leg != 0):
        row.update(status="Ajuste inferior al mínimo", alert=True)
        return
    execute(desk, row, mark, leg)


def total(rows):
    return sum((abs(r["lots"]) * r["unit"] for r in rows.values() if "unit" in r), ZERO)


def rebalance(desk):
    rows, prices = measure(desk)
    # Close/reduce before increasing. A reversal must first reach zero.
    for sym, r in rows.items():
        if "unit" not in r:
            continue
        old, goal = r["lots"], r["target"]
        if old and (old * goal <= 0 or abs(goal) < abs(old)):
            attempt(desk, r, prices[sym], -old if old * goal <= 0 else goal - old)
    # If the USD limit drops or marks rise, trim the last instruments first.
    # Never count a requested reduction as released capacity before its fill.
    for sym in reversed(rows):
        r = rows[sym]
        if total(rows) <= desk.capacity:
            break
        if "unit" not in r or not r["lots"] or r.get("attempted"):
            continue
        other = total(rows) - abs(r["lots"]) * r["unit"]
        budget = max(ZERO, desk.capacity - other)
        keep = rounded(get_spec(sym), budget / r["unit"]).copy_sign(r["lots"])
        r.update(status="Reducción de cupo", alert=True)
        attempt(desk, r, prices[sym], keep - r["lots"])
    uncertain = any(v.get("blocked") for v in desk.inventory.values())
    missing = any(r["lots"] and "unit" not in r for r in rows.values())
    used = total(rows)
    for sym, r in rows.items():
        if "unit" not in r or r.get("attempted") or r["target"] == r["lots"]:
            continue
        if missing or uncertain:
            r.update(status="Reserva sin conciliar", alert=True)
            continue
        if abs(r["target"]) <= abs(r["lots"]) or r["target"] * r["lots"] < 0:
            continue
        room = max(ZERO, desk.capacity - used)
        gap = r["target"] - r["lots"]
        size = min(abs(gap), room / r["unit"])
        delta = rounded(get_spec(sym), size).copy_sign(gap)
        if delta != gap:
            r.update(status="Cupo insuficiente", alert=True)
        if delta:
            prior = used
            attempt(desk, r, prices[sym], delta)
            used = total(rows)
            require(used <= desk.capacity or used <= prior, "Exceso de cupo.")
            uncertain = bool(desk.inventory.get(sym, {}).get("blocked"))
    for r in rows.values():
        if "unit" in r:
            r["residual"] = r["net"] - r["unit"] * r["lots"]
            r["pending"] = r["target"] - r["lots"]
            if r["pending"]:
                r["alert"] = True
    summary = [{k: text(v) if isinstance(v, D) else v for k, v in r.items()
                if k not in ("attempted", "unit", "contract")} for r in rows.values()]
    return {"revision": desk.revision, "rows": summary, "used": None if missing or uncertain else text(used),
            "over": used > desk.capacity, "uncertain": uncertain or missing,
            "alert": used > desk.capacity or any(r["alert"] for r in rows.values())}


@transaction.atomic
def tick():
    if not HedgeDesk.objects.filter(pk=1, paused=False).exists():
        return None
    desk = locked()
    if desk.paused:
        return None
    with localcontext() as ctx:
        ctx.prec = 42
        report = rebalance(desk)
    old = desk.report
    if old.get("alert") != report["alert"] or old.get("revision") != desk.revision or (
            [r["status"] for r in old.get("rows", [])] != [r["status"] for r in report["rows"]]
            and (report["alert"] or old.get("alert"))):
        record(desk, "estado", report)
    desk.report = report
    desk.last_check = timezone.now()
    desk.save(update_fields=["report", "inventory", "last_check"])
    return report
