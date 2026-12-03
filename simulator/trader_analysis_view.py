"""Trader-facing "Análisis avanzado" page (read-only).

Shows the logged-in trader ONLY the data of their own active account, with
the same calculations staff see in Ops (account_analytics / ops_account_view).
SELECT only: no writes, no engine calls, no ledger access.
"""
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from .ops_account_view import build_account_analysis, build_funds_summary

ZERO = Decimal("0")


def _line_points(values, width=640, height=180, pad=10):
    """Polyline points for a value series, scaled to its own min/max."""
    if len(values) < 2:
        return "", None
    lo, hi = min(values), max(values)
    span = (hi - lo) or Decimal(1)
    step = (width - 2 * pad) / (len(values) - 1)
    pts = []
    for i, v in enumerate(values):
        x = pad + i * step
        y = pad + (height - 2 * pad) * float((hi - v) / span)
        pts.append(f"{x:.1f},{y:.1f}")
    return " ".join(pts), (lo, hi)


def _baseline_y(value, bounds, height=180, pad=10):
    if not bounds:
        return None
    lo, hi = bounds
    if value < lo or value > hi:
        return None
    span = (hi - lo) or Decimal(1)
    return round(pad + (height - 2 * pad) * float((hi - value) / span), 1)


def _bars(rows):
    """Add a 0-100 width and sign to each row, relative to the largest |profit|."""
    top = max((abs(r["profit"]) for r in rows), default=ZERO) or Decimal(1)
    return [dict(r, width=round(float(abs(r["profit"]) / top) * 100, 1),
                 positive=r["profit"] >= 0) for r in rows]


@login_required
def trader_analysis_view(request):
    from .views import _resolve_account  # lazy: views is a large module

    account = _resolve_account(request)
    if not account:
        return redirect("simulator:accounts")

    a = build_account_analysis(account)
    funds = build_funds_summary(account)

    start = a["start_balance"]
    balances = [start + c for c in a["curve"]]
    points, bounds = _line_points(balances)
    ctx = {
        "account": account,
        "a": a,
        "funds": funds,
        "balance_points": points,
        "baseline_y": _baseline_y(start, bounds),
        "bars_symbol": _bars(a["by_symbol"]),
        "bars_side": _bars(a["by_side"]),
        "bars_hour": _bars(a["by_hour"]),
        "bars_weekday": _bars(a["by_weekday"]),
        "active_section": "analysis_pro",
    }
    return render(request, "simulator/trader_analysis.html", ctx)
