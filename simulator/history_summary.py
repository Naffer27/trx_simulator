"""Helpers puros (solo lectura) para la pantalla /history/ (Análisis).

No tocan saldos, ledger ni motor: solo arman datos de presentación a partir
de Trades ya cerrados.
"""
from decimal import Decimal

ZERO = Decimal("0.00")


def duration_label(opened_at, closed_at):
    """'5 min', '2 h 27 min', '1 d 3 h'. '' si falta alguna fecha."""
    if not opened_at or not closed_at:
        return ""
    secs = int((closed_at - opened_at).total_seconds())
    if secs < 0:
        return ""
    mins = secs // 60
    if mins < 60:
        return f"{max(mins, 1)} min"
    hours, m = divmod(mins, 60)
    if hours < 24:
        return f"{hours} h {m} min" if m else f"{hours} h"
    days, h = divmod(hours, 24)
    return f"{days} d {h} h" if h else f"{days} d"


def cumulative_pnl(trades):
    """P&L acumulado en orden cronológico (más viejo primero)."""
    ordered = sorted(
        (t for t in trades if t.profit_loss is not None),
        key=lambda t: t.closed_at or t.opened_at,
    )
    total, out = ZERO, []
    for t in ordered:
        total += t.profit_loss
        out.append(total)
    return out


def sparkline(values, w=560, h=120, pad=6):
    """Puntos SVG para la curva acumulada. None si hay menos de 2 puntos."""
    if len(values) < 2:
        return None
    vals = [float(v) for v in values]
    lo, hi = min(vals + [0.0]), max(vals + [0.0])
    span = (hi - lo) or 1.0
    n = len(vals) - 1

    def y(v):
        return pad + (h - 2 * pad) * (hi - v) / span

    pts = [(pad + (w - 2 * pad) * i / n, y(v)) for i, v in enumerate(vals)]
    line = " ".join(f"{x:.1f},{yy:.1f}" for x, yy in pts)
    area = f"{pts[0][0]:.1f},{h - pad} {line} {pts[-1][0]:.1f},{h - pad}"
    return {
        "w": w, "h": h, "line": line, "area": area,
        "zero_y": round(y(0.0), 1),
        "end_x": round(pts[-1][0], 1), "end_y": round(pts[-1][1], 1),
        "up": vals[-1] >= 0,
    }


def price_label(v, max_dec=5):
    """Precio sin ceros finales: 79775.090000 -> '79,775.09'; 1.12117 -> '1.12117'."""
    if v is None:
        return ""
    d = Decimal(v).quantize(Decimal(1).scaleb(-max_dec))
    txt = f"{d:,.{max_dec}f}".rstrip("0").rstrip(".")
    return txt


def money_label(v, signed=True):
    """'+$64.20' / '−$13.35' (signo antes del $)."""
    if v is None:
        return ""
    d = Decimal(v)
    sign = "+" if d > 0 and signed else ("−" if d < 0 else "")
    return f"{sign}${abs(d):,.2f}"


def trade_rows(trades):
    """Filas listas para la tabla: trade + duración + si fue ganadora."""
    out = []
    for t in trades:
        pl = t.profit_loss
        out.append({
            "t": t,
            "duration": duration_label(t.opened_at, t.closed_at),
            "entry": price_label(t.entry_price),
            "exit": price_label(t.exit_price) if t.exit_price else "",
            "pnl": money_label(t.profit_loss),
            "win": bool(pl and pl > 0),
        })
    return out


def extreme_trades(trades):
    """(mejor, peor) trade con P&L, o (None, None)."""
    with_pl = [t for t in trades if t.profit_loss is not None]
    if not with_pl:
        return None, None
    return (max(with_pl, key=lambda t: t.profit_loss),
            min(with_pl, key=lambda t: t.profit_loss))
