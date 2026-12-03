"""Ops — "Análisis de cuenta" (read-only).

Per-account performance page for staff, linked from the Ops "Cuentas del
alcance" table. SELECT only: no writes, no engine calls, no ledger access.
"""
from collections import OrderedDict
from decimal import Decimal

from django.http import Http404
from django.shortcuts import render

from django.utils import timezone

from .account_analytics import DURATION_BUCKETS, duration_bucket, max_drawdown, period_table
from .audit import log_audit, EV_ADMIN_VIEW
from django.db.models import Sum

from .models import InternalTransfer, Position, Trade, TradingAccount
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


def _fmt_duration(seconds):
    """Human duration like '2 h 05 min' or '45 s'."""
    if seconds is None:
        return "—"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} s"
    minutes, _ = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes:02d} min"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h"


def _avg(values):
    return (sum(values) / len(values)) if values else None


def build_funds_summary(account):
    """Net funds moved into the account from the wallet vs current balance.

    Reads completed InternalTransfer rows only. Accounts funded another way
    (e.g. demo accounts created with an initial balance) have no transfers.
    """
    qs = InternalTransfer.objects.filter(
        trading_account=account, status=InternalTransfer.ST_COMPLETED)
    funded = qs.filter(direction=InternalTransfer.DIR_TO_ACCOUNT).aggregate(t=Sum("amount"))["t"] or ZERO
    returned = qs.filter(direction=InternalTransfer.DIR_TO_WALLET).aggregate(t=Sum("amount"))["t"] or ZERO
    net = funded - returned
    has = qs.exists()
    balance = account.balance if account.balance is not None else ZERO
    return {
        "has_transfers": has,
        "funded": funded,
        "returned": returned,
        "net_funded": net,
        "balance": balance,
        "result_vs_funded": (balance - net) if has else None,
    }


def _funds_bars(funds, width=640, height=120, pad=8):
    """Two horizontal bars (net funded vs current balance) as SVG shapes."""
    if not funds["has_transfers"]:
        return []
    top = max(abs(funds["net_funded"]), abs(funds["balance"]), Decimal("0.01"))
    usable = width - 2 * pad - 120
    out = []
    for i, (label, val) in enumerate((("Aportado neto", funds["net_funded"]),
                                      ("Saldo actual", funds["balance"]))):
        w = max(float(abs(val) / top) * usable, 1.0)
        out.append({"label": label, "value": val, "y": pad + i * 50, "w": round(w, 1)})
    return out


def build_account_analysis(account):
    """Aggregate closed-trade statistics for one account (pure reads)."""
    closed = list(
        Trade.objects.filter(account=account, closed_at__isnull=False)
        .order_by("closed_at", "pk")
        .values("pk", "symbol", "trade_type", "lot_size", "entry_price", "exit_price",
                "profit_loss", "opened_at", "closed_at")
    )
    # Balance before the first closed trade: the account's initial balance, or
    # (when unset) current balance minus all closed P&L. Read-only estimate.
    pnl_sum = sum(((t["profit_loss"] or ZERO) for t in closed), ZERO)
    if account.initial_balance is not None:
        start_balance = account.initial_balance
    else:
        start_balance = (account.balance or ZERO) - pnl_sum
    total = ZERO
    wins = losses = 0
    best = worst = None
    by_symbol = OrderedDict()
    by_side = OrderedDict()
    by_weekday = OrderedDict((i, _bucket()) for i in range(7))
    by_hour = OrderedDict((i, _bucket()) for i in range(24))
    dur_all, dur_win, dur_loss = [], [], []
    points = []
    by_bucket = OrderedDict((label, _bucket()) for label, _ in DURATION_BUCKETS)
    by_cell = OrderedDict()
    win_sum = loss_sum = ZERO
    curve = []
    running = ZERO
    for t in closed:
        pl = t["profit_loss"] if t["profit_loss"] is not None else ZERO
        total += pl
        running += pl
        curve.append(running)
        if pl > 0:
            wins += 1
            win_sum += pl
        elif pl < 0:
            losses += 1
            loss_sum += pl
        if best is None or pl > best:
            best = pl
        if worst is None or pl < worst:
            worst = pl
        if t["opened_at"] is not None:
            secs = (t["closed_at"] - t["opened_at"]).total_seconds()
            if secs >= 0:
                dur_all.append(secs)
                points.append({"hours": secs / 3600.0, "profit": pl, "symbol": t["symbol"]})
                bb = by_bucket[duration_bucket(secs)]
                bb["n"] += 1
                bb["wins"] += 1 if pl > 0 else 0
                bb["profit"] += pl
                if pl > 0:
                    dur_win.append(secs)
                elif pl < 0:
                    dur_loss.append(secs)
        cell = by_cell.setdefault((t["closed_at"].weekday(), t["closed_at"].hour), _bucket())
        cell["n"] += 1
        cell["profit"] += pl
        for store, key in ((by_symbol, t["symbol"]), (by_side, t["trade_type"]),
                           (by_weekday, t["closed_at"].weekday()),
                           (by_hour, t["closed_at"].hour)):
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
        "by_hour": _finish((f"{k:02d}:00", v) for k, v in by_hour.items() if v["n"]),
        "duration_avg": _fmt_duration(_avg(dur_all)),
        "duration_avg_win": _fmt_duration(_avg(dur_win)),
        "duration_avg_loss": _fmt_duration(_avg(dur_loss)),
        "duration_count": len(dur_all),
        "avg_win": (win_sum / wins) if wins else ZERO,
        "avg_loss": (loss_sum / losses) if losses else ZERO,
        "points": points,
        "by_duration": _finish((k, v) for k, v in by_bucket.items() if v["n"]),
        "cells": [{"weekday": k[0], "hour": k[1], "n": v["n"], "profit": v["profit"]}
                  for k, v in by_cell.items()],
        "first_close": closed[0]["closed_at"] if closed else None,
        "last_close": closed[-1]["closed_at"] if closed else None,
        "start_balance": start_balance,
        "drawdown": max_drawdown(start_balance, [t["profit_loss"] for t in closed]),
        "periods": period_table(closed, start_balance, timezone.now()),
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
    funds = build_funds_summary(account)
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
        "funds": funds,
        "funds_bars": _funds_bars(funds),
        "scope": request.GET.get("account_scope", ""),
    }
    return render(request, "simulator/ops_account_detail.html", ctx)
