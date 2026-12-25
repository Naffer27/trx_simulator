"""
simulator/broker_monitoring.py
READ-ONLY broker intelligence and operational risk monitoring.

Rules (enforced by code review, not just by convention):
- No DB writes, no model mutations, no balance changes
- No automated liquidations, suspensions, or financial actions
- Pure aggregation and threshold detection for staff dashboards
- All public functions return JSON-serialisable dicts/lists
"""
import logging
import time as _t
from decimal import Decimal
from datetime import timedelta

from django.db.models import Sum, Count, Q, F, ExpressionWrapper, DecimalField as DjDecimal
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import (
    TradingAccount, Position, LedgerEntry, Trade,
    Deposit, WithdrawalRequest,
    MARGIN_ENGINE_TYPES, DD_ENGINE_TYPES,
)

log = logging.getLogger("simulator.monitoring")

# ── Operational alert thresholds ───────────────────────────────────────────────
MARGIN_WARN_PCT      = 200.0   # margin level (equity/margin_used %) — warn
MARGIN_CRIT_PCT      = 130.0   # margin level — critical (approaching stopout at 100%)
EQUITY_LOSS_WARN_PCT =  10.0   # equity loss vs initial — warn
EQUITY_LOSS_CRIT_PCT =  25.0   # equity loss vs initial — critical
CONC_WARN_PCT        =  25.0   # single-symbol net exposure > X% of total — concentration warning

_ZERO = Decimal("0")


def _f(v) -> float:
    """Safe float conversion for JSON output."""
    if v is None:
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# ─────────────────────────────────────────────────────────────────────────────
# 1. Exposure by symbol
# ─────────────────────────────────────────────────────────────────────────────
def symbol_exposure(account_scope="real", *, snapshot=None) -> list[dict]:
    """Live USD valuation from the shared engine; partial coverage is explicit."""
    from .reporting_scope import reporting_exposure
    book = snapshot if snapshot is not None else reporting_exposure(account_scope)
    counts = {(r['symbol'], r['side']): r['count'] for r in
        _positions(account_scope).values('symbol', 'side').annotate(count=Count('pk'))}
    result = []
    for sym, e in book.by_symbol.items():
        result.append({
            'symbol': sym, 'buy_qty': _f(e.long_quantity), 'sell_qty': _f(e.short_quantity),
            'buy_count': counts.get((sym, 'BUY'), 0), 'sell_count': counts.get((sym, 'SELL'), 0),
            'total_positions': e.position_count, 'net_qty': _f(e.net_quantity),
            'net_direction': 'LONG' if e.net_quantity > 0 else ('SHORT' if e.net_quantity < 0 else 'FLAT'),
            'buy_notional_usd': _f(e.long_notional), 'sell_notional_usd': _f(e.short_notional),
            'net_notional_usd': _f(e.net_notional), 'gross_notional_usd': _f(e.gross_notional),
            'concentration_pct': _f(e.concentration_pct),
            'unpriced_position_count': e.unpriced_position_count,
        })
    return sorted(result, key=lambda row: row['gross_notional_usd'], reverse=True)


def net_broker_exposure(account_scope="real") -> dict:
    """One coherent USD snapshot for legacy and current report fields."""
    from .reporting_scope import reporting_exposure
    risk01 = reporting_exposure(account_scope)
    exposures = symbol_exposure(account_scope, snapshot=risk01)
    return {
        "total_open_positions": risk01.open_position_count,
        "gross_long_notional": float(risk01.long_notional),
        "gross_short_notional": float(risk01.short_notional),
        "total_net_abs_notional": sum(abs(e['net_notional_usd']) for e in exposures),
        "symbol_count": risk01.symbol_count, "by_symbol": exposures,
        "risk01_gross_notional": float(risk01.gross_notional),
        "risk01_net_notional": float(risk01.net_notional),
        "risk01_long_notional": float(risk01.long_notional),
        "risk01_short_notional": float(risk01.short_notional),
        "risk01_broker_unrealized_counterparty_pnl": float(risk01.broker_unrealized_counterparty_pnl),
        "risk01_trader_unrealized_pnl": float(risk01.trader_unrealized_pnl),
        "risk01_pricing_coverage_pct": float(risk01.pricing_coverage_pct),
        "risk01_unpriced_position_count": risk01.unpriced_position_count,
        "frozen_symbols": risk01.market_closed_frozen_symbols,
        "missing_symbols": risk01.stale_or_missing_symbols,
        "risk01_by_symbol": [{"symbol": e.symbol, "net_quantity": float(e.net_quantity),
            "long_notional": float(e.long_notional), "short_notional": float(e.short_notional),
            "concentration_pct": float(e.concentration_pct),
            "unpriced_position_count": e.unpriced_position_count}
            for e in risk01.by_symbol.values()],
    }


