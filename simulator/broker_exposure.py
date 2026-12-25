# simulator/broker_exposure.py
"""
B-BOOK-USD-20261127 — current valuation uses pnl_engine's base/quote-aware
USD conversion for both notional and margin. Stored execution terms remain
unchanged. Failed conversion or PnL counts as unpriced; it is never zero profit
with full coverage. The prior-art notes below describe the historical audit.

RISK-01 — single source of truth for the broker's LIVE open-position risk
and exposure. Companion to simulator/broker_pnl.py (BOOK-03, which covers
REALIZED broker economics from BrokerLedger); this module covers the
UNREALIZED side, read directly from currently-open Position rows.

── FASE 1 audit — prior art and inconsistencies found ──────────────────
Before this module, exposure/notional was computed in FOUR different
places, two of them with a real bug:

  1. exposure_engine.py::compute_live_analytics() — notional =
     qty * price * contract_size (CORRECT), price from FeedManager/REST/
     base_price cascading fallback (silent — never reports "no price").
  2. broker_monitoring.py::symbol_exposure()/net_broker_exposure() —
     notional = qty * price, MISSING contract_size. For any instrument
     with contract_size != 1 (every FX pair here is 100000) this
     understates notional by orders of magnitude. Uses avg_price (entry),
     never a current price.
  3. admin.py::dealing_desk_view — qty-only (long_qty/short_qty/net_qty
     per symbol), no notional, no price, no broker PnL at all.
  4. snapshots.py::_position_data() (feeds take_snapshots_task ->
     BrokerEquitySnapshot.gross_long_usd/gross_short_usd/net_exposure_usd,
     which the Broker Control Center's "ops" KPIs read) — notional =
     qty * price, ALSO missing contract_size, despite a comment claiming
     "per exposure_engine convention" (it is not). net_exposure_usd there
     is abs(gross_long - gross_short) — unsigned, a third convention
     versus exposure_engine's signed total_long - total_short.

None of the four exposes pricing coverage (whether the "current price"
used was actually fresh, or a stale/fallback value). None of the four is
touched or altered by this module — RISK-01 is additive: it creates the
correct, fully-labeled engine and (FASE 8) wires NEW, separately-named
fields into broker_monitoring.py and the Broker Control Center, without
changing what those old fields/snapshot rows already compute. The
snapshots.py contract_size bug is a real, pre-existing defect but rewriting
a scheduled task that writes historical time-series rows is a bigger,
separately-scoped change — flagged in the RISK-01 ENTREGA as a follow-up,
not fixed here.

── FASE 2 definitions ───────────────────────────────────────────────────
    signed_quantity   = +qty for BUY, -qty for SELL
    gross_quantity    = sum(abs(qty)) across all open positions in scope
    net_quantity      = sum(signed_quantity)
    long_quantity     = sum(qty where side == BUY)
    short_quantity    = sum(qty where side == SELL)   (reported positive)
    notional_exposure = qty * reference_price * contract_size
    gross_notional    = sum(abs(notional_exposure))
    net_notional      = sum(signed notional_exposure)
    trader_unrealized_pnl            = sum of each position's own
                                        pnl_engine-computed unrealized PnL
                                        (USD reporting currency, Decimal)
    broker_unrealized_counterparty_pnl = -trader_unrealized_pnl
        (positive = broker gains, negative = broker loses — same
        perspective convention as BOOK-03's broker_pnl.py)

Never mixed together: notional, margin_used, trader equity, broker PnL,
and lot size (qty) are always separate fields, never folded into a single
ambiguous number.

── FASE 4 — reference price policy (explicit, no silent fallback) ──────
The reference price for notional/unrealized-PnL purposes is the FeedManager
in-process mid price (`get_feed_manager().last_price(symbol)`), used ONLY
if `has_price(symbol)` is True (fresh within the shared cache TTL — the
same PANEL-02 freshness gate already used to guard real order-open
decisions; no new threshold invented here). If a symbol has no fresh
price, every open position on that symbol is counted in
`unpriced_position_count` and EXCLUDED from notional/PnL sums — never
priced from avg_price (entry) or any other fallback. This is a stricter
policy than exposure_engine.py's cascading fallback (finding #1 above);
existing callers of exposure_engine are unaffected (untouched).
This module does not use bid/ask differentiated by side — one reference
mid price per symbol, same simplification exposure_engine.py already
makes (real execution price differentiation belongs to
consumers.py:exec_price(), not a portfolio-level exposure aggregator).

── GOLDEN-WEEKEND-RISK-01 — MARKET_CLOSED_FROZEN valuation ──────────────
A symbol with no fresh live price is no longer automatically "unpriced".
_resolve_symbol_prices() below distinguishes FOUR states per symbol:
  FRESH                — has_price() True, live mid used.
  MARKET_CLOSED_FROZEN — no fresh price, but the symbol's market session
                         (market_data.sessions.service
                         .evaluate_market_session_for_symbol) resolves to
                         OrderPolicy.MARKET_CLOSED (WEEKEND/HOLIDAY/
                         MAINTENANCE/CLOSED) AND a durable
                         LastKnownMarketPrice row exists with a
                         recognized source — its .mid is used, counted
                         as PRICED (included in notional/coverage).
  STALE                — no fresh price, session is anything else (OPEN,
                         PRE_MARKET, AFTER_HOURS, UNKNOWN) — a live feed
                         failure during tradeable hours, or session
                         uncertainty. Unpriced, fail-closed, unchanged
                         from pre-existing behavior.
  UNAVAILABLE          — session is MARKET_CLOSED but no valid durable
                         row exists (or its source isn't recognized).
                         Unpriced, fail-closed — never fabricated.
LastKnownMarketPrice is consulted ONLY when the session is confirmed
MARKET_CLOSED — never as a generic fallback for a stale/broken feed
during open market hours. See Design Lock GOLDEN-WEEKEND-RISK-01.

── FASE 3 source of truth ───────────────────────────────────────────────
Position (currently open only) is the sole input for quantity/notional/
unrealized PnL. margin_used mirrors consumers.py::_margin_used_total()'s
exact formula (entry avg_price, per-position leverage cap) — read-only
here, the real margin calculation in consumers.py is not touched.
"""

