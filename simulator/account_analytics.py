"""Shared account-analytics calculations (pure functions, read-only).

No database access and no writes: callers pass already-fetched closed-trade
rows. Used by the Ops "Análisis de cuenta" page, and meant to be reused by
the trader-facing analysis page so both always show the same figures.

Drawdown is measured on the balance curve built from closed trades only:
    balance_t = start_balance + cumulative closed P&L
It does not include deposits or withdrawals (those are not trades).
"""
from datetime import timedelta
from decimal import Decimal

ZERO = Decimal("0")
HUNDRED = Decimal("100")

# (label, days) — a trade counts for a period when closed within the last N days.
PERIODS = (("Día", 1), ("Semana", 7), ("Mes", 30), ("Trimestre", 90), ("Año", 365))


def max_drawdown(start_balance, pnls):
    """Largest peak-to-trough fall of the balance curve.

    start_balance: balance before the first trade (Decimal or None).
    pnls: iterable of closed-trade results in closing order.
    Returns {"abs": Decimal, "pct": Decimal | None}. pct is None when the
    peak is not positive (a percentage would be meaningless).
    """
    balance = Decimal(start_balance) if start_balance is not None else ZERO
    peak = balance
    worst_abs = ZERO
    worst_pct = ZERO
    pct_defined = True
    for pl in pnls:
        balance += pl if pl is not None else ZERO
        if balance > peak:
            peak = balance
        fall = peak - balance
        if fall > worst_abs:
            worst_abs = fall
        if peak > 0:
            pct = fall * HUNDRED / peak
            if pct > worst_pct:
                worst_pct = pct
        elif fall > 0:
            pct_defined = False
    return {"abs": worst_abs, "pct": worst_pct if (pct_defined or worst_pct > 0) else None}


def _stats(rows):
    wins = sum(1 for r in rows if (r["profit_loss"] or ZERO) > 0)
    losses = sum(1 for r in rows if (r["profit_loss"] or ZERO) < 0)
    n = len(rows)
    return {
        "n": n,
        "wins": wins,
        "losses": losses,
        "win_rate": (Decimal(wins) * HUNDRED / n) if n else ZERO,
        "profit": sum(((r["profit_loss"] or ZERO) for r in rows), ZERO),
    }


def period_table(closed_rows, start_balance, now):
    """Total + Día/Semana/Mes/Trimestre/Año rows.

    closed_rows: dicts with "profit_loss" and "closed_at", ordered by close.
    Each period's drawdown starts from the balance at the start of that
    window (start_balance + P&L of trades closed before it).
    """
    base = Decimal(start_balance) if start_balance is not None else ZERO
    out = []
    windows = [("Total", None)] + [(label, now - timedelta(days=d)) for label, d in PERIODS]
    for label, since in windows:
        if since is None:
            rows, window_start = closed_rows, base
        else:
            rows = [r for r in closed_rows if r["closed_at"] >= since]
            before = sum(((r["profit_loss"] or ZERO) for r in closed_rows
                          if r["closed_at"] < since), ZERO)
            window_start = base + before
        s = _stats(rows)
        dd = max_drawdown(window_start, [r["profit_loss"] for r in rows])
        s.update({"label": label, "dd_abs": dd["abs"], "dd_pct": dd["pct"]})
        out.append(s)
    return out


# Duration buckets (label, upper bound in seconds; None = no upper bound).
DURATION_BUCKETS = (
    ("< 30 min", 30 * 60),
    ("30-60 min", 60 * 60),
    ("1-2 h", 2 * 3600),
    ("2-8 h", 8 * 3600),
    ("8-24 h", 24 * 3600),
    ("1 d - 1 sem", 7 * 86400),
    ("> 1 sem", None),
)


def duration_bucket(seconds):
    """Label of the duration bucket a trade length falls into."""
    for label, upper in DURATION_BUCKETS:
        if upper is None or seconds < upper:
            return label
    return DURATION_BUCKETS[-1][0]