# ─────────────────────────────────────────────────────────────────────────────
# 3. Risk concentration by trader
# ─────────────────────────────────────────────────────────────────────────────
def trader_risk_concentration(top_n: int | None = 20, account_scope="real", *, log_breaches=True) -> list[dict]:
    """
    Ranks active accounts by equity loss %.
    Logs threshold breaches except during periodic dashboard refreshes.
    Pass None for all accounts before counting breaches. Only trim the display list.
    """
    accounts = list(
        _accounts(account_scope)
        .filter(status="Activo", initial_balance__gt=0)
        .select_related("user")
        .values(
            "id", "user__username", "account_type", "tier", "phase",
            "balance", "equity", "initial_balance", "leverage",
        )
    )

    flagged = []
    for acc in accounts:
        initial = _f(acc["initial_balance"])
        equity  = _f(acc["equity"])
        balance = _f(acc["balance"])
        if initial <= 0:
            continue

        equity_loss_pct = max(0.0, (initial - equity) / initial * 100)
        unrealized_pnl  = equity - balance
        risk_level      = "ok"
        if equity_loss_pct >= EQUITY_LOSS_CRIT_PCT:
            risk_level = "critical"
        elif equity_loss_pct >= EQUITY_LOSS_WARN_PCT:
            risk_level = "warning"

        if log_breaches and risk_level == "critical":
            log.warning(
                "[risk.concentration] CRITICAL account_id=%d user=%s "
                "equity_loss=%.1f%% equity=%.2f initial=%.2f",
                acc["id"], acc["user__username"], equity_loss_pct, equity, initial,
            )
        elif log_breaches and risk_level == "warning":
            log.info(
                "[risk.concentration] WARNING account_id=%d user=%s equity_loss=%.1f%%",
                acc["id"], acc["user__username"], equity_loss_pct,
            )

        flagged.append({
            "account_id":       acc["id"],
            "username":         acc["user__username"] or "—",
            "account_type":     acc["account_type"],
            "tier":             acc["tier"] or "",
            "phase":            acc["phase"] or "",
            "initial_balance":  round(initial, 2),
            "balance":          round(balance, 2),
            "equity":           round(equity, 2),
            "unrealized_pnl":   round(unrealized_pnl, 2),
            "equity_loss_pct":  round(equity_loss_pct, 2),
            "leverage":         acc["leverage"],
            "risk_level":       risk_level,
        })

    flagged.sort(key=lambda x: x["equity_loss_pct"], reverse=True)
    return flagged if top_n is None else flagged[:top_n]