from . import crypto_runtime as crypto_terms
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from django.utils import timezone

from .models import Position, TradingAccount

_ZERO = Decimal("0")


# ─────────────────────────────────────────────────────────────────────────
# O.6c-1 — risk_scope foundation.
#
# TradingAccount.account_type values that represent REAL financial risk
# for Money Broker (wallet-funded, real client money), per the approved
# O.6c-1 business decision:
#   - DEMO is excluded: simulated balance, no wallet debit at creation
#     (see views.py::create_account_view — "Demo accounts: no wallet
#     debit, uses product.default_balance"). Not real broker risk.
#   - CHALLENGE is excluded: evaluation/simulation (DD_ENGINE_TYPES).
#     Its balance/P&L does not represent real broker exposure. The
#     CHALLENGE_FEE a client pays IS real revenue, but that is a
#     BrokerLedger/broker_pnl.py concern, not a Position-exposure one —
#     out of scope for this module (see O.6c-1 report).
#   - FUNDED is ALSO excluded — not because it is simulated, but because
#     whether funded-account payouts are financed with real broker
#     capital is an explicit, unmade business decision (O.6c report,
#     "decisiones de negocio pendientes", item 1). Never assumed here.
#   - RETAIL/ECN/STANDARD/CRYPTO are included: the four non-demo product
#     types created via the real-money path in create_account_view
#     (wallet -> transfer_to_account, amount >= product.min_deposit).
#
# Single, reusable definition — not duplicated per-module. If broker_risk.py
# or broker_pnl.py ever need this same scope, they should import it from
# here rather than re-deriving their own account_type set.
REAL_MONEY_ACCOUNT_TYPES = frozenset({"RETAIL", "ECN", "STANDARD", "CRYPTO"})

RISK_SCOPE_REAL = "real"
RISK_SCOPE_DEMO = "demo"
_VALID_RISK_SCOPES = frozenset({RISK_SCOPE_REAL, RISK_SCOPE_DEMO})


def _d(v) -> Decimal:
    return v if isinstance(v, Decimal) else Decimal(str(v))


def signed_quantity(side: str, qty: Decimal) -> Decimal:
    """BUY -> +qty, SELL -> -qty. Pure, no I/O."""
    qty = _d(qty)
    return qty if str(side).upper() == "BUY" else -qty


