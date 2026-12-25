"""Offline B-book exercise. No account, feed, order or configuration lookups."""
from dataclasses import dataclass
from decimal import Decimal as D, ROUND_HALF_EVEN
from functools import lru_cache

from . import margin_policy, pnl_engine

VERSION = "14.1"
# Frozen test contracts in USD, independent of broker configuration.
# symbol -> entry, units per lot, quote increment
SPECS = {
    "EUR/USD": (D("1.10000"), D("100000"), D(".00001")),
    "XAU/USD": (D("2400"), D("100"), D(".01")),
    "BTCUSD": (D("60000"), D("1"), D(".01")),
}
ZERO = D(0)
money = margin_policy.cents


@dataclass(frozen=True)
class Case:
    name: str
    # Change in percent, in SPECS order. A zero is an unchanged instrument.
    moves: tuple
    spread: D = ZERO  # full bid/ask width in basis points of the new mid
    slip: D = ZERO    # extra adverse execution per side, same units
    all_buys: bool = False
    missing: bool = False
    run: bool = False


def scenarios(custom):
    return [
        Case("Sin movimiento", (0, 0, 0)),
        Case("Salto de la divisa", (-3, 0, 0)),
        Case("Oro al alza", (0, 8, 0)),
        Case("Oro a la baja", (0, -8, 0)),
        *(Case(f"Bitcoin −{n} %", (0, 0, -n)) for n in (10, 20, 30)),
        Case("Reapertura con salto", (-4, -10, -20), D(30), D(15)),
        Case("Todos compran · subida", (3, 8, 25), all_buys=True),
        Case("Todos compran · caída", (-3, -8, -25), all_buys=True),
        Case("Diferencial ampliado", (0, 0, 0), D(100)),
        Case("Sin cotizaciones", (0, 0, 0), missing=True),
        Case("Regreso del precio", (3, -6, 18), D(40), D(20)),
        Case("Retiros simultáneos", (0, 0, 0), run=True),
        Case("Crisis conjunta", (5, 12, 30), D(50), D(30), True, run=True),
        Case("Escenario personalizado", tuple(custom[k] for k in ("fx", "gold", "btc")),
             custom["spread"], custom["slip"]),
    ]


@lru_cache(maxsize=96)
def initial(symbol, lots, leverage):
    entry, units, _ = SPECS[symbol]
    result = pnl_engine.calculate_margin_notional_account_currency(
        symbol, entry, lots, "USD", contract_size=units)
    if not result.converted or result.notional_account is None:
        raise ValueError("Falta la conversión del nominal a USD.")
    nominal = result.notional_account
    return nominal, nominal / D(leverage)


def _pnl(symbol, side, lots, price):
    entry, units, _ = SPECS[symbol]
    result = pnl_engine.calculate_position_pnl(
        side, entry, price, lots, symbol, "USD", contract_size=units)
    if not result.converted or result.pnl_account is None:
        raise ValueError("No se pudo valorar la posición en USD.")
    return money(result.pnl_account)


def quote(symbol, move, spread, slip, side):
    entry, _, tick = SPECS[symbol]
    mid = entry * (1 + D(move) / 100)
    sign = -1 if side == "BUY" else 1
    def price(cost):
        return (mid * (1 + sign * D(cost) / 10000)).quantize(tick, rounding=ROUND_HALF_EVEN)
    mark, execution = price(spread / 2), price(spread / 2 + slip)
    if min(mark, execution) <= 0:
        raise ValueError("Precio simulado fuera del rango permitido.")
    return mark, execution


def cohort(symbol, side, count, case, params):
    """Each client account has exactly one position. No cross-account netting."""
    lots, balance = params["lots"], params["balance"]
    nominal, used = initial(symbol, lots, params["leverage"])
    move = case.moves[list(SPECS).index(symbol)]
    mark, execution = quote(symbol, move, case.spread, case.slip, side)
    equity = balance + _pnl(symbol, side, lots, mark)
    stop = margin_policy.below(equity, used, params["stop"])
    call = not stop and margin_policy.below(equity, used, params["call"])
    raw = _pnl(symbol, side, lots, execution)
    deficit = max(ZERO, -(balance + raw))
    final = balance + raw + deficit
    return dict(symbol=symbol, side=side, accounts=count, mark=mark, price=execution,
                gross=money(count * nominal), stopouts=count * int(stop), calls=count * int(call),
                adjustment=count * deficit, raw=count * raw, balance=count * final,
                broker=count * (-raw - deficit))