# ─────────────────────────────────────────────────────────────────────────────
# 4. Critical margin level accounts (RETAIL / ECN / STANDARD / DEMO / CRYPTO)
# ─────────────────────────────────────────────────────────────────────────────
def critical_margin_accounts(account_scope="real") -> list[dict]:
    """Read-only live margin using each position's stored contract and leverage.

    Equity is indicative at the reference mid, not a liquidation/execution quote.
    Missing prices, conversions or terms produce INCOMPLETE, never a green zero.
    All values in a row use that account's currency. No position/account is saved.
    """
    from . import crypto_runtime, margin_policy, pnl_engine
    from .broker_exposure import _resolve_symbol_prices
    positions = list(_positions(account_scope).filter(
        account__status="Activo", account__account_type__in=MARGIN_ENGINE_TYPES,
    ).select_related('account', 'account__user'))
    prices = _resolve_symbol_prices({p.symbol for p in positions})
    grouped = {}
    for pos in positions:
        acc = pos.account
        row = grouped.setdefault(acc.pk, {'account': acc, 'margin': _ZERO,
            'pnl': _ZERO, 'margin_missing': set(), 'price_missing': set(),
            'frozen': set(), 'count': 0})
        row['count'] += 1
        currency = acc.currency or 'USD'
        try:
            contract = Decimal(str(crypto_runtime.contract(pos)))
            leverage = crypto_runtime.position_leverage(pos, max(1, int(acc.leverage or 50)))
            if not contract.is_finite() or contract <= 0 or leverage <= 0:
                raise ValueError('Invalid execution terms')
            margin = pnl_engine.calculate_margin_notional_account_currency(
                pos.symbol, pos.avg_price, pos.qty, currency, contract_size=contract, allow_closed=True)
            if not margin.converted or margin.notional_account is None:
                row['margin_missing'].add(pos.symbol)
            else:
                row['margin'] += abs(margin.notional_account) / Decimal(leverage)
            price, state = prices.get(pos.symbol, (None, 'UNAVAILABLE'))
            if price is None:
                row['price_missing'].add(pos.symbol)
                continue
            pnl = pnl_engine.calculate_position_pnl(pos.side, pos.avg_price, price,
                pos.qty, pos.symbol, currency, contract_size=contract, allow_closed=True)
            if not pnl.converted or pnl.pnl_account is None:
                row['price_missing'].add(pos.symbol)
            else:
                row['pnl'] += pnl.pnl_account
                if state == 'MARKET_CLOSED_FROZEN': row['frozen'].add(pos.symbol)
        except (ValueError, TypeError, ArithmeticError, KeyError):
            row['margin_missing'].add(pos.symbol)
            row['price_missing'].add(pos.symbol)

    result = []
    for aid, row in grouped.items():
        # Operational warning bands supplement the contract, never change execution.
        acc = row['account']
        complete = not (row['margin_missing'] or row['price_missing'])
        equity = Decimal(str(acc.balance)) + row['pnl'] if complete else None
        margin = row['margin'] if not row['margin_missing'] else None
        level = equity / margin * 100 if complete and margin and margin > 0 else None
        call = float(acc.margin_call_level_snapshot or 100)
        stop = margin_policy.threshold(acc.stopout_level_snapshot)
        risk = ('incomplete' if level is None else 'critical' if level <= max(MARGIN_CRIT_PCT, stop)
                else 'warning' if level <= max(MARGIN_WARN_PCT, call) else 'ok')
        result.append({
            'account_id': aid, 'username': acc.user.username, 'account_type': acc.account_type,
            'currency': acc.currency or 'USD', 'open_positions': row['count'],
            'equity': float(equity) if equity is not None else None,
            'margin_call_pct': call, 'stopout_pct': stop,
            'recorded_equity': float(acc.equity),
            'margin_used': float(margin) if margin is not None else None,
            'margin_level_pct': float(level) if level is not None else None,
            'free_margin': float(equity - margin) if level is not None else None,
            'valuation_complete': complete and level is not None,
            'missing_symbols': sorted(row['margin_missing'] | row['price_missing']),
            'frozen_symbols': sorted(row['frozen']), 'risk_level': risk,
            # Compatibility names contain the same corrected values, never the old formula.
            'margin_used_approx': float(margin) if margin is not None else None,
            'margin_level_approx': float(level) if level is not None else None,
        })
    return sorted(result, key=lambda r: (r['risk_level'] != 'incomplete',
        r['margin_level_pct'] if r['margin_level_pct'] is not None else 0))


