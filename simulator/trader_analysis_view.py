"""Trader-facing "Análisis avanzado" page (read-only).

Shows the logged-in trader ONLY the data of their own active account, with
the same calculations staff see in Ops (account_analytics / ops_account_view).
SELECT only: no writes, no engine calls, no ledger access. Charts are drawn
as server-rendered SVG from simulator/svg_charts.py.
"""
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from . import svg_charts as sc
from .ops_account_view import build_account_analysis, build_funds_summary

ZERO = Decimal("0")

DAYS = {
    "es": ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"],
    "en": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
}
DAYS_LONG_ES_TO_EN = {
    "Lunes": "Monday", "Martes": "Tuesday", "Miércoles": "Wednesday",
    "Jueves": "Thursday", "Viernes": "Friday", "Sábado": "Saturday", "Domingo": "Sunday",
}
BUCKET_EN = {"1 d - 1 sem": "1 d - 1 wk", "> 1 sem": "> 1 wk"}
WIDE = 1100  # viewBox width for full-width charts (keeps text size consistent)
PERIOD_EN = {"Día": "Day", "Semana": "Week", "Mes": "Month", "Trimestre": "Quarter", "Año": "Year"}
SIDE_COLORS = {"BUY": "#4062c4", "SELL": "#cc4a28"}


def _lang(request):
    value = request.COOKIES.get(settings.LANGUAGE_COOKIE_NAME, "es")
    return value if value in ("es", "en") else "es"


def _bars(rows):
    """Add a 0-100 width and sign to each row, relative to the largest |profit|."""
    top = max((abs(r["profit"]) for r in rows), default=ZERO) or Decimal(1)
    return [dict(r, width=round(float(abs(r["profit"]) / top) * 100, 1),
                 positive=r["profit"] >= 0) for r in rows]


def _items(rows, key):
    return [{"label": r["label"], "value": r[key]} for r in rows]


def build_charts(a, funds, lang):
    """Chart specs for the page, from the shared analysis dict."""
    start = a["start_balance"]
    balances = [start + c for c in a["curve"]]
    x_labels = []
    if a["first_close"] and a["last_close"]:
        x_labels = [a["first_close"].strftime("%Y/%m/%d"), a["last_close"].strftime("%Y/%m/%d")]
    reference = funds["net_funded"] if funds["has_transfers"] else start
    balance = sc.area(balances, x_labels, baseline=reference, w=WIDE)

    by_bucket = [dict(r, label=BUCKET_EN.get(r["label"], r["label"]) if lang == "en" else r["label"])
                 for r in a["by_duration"]]
    summary = [
        {"label": "Best" if lang == "en" else "Mejor", "value": a["best"]},
        {"label": "Worst" if lang == "en" else "Peor", "value": a["worst"]},
        {"label": "Avg" if lang == "en" else "Prom", "value": a["average_profit"]},
    ]
    wl = [
        {"label": "Winners" if lang == "en" else "Ganadoras", "value": a["wins"], "color": "#4062c4"},
        {"label": "Losers" if lang == "en" else "Perdedoras", "value": a["losses"], "color": "#cc4a28"},
    ]
    return {
        "balance": balance,
        "reference_label": ("Net funded" if lang == "en" else "Aportado neto") if funds["has_transfers"]
        else ("Starting balance" if lang == "en" else "Balance inicial"),
        "summary": sc.columns(summary),
        "market_profit": sc.columns(_items(a["by_symbol"], "profit")),
        "market_count": sc.donut(_items(a["by_symbol"], "n")),
        "wl_donut": sc.donut(wl),
        "wl_avg": sc.columns([
            {"label": "Avg win" if lang == "en" else "Prom. ganadora", "value": a["avg_win"]},
            {"label": "Avg loss" if lang == "en" else "Prom. perdedora", "value": a["avg_loss"]},
        ]),
        "side_donut": sc.donut([dict(i, color=SIDE_COLORS.get(i["label"]))
                                for i in _items(a["by_side"], "n")]),
        "side_profit": sc.columns([dict(i, color=SIDE_COLORS.get(i["label"]))
                                   for i in _items(a["by_side"], "profit")]),
        "dur_donut": sc.donut(_items(by_bucket, "n")),
        "dur_profit": sc.columns(_items(by_bucket, "profit")),
        "scatter": sc.scatter(a["points"]),
        "bubbles": sc.bubbles(a["cells"], DAYS[lang], w=WIDE),
    }


def build_gauges(a):
    """Three dial values: win rate, max drawdown (% of peak) and profit factor."""
    gross_win = sum((p["profit"] for p in a["points"] if p["profit"] > 0), ZERO)
    gross_loss = -sum((p["profit"] for p in a["points"] if p["profit"] < 0), ZERO)
    if gross_loss > 0:
        pf = gross_win / gross_loss
    else:
        pf = None
    dd_pct = a["drawdown"]["pct"]
    return {
        "win": sc.gauge(a["win_rate"]),
        "dd": sc.gauge(dd_pct if dd_pct is not None else 0),
        "dd_pct": dd_pct,
        "pf": sc.gauge(min(float(pf), 2.0) / 2 * 100) if pf is not None else sc.gauge(100 if gross_win > 0 else 0),
        "pf_value": pf,
        "gross_win": gross_win,
        "gross_loss": gross_loss,
    }


@login_required
def trader_analysis_view(request):
    from .views import _resolve_account  # lazy: views is a large module

    account = _resolve_account(request)
    if not account:
        return redirect("simulator:accounts")

    lang = _lang(request)
    a = build_account_analysis(account)
    funds = build_funds_summary(account)

    weekday_rows = a["by_weekday"]
    if lang == "en":
        weekday_rows = [dict(r, label=DAYS_LONG_ES_TO_EN.get(r["label"], r["label"]))
                        for r in weekday_rows]
    periods = a["periods"]
    if lang == "en":
        periods = [dict(r, label=PERIOD_EN.get(r["label"], r["label"])) for r in periods]
    ctx = {
        "account": account,
        "a": a,
        "periods": periods,
        "funds": funds,
        "charts": build_charts(a, funds, lang),
        "gauges": build_gauges(a),
        "bars_weekday": _bars(weekday_rows),
        "bars_hour": _bars(a["by_hour"]),
        "active_section": "analysis_pro",
    }
    return render(request, "simulator/trader_analysis.html", ctx)
