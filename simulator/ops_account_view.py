"""Ops — "Análisis de cuenta" (read-only).

Per-account performance page for staff, linked from the Ops "Cuentas del
alcance" table. SELECT only: no writes, no engine calls, no ledger access.
"""
from collections import OrderedDict
from decimal import Decimal

from django.http import Http404
from django.shortcuts import render

from .audit import log_audit, EV_ADMIN_VIEW
from .models import Position, Trade, TradingAccount
from .two_factor import staff_require_2fa

ZERO = Decimal("0")
WEEKDAYS = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]


def _bucket():
    return {"n": 0, "wins": 0, "profit": ZERO}


def _finish(rows):
    out = []
    for label, b in rows:
        n = b["n"]
        out.append({
            "label": label,
            "n": n,
            "wins": b["wins"],
            "win_rate": (Decimal(b["wins"]) * 100 / n) if n else ZERO,
            "profit": b["profit"],
        })
    return out


def build_account_analysis(account):
    """Aggregate closed-trade statistics for one account (pure reads)."""
    closed = list(
        Trade.objects.filter(account=account, closed_at__isnull=False)
        .order_by("closed_at", "pk")
        .values("pk", "symbol", "trade_type", "lot_size", "entry_price", "exit_price",
                "profit_loss", "opened_at", "closed_at")
    )
    total = ZERO
    wins = losses = 0
    best = worst = None
    by_symbol = OrderedDict()
    by_side = OrderedDict()
    by_weekday = OrderedDict((i, _bucket()) for i in range(7))
    curve = []
    running = ZERO
    for t in closed:
        pl = t["profit_loss"] if t["profit_loss"] is not None else ZERO
        total += pl
        running += pl
        curve.append(running)
        if pl > 0:
            wins += 1
        elif pl < 0:
            losses += 1
        if best is None or pl > best:
            best = pl
        if worst is None or pl < worst:
            worst = pl
        for store, key in ((by_symbol, t["symbol"]), (by_side, t["trade_type"]),
                           (by_weekday, t["closed_at"].weekday())):
            b = store.setdefault(key, _bucket())
            b["n"] += 1
            b["wins"] += 1 if pl > 0 else 0
            b["profit"] += pl
    n = len(closed)
    return {
        "closed_count": n,
        "wins": wins,
        "losses": losses,
        "win_rate": (Decimal(wins) * 100 / n) if n else ZERO,
        "total_profit": total,
        "average_profit": (total / n) if n else ZERO,
        "best": best if best is not None else ZERO,
        "worst": worst if worst is not None else ZERO,
        "by_symbol": _finish(sorted(by_symbol.items(), key=lambda kv: -kv[1]["n"])),
        "by_side": _finish(by_side.items()),
        "by_weekday": _finish((WEEKDAYS[k], v) for k, v in by_weekday.items() if v["n"]),
        "curve": curve,
        "recent": list(reversed(closed))[:50],
    }


def _curve_points(curve, width=640, height=160, pad=8):
    """Polyline points for an inline SVG of cumulative closed P&L."""
    if len(curve) < 2:
        return ""
    lo, hi = min(curve + [ZERO]), max(curve + [ZERO])
    span = (hi - lo) or Decimal(1)
    step = (width - 2 * pad) / (len(curve) - 1)
    pts = []
    for i, v in enumerate(curve):
        x = pad + i * step
        y = pad + (height - 2 * pad) * float((hi - v) / span)
        pts.append(f"{x:.1f},{y:.1f}")
    return " ".join(pts)


@staff_require_2fa
def ops_account_detail_view(request, account_id):
    account = (TradingAccount.objects.select_related("user")
               .filter(pk=account_id).first())
    if account is None:
        raise Http404("Cuenta no encontrada")
    log_audit(request, EV_ADMIN_VIEW, f"Staff accessed ops account analysis #{account.pk}")

    analysis = build_account_analysis(account)
    open_positions = list(
        Position.objects.filter(account=account)
        .order_by("-pk")
        .values("pk", "symbol", "side", "qty", "avg_price", "sl", "tp")
    )
    ctx = {
        "account": account,
        "username": account.user.username if account.user_id else "—",
        "a": analysis,
        "open_positions": open_positions,
        "curve_points": _curve_points(analysis["curve"]),
        "scope": request.GET.get("account_scope", ""),
    }
    return render(request, "simulator/ops_account_detail.html", ctx)