# ─────────────────────────────────────────────────────────────────────────
# FASE 3 — breakdown contracts
# ─────────────────────────────────────────────────────────────────────────
@dataclass
class SymbolExposureBreakdown:
    symbol: str
    position_count: int = 0
    long_quantity: Decimal = _ZERO
    short_quantity: Decimal = _ZERO
    gross_quantity: Decimal = _ZERO
    net_quantity: Decimal = _ZERO
    long_notional: Decimal = _ZERO
    short_notional: Decimal = _ZERO
    gross_notional: Decimal = _ZERO
    net_notional: Decimal = _ZERO
    trader_unrealized_pnl: Decimal = _ZERO
    broker_unrealized_counterparty_pnl: Decimal = _ZERO
    priced_position_count: int = 0
    unpriced_position_count: int = 0
    concentration_pct: Decimal = _ZERO


@dataclass
class AccountExposureBreakdown:
    account_id: int
    position_count: int = 0
    long_quantity: Decimal = _ZERO
    short_quantity: Decimal = _ZERO
    gross_quantity: Decimal = _ZERO
    net_quantity: Decimal = _ZERO
    long_notional: Decimal = _ZERO
    short_notional: Decimal = _ZERO
    gross_notional: Decimal = _ZERO
    net_notional: Decimal = _ZERO
    trader_unrealized_pnl: Decimal = _ZERO
    broker_unrealized_counterparty_pnl: Decimal = _ZERO
    margin_used: Decimal = _ZERO
    priced_position_count: int = 0
    unpriced_position_count: int = 0


@dataclass
class BrokerExposureBreakdown:
    """Perspective: positive broker_unrealized_counterparty_pnl means the
    broker is currently ahead (traders collectively underwater); negative
    means the broker is currently behind. Mirrors BOOK-03's broker_pnl.py
    sign convention exactly (never inverted between modules — see FASE 7)."""
    open_position_count: int = 0
    account_count: int = 0
    symbol_count: int = 0

    long_quantity: Decimal = _ZERO
    short_quantity: Decimal = _ZERO
    gross_quantity: Decimal = _ZERO
    net_quantity: Decimal = _ZERO

    long_notional: Decimal = _ZERO
    short_notional: Decimal = _ZERO
    gross_notional: Decimal = _ZERO
    net_notional: Decimal = _ZERO

    trader_unrealized_pnl: Decimal = _ZERO
    broker_unrealized_counterparty_pnl: Decimal = _ZERO
    margin_used: Decimal = _ZERO

    concentration_by_symbol: dict = field(default_factory=dict)   # {symbol: Decimal pct}
    largest_symbol: "str | None" = None
    largest_symbol_gross_notional: Decimal = _ZERO
    top_symbols: list = field(default_factory=list)               # [(symbol, gross_notional), ...] desc

    # FASE 4 — pricing coverage (never silently fabricated)
    priced_position_count: int = 0
    unpriced_position_count: int = 0
    pricing_coverage_pct: Decimal = Decimal("100.00")
    stale_or_missing_symbols: list = field(default_factory=list)

    # GOLDEN-WEEKEND-RISK-01 — per-symbol pricing-state observability.
    # fresh_symbols/market_closed_frozen_symbols together account for every
    # PRICED symbol; stale_symbols/unavailable_symbols together account for
    # every symbol in stale_or_missing_symbols (kept unchanged above, for
    # backward compatibility with existing callers/tests).
    fresh_symbols: list = field(default_factory=list)
    market_closed_frozen_symbols: list = field(default_factory=list)
    stale_symbols: list = field(default_factory=list)
    unavailable_symbols: list = field(default_factory=list)

    # Per-symbol / per-account detail
    by_symbol: dict = field(default_factory=dict)     # {symbol: SymbolExposureBreakdown}
    by_account: dict = field(default_factory=dict)    # {account_id: AccountExposureBreakdown}

    # Filters actually applied — echoed back so a caller can't mistake a
    # filtered breakdown for the whole book.
    account_id: "int | None" = None
    account_ids: "list | None" = None
    symbol: "str | None" = None
    account_type: "str | None" = None
    status: "str | None" = None
    trader_class: "str | None" = None
    risk_scope: "str | None" = None

    generated_at: "datetime | None" = None