def instrument_counts(params):
    if params["symbol"] != "mix":
        return [(params["symbol"], params["accounts"])]
    # Assign leftover accounts in display order without dropping any.
    n, extra = divmod(params["accounts"], len(SPECS))
    return [(symbol, n + int(j < extra)) for j, symbol in enumerate(SPECS) if n or j < extra]


def evaluate(case, params):
    if case.missing:
        return dict(name=case.name, status="incomplete", reason="Sin precio. Se aplaza la valoración y el cierre.")
    n = params["accounts"]
    goal = n if case.all_buys else params["buys"]
    groups = []
    assigned = seen = 0
    for symbol, count in instrument_counts(params):
        seen += count
        buys = (goal * seen + n // 2) // n - assigned
        assigned += buys
        for side, size in (("BUY", buys), ("SELL", count - buys)):
            if size:
                groups.append(cohort(symbol, side, size, case, params))
    sums = {k: sum(row[k] for row in groups)
            for k in ("accounts", "raw", "balance", "stopouts", "calls", "adjustment", "broker", "gross")}
    if (sums["accounts"] != n or sums["broker"] + sums["balance"] != params["balance"] * n
            or sums["broker"] != -sums["raw"] - sums["adjustment"]):
        raise ValueError("Descuadre del libro simulado.")
    net = sums["broker"]
    capital = params["capital"] + net
    withdrawal_pct = 100 if case.run else params["withdrawals"]
    due = money(sums["balance"] * D(withdrawal_pct) / 100)
    # Available payout cash is a separate input. A withdrawal is not a second loss.
    liquidity = params["cash"] - due
    loss = max(ZERO, -net)
    flags = []
    if capital <= 0:
        flags.append("capital agotado")
    if loss >= params["limit"]:
        flags.append("límite de pérdida alcanzado")
    if liquidity < 0:
        flags.append("efectivo insuficiente")
    return dict(**sums, name=case.name, status="alert" if flags else "ok",
                reason=", ".join(flags) or "Dentro de los límites del ensayo", capital=capital,
                liquidity=liquidity, due=due, loss=loss, buys=goal, groups=groups,
                moves=case.moves, spread=case.spread, slip=case.slip, withdrawals=withdrawal_pct)


def run(params):
    for symbol, _ in instrument_counts(params):
        _, margin = initial(symbol, params["lots"], params["leverage"])
        if margin > params["balance"]:
            raise ValueError(f"El margen inicial de {symbol} supera el saldo. Reduce los lotes o aumenta el saldo.")
    rows = [evaluate(s, params) for s in scenarios(params)]
    priced = [r for r in rows if r["status"] != "incomplete"]
    worst = min(priced, key=lambda r: r["broker"])
    illiquid = min(priced, key=lambda r: r["liquidity"])
    # Synthetic clusters: largest notionals grouped in the same client / IB network.
    by_symbol = {}
    for symbol, n in instrument_counts(params):
        by_symbol[symbol] = (initial(symbol, params["lots"], params["leverage"])[0], n)

    def largest(size):
        result = ZERO
        for nominal, amount in sorted(by_symbol.values(), reverse=True):
            use = min(size, amount)
            result += nominal * use
            size -= use
        return money(result)

    return dict(version=VERSION, rows=rows, worst=worst["name"], worst_net=worst["broker"],
                remaining=worst["capital"], worst_cash=illiquid["name"],
                funding_gap=max(ZERO, -illiquid["liquidity"]), gross=worst["gross"],
                client=largest(params["cluster"]), ib=largest(params["network"]),
                symbols={k: money(a*b) for k, (a,b) in by_symbol.items()},
                alerts=sum(r["status"] == "alert" for r in rows),
                incomplete=len(rows) - len(priced), max_stops=max(r["stopouts"] for r in priced))
