"""One hypothetical USD position at constant volume. No account, feed or ledger access."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from zoneinfo import ZoneInfo

from .swap_models import SwapRule, WEEK, rule_on, schedule

D = Decimal
CENT = D(".01")
DAY = timedelta(days=1)


@dataclass(frozen=True)
class Cut:
    day: date
    rule: SwapRule | None
    utc: datetime | None
    status: str
    factor: int | None = None
    rate: Decimal | None = None
    exact: Decimal | None = None
    delta: Decimal | None = None
    balance: Decimal | None = None


def cutoff_utc(rule, day):
    """Do not guess a cutoff when local clocks jump or repeat."""
    zone = ZoneInfo(rule.zone)
    wall = datetime.combine(day, rule.cutoff)
    candidates = set()
    for fold in (0, 1):
        moment = wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        if moment.astimezone(zone).replace(tzinfo=None) == wall:
            candidates.add(moment)
    if len(candidates) == 1:
        return candidates.pop()
    return None


def simulate(*, symbol, account_type, product, start, end, side, lots, balance,
             opened, closed=None, notional_per_lot=None):
    """Preview up to 31 local cut dates. Never infer missing inputs or partial totals."""
    if (end < start or (end-start).days > 30 or start.year < 1900 or end.year > 9998):
        raise ValueError("Elige entre 1 y 31 fechas de corte consecutivas.")
    if side not in ("BUY", "SELL"):
        raise ValueError("Selecciona compra o venta.")
    if opened.utcoffset() is None or (closed and closed.utcoffset() is None):
        raise ValueError("La apertura y el cierre necesitan zona horaria.")
    opened = opened.astimezone(timezone.utc)
    closed = closed.astimezone(timezone.utc) if closed else None
    if closed and closed <= opened:
        raise ValueError("El cierre debe ser posterior a la apertura.")
    if any(not isinstance(value, D) or not value.is_finite() for value in
           (lots, balance, notional_per_lot) if value is not None):
        raise ValueError("Usa valores decimales finitos.")
    if not lots or lots <= 0 or (notional_per_lot is not None and notional_per_lot <= 0):
        raise ValueError("Los lotes y el nominal, si se usa, deben ser positivos.")
    if balance is None or balance != balance.quantize(CENT, rounding=ROUND_HALF_EVEN):
        raise ValueError("El saldo debe estar expresado en centavos de USD.")
    versions = schedule(symbol, account_type, product, end)
    rows = []
    running = balance
    for i in range((end-start).days+1):
        day = start + i * DAY
        rule = rule_on(versions, day)
        if not rule:
            rows.append(Cut(day, None, None, "Pendiente de tarifa"))
            break
        utc = cutoff_utc(rule, day)
        if utc is None:
            rows.append(Cut(day, rule, None, "Revisar cambio de hora"))
            break
        factor = rule.exceptions.get(day.isoformat(), getattr(rule, WEEK[day.weekday()]))
        rate = rule.buy if side == "BUY" else rule.sell
        basis = rule.basis
        with localcontext() as ctx:
            ctx.prec = 56
            exact = D("0")
            if opened >= utc or (closed is not None and closed <= utc):
                state = "Fuera del corte"
            elif basis == SwapRule.Basis.FREE:
                state = "Exención"
            elif not factor:
                state = "Día sin cargo"
            else:
                if rate is None or not 0 < factor <= 7:
                    rows.append(Cut(day, rule, utc, "Revisar tarifa"))
                    break
                exact = rate * lots * factor
                if basis == SwapRule.Basis.POINTS and rule.point_usd and rule.point_usd > 0:
                    exact *= rule.point_usd
                elif basis in (SwapRule.Basis.YEAR360, SwapRule.Basis.YEAR365):
                    if notional_per_lot is None:
                        rows.append(Cut(day, rule, utc, "Falta nominal por lote"))
                        break
                    days = 360 if basis == SwapRule.Basis.YEAR360 else 365
                    exact = exact * notional_per_lot / (100 * days)
                elif basis != SwapRule.Basis.CASH:
                    rows.append(Cut(day, rule, utc, "Revisar unidad de la tarifa"))
                    break
                state = "Cargo" if exact < 0 else "Abono" if exact > 0 else "Tarifa cero"
            # Match the broker's ledger invariant: round the resulting balance,
            # then derive the actual cents posted, even for half-cent ties.
            after = (running + exact).quantize(CENT, rounding=ROUND_HALF_EVEN)
            delta = after - running
            rows.append(Cut(day, rule, utc, state, factor, rate, exact, delta, after))
            running = after
    ready = rows[-1].delta is not None
    return dict(rows=rows, ready=ready, initial=balance,
                total=running-balance if ready else None, final=running if ready else None)