# ─────────────────────────────────────────────────────────────────────────
# Price lookup — explicit coverage, never a silent fallback (FASE 4)
# ─────────────────────────────────────────────────────────────────────────
def _resolve_symbol_prices(symbols: set) -> dict:
    """
    GOLDEN-WEEKEND-RISK-01 — per-symbol price resolution with four
    explicit states. Returns {symbol: (Decimal(mid) | None, status)},
    status one of "FRESH" / "MARKET_CLOSED_FROZEN" / "STALE" /
    "UNAVAILABLE" — see module docstring. A missing/None price must
    always be treated as "unpriced", never substituted.

    LastKnownMarketPrice is queried ONCE (batched, symbol__in=...) for
    only the symbols that need it — never per-symbol, never for a
    symbol that already has a fresh live price.
    """
    from market_data.feeds import get_feed_manager
    from market_data.sessions.service import evaluate_market_session_for_symbol
    from market_data.contracts import OrderPolicy
    from .models import LastKnownMarketPrice

    fm = get_feed_manager()
    resolved: dict = {}
    needs_session_check = []

    for sym in symbols:
        if fm.has_price(sym):
            resolved[sym] = (_d(fm.last_price(sym)), "FRESH")
        else:
            needs_session_check.append(sym)

    if needs_session_check:
        durable_rows = {
            row.symbol: row
            for row in LastKnownMarketPrice.objects.filter(symbol__in=needs_session_check)
        }
        for sym in needs_session_check:
            session = evaluate_market_session_for_symbol(sym)
            if session.order_policy == OrderPolicy.MARKET_CLOSED:
                row = durable_rows.get(sym)
                from .closed_market_valuation import closed_quote
                from .fx_conversion import ConversionUnavailable
                try:
                    quote = closed_quote(sym, row=row)
                    resolved[sym] = (quote['mid'], "MARKET_CLOSED_FROZEN")
                except ConversionUnavailable:
                    resolved[sym] = (None, "UNAVAILABLE")
            else:
                # OPEN / PRE_MARKET / AFTER_HOURS / UNKNOWN — a live feed
                # failure during tradeable hours, or session uncertainty.
                # LastKnownMarketPrice is NEVER consulted here.
                resolved[sym] = (None, "STALE")

    return resolved


def _spec_cache_for_symbols(symbols: set) -> dict:
    from market_data.symbol_specs import get_spec
    cache = {}
    for sym in symbols:
        try:
            cache[sym] = get_spec(sym)
        except KeyError:
            cache[sym] = None
    return cache


# ─────────────────────────────────────────────────────────────────────────
# FASE 3 — core aggregation
# ─────────────────────────────────────────────────────────────────────────
def _shadow_quantities(positions, allowed):
    """Residual per open position, only for a hypothetical comparison. Never write a position."""
    from .models import DealingDeskDecision
    targets = {p.pk: p for p in positions
               if p.account.account_type not in REAL_MONEY_ACCOUNT_TYPES
               and (allowed is None or p.account_id in allowed)}
    if not targets:
        return {}
    legs, invalid = {}, set()
    rows = DealingDeskDecision.objects.filter(position_id__in=targets).values_list(
        'position_id', 'routing_decision_id', 'routing_decision__account_id',
        'routing_decision__inputs_snapshot', 'is_simulated_hedge', 'symbol',
        'routing_decision__position_id')
    for pid, rid, account, snap, selected, symbol, link in rows:
        p = targets[pid]
        if (not rid or account != p.account_id or symbol != p.symbol or
                link not in (None, pid) or not isinstance(snap, dict)):
            invalid.add(pid)
            continue
        try:
            qty = _d(snap['qty'])
            if (not qty.is_finite() or qty <= 0 or qty > p.qty or
                    snap.get("symbol") != symbol or snap.get("side") != p.side or link != pid):
                invalid.add(pid)
                continue
        except (ValueError, ArithmeticError, TypeError, KeyError):
            # Legacy challenge fixtures had just a single principal without size.
            if snap or p.account.account_type != 'CHALLENGE' or rid != p.routing_decision_id:
                invalid.add(pid)
                continue
            qty = p.qty
        parts = legs.setdefault(pid, {})
        if parts.setdefault(rid, (qty, selected)) != (qty, selected):
            invalid.add(pid)
    residual = {}
    for pid, parts in legs.items():
        p = targets[pid]
        # Missing observations, partial exits or conflicts retain all risk.
        if pid in invalid or p.routing_decision_id not in parts or sum(q for q, _ in parts.values()) != p.qty:
            continue
        residual[pid] = sum((q for q, selected in parts.values() if not selected), _ZERO)
    return residual