# ─────────────────────────────────────────────────────────────────────────────
# 5. Broker PnL summary
# ─────────────────────────────────────────────────────────────────────────────
def broker_pnl_summary(account_scope="real") -> dict:
    """
    Aggregated PnL and AUM metrics.
    Realized PnL sourced from LedgerEntry (REALIZED_PNL events).
    Unrealized PnL = Σ(equity - balance) across active accounts.

    BOOK-03 — realized_pnl_all_time/7d/24h below are TRADER-perspective
    (the raw, un-negated sum of trader LedgerEntry.EV_REALIZED — positive
    means traders collectively made money). BOOK-01 flagged this as a
    latent sign-inversion risk: nothing here previously computed the
    broker's own perspective, so a future caller treating these as
    "broker PnL" would show the exact wrong sign. broker_realized_pnl_*
    fields are added below, correctly signed via simulator/broker_pnl.py
    (the BOOK-03 single source of truth) — broker_monitoring no longer
    needs (or performs) any sign inversion of its own. The old fields are
    kept, unrenamed, for backward compatibility with any existing caller.
    """
    # Realized PnL — all time
    realized_all = (
        _ledger(account_scope)
        .filter(event_type=LedgerEntry.EV_REALIZED)
        .aggregate(total=Coalesce(Sum("amount"), _ZERO))
    )["total"]

    # Realized PnL — last 24h
    cutoff_24h = timezone.now() - timedelta(hours=24)
    realized_24h = (
        _ledger(account_scope)
        .filter(event_type=LedgerEntry.EV_REALIZED, created_at__gte=cutoff_24h)
        .aggregate(total=Coalesce(Sum("amount"), _ZERO))
    )["total"]

    # Realized PnL — last 7 days
    cutoff_7d = timezone.now() - timedelta(days=7)
    realized_7d = (
        _ledger(account_scope)
        .filter(event_type=LedgerEntry.EV_REALIZED, created_at__gte=cutoff_7d)
        .aggregate(total=Coalesce(Sum("amount"), _ZERO))
    )["total"]

    # Commission revenue
    commissions = (
        _ledger(account_scope)
        .filter(event_type=LedgerEntry.EV_COMMISSION)
        .aggregate(total=Coalesce(Sum("amount"), _ZERO))
    )["total"]

    # AUM from active accounts
    aum = _accounts(account_scope).filter(status="Activo").aggregate(
        count=Count("id"),
        total_balance=Coalesce(Sum("balance"),         _ZERO),
        total_equity=Coalesce(Sum("equity"),           _ZERO),
        total_initial=Coalesce(Sum("initial_balance"), _ZERO),
    )
    unrealized_pnl = _f(aum["total_equity"]) - _f(aum["total_balance"])

    # Deposit / withdrawal totals
    total_deposited = (
        Deposit.objects.filter(credited=True)
        .aggregate(total=Coalesce(Sum("amount_usd"), _ZERO))
    )["total"]
    total_withdrawn = (
        WithdrawalRequest.objects.filter(status=WithdrawalRequest.STATUS_COMPLETED)
        .aggregate(total=Coalesce(Sum("amount_usd"), _ZERO))
    )["total"]
    pending_deposits = (
        Deposit.objects.filter(credited=False)
        .aggregate(total=Coalesce(Sum("amount_usd"), _ZERO))
    )["total"]

    # BOOK-03 — correctly-signed broker-perspective figures, single source
    # of truth (simulator/broker_pnl.py, reads BrokerLedger.COUNTERPARTY_PNL
    # directly — never re-derives from LedgerEntry, never inverts a sign
    # locally). lifetime/24h use the shared period builder; "7d" here stays
    # a rolling 7-day window (matching realized_pnl_7d above) rather than
    # PERIOD_WEEK (calendar week) — same rolling semantics, not a change.
    from .broker_pnl import calculate_broker_pnl, PERIOD_LIFETIME, PERIOD_LAST_24H, PERIOD_CUSTOM
    broker_lifetime = calculate_broker_pnl(period=PERIOD_LIFETIME, account_scope=account_scope)
    broker_24h      = calculate_broker_pnl(period=PERIOD_LAST_24H, account_scope=account_scope)
    broker_7d       = calculate_broker_pnl(period=PERIOD_CUSTOM, start=cutoff_7d, end=None, account_scope=account_scope)

    return {
        "capital_flows_scope": "global_cash_not_trading_pnl",
        "realized_pnl_all_time": round(_f(realized_all),  2),
        "realized_pnl_7d":       round(_f(realized_7d),   2),
        "realized_pnl_24h":      round(_f(realized_24h),  2),
        "unrealized_pnl":        round(unrealized_pnl,    2),
        "commission_revenue":    round(_f(commissions),   2),
        "active_accounts":       aum["count"],
        "aum_balance_usd":       round(_f(aum["total_balance"]),  2),
        "aum_equity_usd":        round(_f(aum["total_equity"]),   2),
        "aum_initial_usd":       round(_f(aum["total_initial"]),  2),
        "total_deposited_usd":   round(_f(total_deposited), 2),
        "total_withdrawn_usd":   round(_f(total_withdrawn), 2),
        "pending_deposits_usd":  round(_f(pending_deposits), 2),
        # Broker-perspective (positive = broker gains), BOOK-03:
        "broker_realized_pnl_all_time": round(_f(broker_lifetime.broker_net_pnl), 2),
        "broker_realized_pnl_7d":       round(_f(broker_7d.broker_net_pnl), 2),
        "broker_realized_pnl_24h":      round(_f(broker_24h.broker_net_pnl), 2),
        "broker_fee_revenue_all_time":  round(_f(broker_lifetime.fee_revenue), 2),
        "broker_counterparty_pnl_all_time": round(_f(broker_lifetime.counterparty_pnl), 2),
        "broker_pnl_coverage_pct":      broker_lifetime.coverage_pct,
        "broker_pnl_historical_incomplete": broker_lifetime.historical_incomplete,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 6. Active position metrics
# ─────────────────────────────────────────────────────────────────────────────
def position_metrics(account_scope="real") -> dict:
    """
    Summary of all open positions by side, account type, and symbol.
    """
    total = _positions(account_scope).count()

    by_side = {
        r["side"]: {"count": r["count"], "total_qty": _f(r["total_qty"])}
        for r in _positions(account_scope)
        .values("side")
        .annotate(count=Count("id"), total_qty=Sum("qty"))
    }

    by_type = [
        {
            "account_type": r["account__account_type"],
            "count":        r["count"],
            "total_qty":    _f(r["total_qty"]),
        }
        for r in _positions(account_scope)
        .select_related("account")
        .values("account__account_type")
        .annotate(count=Count("id"), total_qty=Sum("qty"))
        .order_by("-count")
    ]

    top_symbols = [
        {
            "symbol":    r["symbol"],
            "count":     r["count"],
            "total_qty": _f(r["total_qty"]),
        }
        for r in _positions(account_scope)
        .values("symbol")
        .annotate(count=Count("id"), total_qty=Sum("qty"))
        .order_by("-count")[:10]
    ]

    return {
        "total_open":      total,
        "by_side":         by_side,
        "by_account_type": by_type,
        "top_symbols":     top_symbols,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 7. Account operational summary
# ─────────────────────────────────────────────────────────────────────────────
def account_summary(account_scope="real") -> dict:
    """
    Account counts by type and status. Active trader count (last 24h).
    """
    cutoff = timezone.now() - timedelta(hours=24)
    active_traders_24h = (
        _trades(account_scope)
        .filter(opened_at__gte=cutoff)
        .values("account_id")
        .distinct()
        .count()
    )
    by_status = list(
        _accounts(account_scope)
        .values("status")
        .annotate(count=Count("id"))
        .order_by("status")
    )
    by_type = list(
        _accounts(account_scope)
        .values("account_type", "status")
        .annotate(count=Count("id"))
        .order_by("account_type", "status")
    )
    total  = _accounts(account_scope).count()
    active = _accounts(account_scope).filter(status="Activo").count()

    # Violations / suspensions (recent)
    cutoff_48h = timezone.now() - timedelta(hours=48)
    recent_suspended = (
        _ledger(account_scope)
        .filter(event_type=LedgerEntry.EV_ADJUST, created_at__gte=cutoff_48h)
        .filter(meta__msg__icontains="suspendida")
        .count()
    )

    return {
        "total":               total,
        "active":              active,
        "active_traders_24h":  active_traders_24h,
        "recent_suspended_48h": recent_suspended,
        "by_status":           [{"status": r["status"], "count": r["count"]} for r in by_status],
        "by_type_status":      [
            {"account_type": r["account_type"], "status": r["status"], "count": r["count"]}
            for r in by_type
        ],
    }


# ─────────────────────────────────────────────────────────────────────────────
# 8. Alerts summary — threshold breaches across all sections
# ─────────────────────────────────────────────────────────────────────────────
def alerts_summary(
    concentration: list[dict],
    margin: list[dict],
    exposure: dict,
    errors=None,
) -> dict:
    """
    Cross-section alert counts — no DB queries, pure in-memory aggregation.
    """
    critical_margin = [m for m in margin       if m["risk_level"] == "critical"]
    warn_margin     = [m for m in margin       if m["risk_level"] == "warning"]
    critical_conc   = [c for c in concentration if c["risk_level"] == "critical"]
    warn_conc       = [c for c in concentration if c["risk_level"] == "warning"]
    conc_symbols    = [e for e in exposure.get("by_symbol", [])
                       if e.get("concentration_pct", 0) > CONC_WARN_PCT]

    incomplete_accounts = [m for m in margin if m['risk_level'] == 'incomplete']
    incomplete = bool(errors or incomplete_accounts or not exposure
        or exposure.get('risk01_unpriced_position_count', 0)
        or exposure.get('risk01_pricing_coverage_pct', 0) < 100)
    has_critical = bool(critical_margin or critical_conc)
    has_warning  = bool(warn_margin or warn_conc or conc_symbols)

    return {
        "overall_status":           "critical" if has_critical else ("incomplete" if incomplete else "warning" if has_warning else "ok"),
        "valuation_complete": not incomplete,
        "incomplete_margin_count": len(incomplete_accounts),
        "critical_margin_count":    len(critical_margin),
        "warning_margin_count":     len(warn_margin),
        "critical_equity_loss":     len(critical_conc),
        "warning_equity_loss":      len(warn_conc),
        "concentration_alerts":     len(conc_symbols),
        "critical_accounts":        [{"id": m["account_id"], "user": m["username"],
                                      "margin_level": m["margin_level_approx"]}
                                     for m in critical_margin],
    }


# ─────────────────────────────────────────────────────────────────────────────
# Full report
# ─────────────────────────────────────────────────────────────────────────────
def full_report(account_scope="real", *, polling=False) -> dict:
    """
    All broker monitoring sections in one call.
    Each section runs independently — failure in one does not block others.
    """
    from .reporting_scope import normalize_scope, ACCOUNT_SCOPES
    account_scope = normalize_scope(account_scope)
    def _timed(fn, *args, **kwargs):
        t0 = _t.monotonic()
        try:
            data = fn(*args, **kwargs)
            return data, round((_t.monotonic() - t0) * 1000, 1), None
        except Exception as exc:
            log.error("[broker_monitoring.full_report] section=%s error=%r", fn.__name__, exc, exc_info=True)
            return None, round((_t.monotonic() - t0) * 1000, 1), str(exc)

    t_start = _t.monotonic()

    pnl_data,    pnl_ms,    pnl_err    = _timed(broker_pnl_summary, account_scope=account_scope)
    exp_data,    exp_ms,    exp_err     = _timed(net_broker_exposure, account_scope=account_scope)
    pos_data,    pos_ms,    pos_err     = _timed(position_metrics, account_scope=account_scope)
    acc_data,    acc_ms,    acc_err     = _timed(account_summary, account_scope=account_scope)
    conc_data,   con_ms,    con_err     = _timed(trader_risk_concentration, top_n=None, account_scope=account_scope, log_breaches=not polling)
    marg_data,   marg_ms,   marg_err   = _timed(critical_margin_accounts, account_scope=account_scope)

    # RISK-03 — structured broker-wide alert engine, single source of
    # truth (simulator/broker_alerts.py). Additive: kept entirely
    # separate from the legacy `alerts` block above (which stays
    # margin/concentration-only, unchanged) rather than merged into it,
    # since the two use different severity/category vocabularies.
    from .broker_alerts import collect_risk_alerts
    broker_alerts_data, ba_ms, ba_err = _timed(
        lambda: [a.to_dict() for a in collect_risk_alerts()]
    )

    errors = {k: v for k, v in {
        "pnl": pnl_err, "exposure": exp_err, "positions": pos_err,
        "accounts": acc_err, "concentration": con_err, "margin": marg_err,
        "broker_alerts": ba_err,
    }.items() if v}

    alerts = alerts_summary(conc_data or [], marg_data or [], exp_data or {}, errors=errors)
    if not polling and alerts["overall_status"] == "critical":
        log.warning(
            "[broker_monitoring] CRITICAL STATE — "
            "critical_margin=%d critical_equity_loss=%d",
            alerts["critical_margin_count"], alerts["critical_equity_loss"],
        )

    return {
        "account_scope": account_scope, "scope_label": ACCOUNT_SCOPES[account_scope],
        "broker_alerts_scope": "global",
        "generated_at": timezone.now().isoformat(),
        "elapsed_ms":   round((_t.monotonic() - t_start) * 1000, 1),
        "section_ms":   {
            "pnl": pnl_ms, "exposure": exp_ms, "positions": pos_ms,
            "accounts": acc_ms, "concentration": con_ms, "margin": marg_ms,
            "broker_alerts": ba_ms,
        },
        "alerts":              alerts,
        "pnl":                 pnl_data,
        "exposure":            exp_data,
        "positions":           pos_data,
        "accounts":            acc_data,
        "concentration_risk":  conc_data[:20] if conc_data is not None else None,
        "critical_margin":     marg_data,
        # RISK-03 — structured alert list (simulator/broker_alerts.py),
        # ordered by severity. Separate from "alerts" above (legacy,
        # margin/concentration-only summary — untouched).
        "broker_alerts":       broker_alerts_data,
        "errors":              errors,
    }


def _accounts(scope):
    from .reporting_scope import scope_accounts
    return scope_accounts(TradingAccount.objects.all(), scope)


def _positions(scope):
    from .reporting_scope import scope_accounts
    return scope_accounts(Position.objects.all(), scope, "account__")


def _ledger(scope):
    from .reporting_scope import scope_accounts
    return scope_accounts(LedgerEntry.objects.all(), scope, "account__")


def _trades(scope):
    from .reporting_scope import scope_accounts
    return scope_accounts(Trade.objects.all(), scope, "account__")