def calculate_broker_exposure(
    *,
    account_id: "int | None" = None,
    account_ids: "list | None" = None,
    symbol: "str | None" = None,
    account_type: "str | None" = None,
    status: "str | None" = None,
    trader_class: "str | None" = None,
    exclude_position_ids: "frozenset | None" = None,
    simulated_residual: bool = False,
    simulation_accounts: "frozenset | None" = None,
    risk_scope: "str | None" = None,
    demo_crypto_order: "str | None" = None,
) -> BrokerExposureBreakdown:
    """
    The one aggregation function — every broker_exposure_for_* helper
    below is a thin wrapper over this. Single DB query for positions
    (select_related account — FASE 10, no N+1), everything else is
    pure Python/Decimal over the fetched rows plus one FeedManager call
    per DISTINCT symbol (never per position).

    exclude_position_ids (BOOK-06g, added 2026-07-27): optional,
    defaults to None — every existing caller (broker_exposure_for_symbol/
    _for_account/_for_accounts/broker_exposure_snapshot, and
    broker_risk.py::validate_new_order today) never passes it, so the
    exclusion branch below never runs for them — behavior is unchanged,
    bit for bit, for every caller that predates this parameter. Exists
    so a future, still-unactivated Dealing Desk exposure gate
    (broker_risk.py, BOOK-06g) can ask this SAME formula to compute the
    aggregate with specific positions removed, instead of a second,
    parallel implementation risking silent drift from this one (the
    Option A this project chose over the Option B duplication BOOK-06d
    accepted temporarily — see broker_risk_shadow.py's own module
    docstring for where that duplication was retired).

    risk_scope defaults to None, preserving the unfiltered reporting and
    legacy caller contract. "real" includes RETAIL/ECN/STANDARD/CRYPTO;
    "demo" includes only DEMO accounts. Positions in another scope cannot
    affect pricing coverage or exposure limits. CHALLENGE/FUNDED are not
    implicitly classified as demo. Unknown scope values raise ValueError.
    """
    from . import pnl_engine

    if risk_scope is not None and risk_scope not in _VALID_RISK_SCOPES:
        raise ValueError(f"unknown risk_scope: {risk_scope!r}")

    # FASE 5 — filters. book_mode/routing is deliberately NOT a filter
    # here: BOOK-01 established no book_mode field is ever persisted on
    # Position/Trade, and this module does not invent one for old or new
    # positions (see module docstring / BOOK-01 audit).
    qs = Position.objects.select_related("account", "account__trader_score").all()
    if account_id is not None:
        qs = qs.filter(account_id=account_id)
    if account_ids is not None:
        qs = qs.filter(account_id__in=account_ids)
    if symbol is not None:
        qs = qs.filter(symbol=symbol)
    if account_type is not None:
        qs = qs.filter(account__account_type=account_type)
    if status is not None:
        qs = qs.filter(account__status=status)
    if trader_class is not None:
        qs = qs.filter(account__trader_score__trader_class=trader_class)
    if risk_scope == RISK_SCOPE_REAL:
        qs = qs.filter(account__account_type__in=REAL_MONEY_ACCOUNT_TYPES)
    elif risk_scope == RISK_SCOPE_DEMO:
        qs = qs.filter(account__account_type="DEMO")

    positions = list(qs)
    if exclude_position_ids:
        positions = [p for p in positions if p.id not in exclude_position_ids]

    residual = _shadow_quantities(positions, simulation_accounts) if simulated_residual else {}
    if residual:
        positions = [p for p in positions if residual.get(p.pk) != 0]
    symbols = {p.symbol for p in positions}
    price_resolution = _resolve_symbol_prices(symbols)
    if (risk_scope == RISK_SCOPE_DEMO and demo_crypto_order
            and price_resolution.get('XAU/USD') == (None, 'UNAVAILABLE')):
        from .demo_gold_close import for_order
        archive = for_order('DEMO', demo_crypto_order)
        if archive is not None:
            price_resolution['XAU/USD'] = (archive['mid'], archive['state'])
    specs = _spec_cache_for_symbols(symbols)

    by_symbol: dict[str, SymbolExposureBreakdown] = {}
    by_account: dict[int, AccountExposureBreakdown] = {}

    total_long_qty = total_short_qty = _ZERO
    total_long_notional = total_short_notional = _ZERO
    total_trader_upnl = _ZERO
    total_margin = _ZERO
    priced_count = unpriced_count = 0
    stale_or_missing_symbols_set = set()
    fresh_symbols_set = set()
    market_closed_frozen_symbols_set = set()
    stale_symbols_set = set()
    unavailable_symbols_set = set()

    for pos in positions:
        sym = pos.symbol
        spec = specs.get(sym)
        try:
            contract_size = _d(crypto_terms.contract(pos)) if spec is not None else None
        except (TypeError, ValueError, ArithmeticError):
            contract_size = None
        qty = residual.get(pos.pk, _d(pos.qty))
        avg_price = _d(pos.avg_price)
        side = pos.side
        s_qty = signed_quantity(side, qty)

        if sym not in by_symbol:
            by_symbol[sym] = SymbolExposureBreakdown(symbol=sym)
        sb = by_symbol[sym]

        acc = pos.account
        if acc.id not in by_account:
            by_account[acc.id] = AccountExposureBreakdown(account_id=acc.id)
        ab = by_account[acc.id]

        sb.position_count += 1
        ab.position_count += 1

        if side == "BUY":
            sb.long_quantity += qty
            ab.long_quantity += qty
            total_long_qty += qty
        else:
            sb.short_quantity += qty
            ab.short_quantity += qty
            total_short_qty += qty
        sb.gross_quantity += qty
        ab.gross_quantity += qty
        sb.net_quantity += s_qty
        ab.net_quantity += s_qty

        # ── margin_used — mirrors consumers.py::_margin_used_total()
        # exactly (entry avg_price, per-position leverage cap). Read-only
        # reproduction of the real formula, not a new margin policy.
        def mark_unpriced(state="UNAVAILABLE"):
            # A missing contract/conversion/PnL is incomplete valuation, not zero.
            nonlocal unpriced_count
            unpriced_count += 1
            sb.unpriced_position_count += 1
            ab.unpriced_position_count += 1
            stale_or_missing_symbols_set.add(sym)
            (unavailable_symbols_set if state == "UNAVAILABLE" else stale_symbols_set).add(sym)

        if (contract_size is None or not contract_size.is_finite() or contract_size <= 0
                or not qty.is_finite() or qty <= 0 or not avg_price.is_finite() or avg_price <= 0):
            mark_unpriced()
            continue
        account_lev = max(1, int(acc.leverage or 50))
        try:
            pos_lev = crypto_terms.position_leverage(pos, account_lev)
            if not _d(pos_lev).is_finite() or pos_lev <= 0:
                raise ValueError("Invalid position leverage")
        except (TypeError, ValueError, ArithmeticError):
            mark_unpriced()
            continue
        # Use the same base/quote-aware valuation as the execution margin engine.
        # USD/JPY notional is base USD units, not a JPY amount labelled USD.
        # Broker-wide totals are consistently USD, even for a non-USD account.
        margin_result = pnl_engine.calculate_margin_notional_account_currency(
            sym, avg_price, qty, "USD", contract_size=contract_size, allow_closed=True,
        )
        if not margin_result.converted or margin_result.notional_account is None:
            mark_unpriced()
            continue
        pos_margin = abs(margin_result.notional_account) / Decimal(pos_lev)
        total_margin += pos_margin
        ab.margin_used += pos_margin

        # ── notional + unrealized PnL — ONLY if this symbol resolved to a
        # usable price (FRESH or MARKET_CLOSED_FROZEN). STALE/UNAVAILABLE
        # are excluded, exactly like the old "no fresh price" branch was.
        price, price_status = price_resolution.get(sym, (None, "UNAVAILABLE"))
        if price is None:
            mark_unpriced(price_status)
            continue

        notional_result = pnl_engine.calculate_margin_notional_account_currency(
            sym, price, qty, "USD", contract_size=contract_size, allow_closed=True,
        )
        pnl_result = pnl_engine.calculate_position_pnl(
            side, avg_price, price, qty, sym, account_currency="USD",
            contract_size=contract_size, allow_closed=True,
        )
        if (not notional_result.converted or notional_result.notional_account is None
                or not pnl_result.converted or pnl_result.pnl_account is None):
            mark_unpriced()
            continue
        priced_count += 1
        sb.priced_position_count += 1
        ab.priced_position_count += 1
        if price_status == "FRESH":
            fresh_symbols_set.add(sym)
        else:
            market_closed_frozen_symbols_set.add(sym)

        notional = notional_result.notional_account
        signed_notional = notional if side == "BUY" else -notional
        if side == "BUY":
            sb.long_notional += notional
            ab.long_notional += notional
            total_long_notional += notional
        else:
            sb.short_notional += notional
            ab.short_notional += notional
            total_short_notional += notional
        sb.gross_notional += notional
        ab.gross_notional += notional
        sb.net_notional += signed_notional
        ab.net_notional += signed_notional

        upnl = pnl_result.pnl_account
        sb.trader_unrealized_pnl += upnl
        ab.trader_unrealized_pnl += upnl
        total_trader_upnl += upnl

    # ── finalize per-symbol/per-account broker-perspective PnL + concentration ──
    total_gross_notional = total_long_notional + total_short_notional
    for sb in by_symbol.values():
        sb.broker_unrealized_counterparty_pnl = -sb.trader_unrealized_pnl
        sb.concentration_pct = (
            (sb.gross_notional / total_gross_notional * Decimal("100"))
            if total_gross_notional > 0 else _ZERO
        )
    for ab in by_account.values():
        ab.broker_unrealized_counterparty_pnl = -ab.trader_unrealized_pnl

    top_symbols = sorted(
        ((s, sb.gross_notional) for s, sb in by_symbol.items()),
        key=lambda t: t[1], reverse=True,
    )
    largest_symbol, largest_gross = (top_symbols[0] if top_symbols else (None, _ZERO))

    open_position_count = len(positions)
    pricing_coverage_pct = (
        Decimal("100.00") if open_position_count == 0
        else (Decimal(priced_count) / Decimal(open_position_count) * Decimal("100")).quantize(Decimal("0.01"))
    )

    return BrokerExposureBreakdown(
        open_position_count=open_position_count,
        account_count=len(by_account),
        symbol_count=len(by_symbol),
        long_quantity=total_long_qty, short_quantity=total_short_qty,
        gross_quantity=total_long_qty + total_short_qty,
        net_quantity=total_long_qty - total_short_qty,
        long_notional=total_long_notional, short_notional=total_short_notional,
        gross_notional=total_gross_notional,
        net_notional=total_long_notional - total_short_notional,
        trader_unrealized_pnl=total_trader_upnl,
        broker_unrealized_counterparty_pnl=-total_trader_upnl,
        margin_used=total_margin,
        concentration_by_symbol={s: sb.concentration_pct for s, sb in by_symbol.items()},
        largest_symbol=largest_symbol,
        largest_symbol_gross_notional=largest_gross,
        top_symbols=top_symbols,
        priced_position_count=priced_count,
        unpriced_position_count=unpriced_count,
        pricing_coverage_pct=pricing_coverage_pct,
        stale_or_missing_symbols=sorted(stale_or_missing_symbols_set),
        fresh_symbols=sorted(fresh_symbols_set),
        market_closed_frozen_symbols=sorted(market_closed_frozen_symbols_set),
        stale_symbols=sorted(stale_symbols_set),
        unavailable_symbols=sorted(unavailable_symbols_set),
        by_symbol=by_symbol,
        by_account=by_account,
        account_id=account_id, account_ids=account_ids, symbol=symbol,
        account_type=account_type, status=status, trader_class=trader_class,
        risk_scope=risk_scope,
        generated_at=timezone.now(),
    )


# ─────────────────────────────────────────────────────────────────────────
# Convenience wrappers (FASE 3's named contracts)
# ─────────────────────────────────────────────────────────────────────────
def broker_exposure_for_symbol(symbol: str, *, risk_scope: "str | None" = None) -> BrokerExposureBreakdown:
    return calculate_broker_exposure(symbol=symbol, risk_scope=risk_scope)


def broker_exposure_for_account(account_id: int, *, risk_scope: "str | None" = None) -> BrokerExposureBreakdown:
    return calculate_broker_exposure(account_id=account_id, risk_scope=risk_scope)


def broker_exposure_for_accounts(account_ids: list, *, risk_scope: "str | None" = None) -> BrokerExposureBreakdown:
    return calculate_broker_exposure(account_ids=account_ids, risk_scope=risk_scope)


def broker_exposure_snapshot(*, risk_scope: "str | None" = None) -> BrokerExposureBreakdown:
    """Whole-book snapshot, no filters (unless risk_scope is given) — the
    top-level dashboard figure. risk_scope defaults to None, preserving
    today's behavior exactly (see calculate_broker_exposure's docstring)."""
    return calculate_broker_exposure(risk_scope=risk_scope)
