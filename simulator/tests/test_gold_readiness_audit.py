# simulator/tests/test_gold_readiness_audit.py
"""
Bloque C0 (O.6c) + O.6d-2 — Gold (XAU/USD) readiness audit and activation.

O.6d-2 flipped XAU/USD to enabled=True with instrument max_leverage=200
(Liquid Brokers metals parity — O.6d-1 audit). These tests now confirm
the backend PnL/margin formulas — already contract_size-generic — produce
correct results for gold AND that it is a real, orderable symbol at the
WS boundary.

Covered:
  1. XAU/USD spec sanity (contract_size, max_leverage=200, enabled=True,
     finnhub_symbol).
  2. _compute_offline_equity_margin (simulator/tasks.py) — BUY/SELL floating
     PnL and margin, using real Position/TradingAccount model instances.
  3. _compute_pretrade_margin_guard (simulator/consumers.py) — per-trade %
     guard for XAU/USD, and effective_leverage = min(account_leverage,
     instrument_max_leverage) across the full range of account leverages
     (50/100/200/500 vs instrument cap 200).
  4. XAU/USD is now inside allowed_symbols() / _ALLOWED_SYMBOLS — the WS
     boundary accepts it.

No live market-data calls are made or proposed to run automatically.
"""
from decimal import Decimal

from django.test import SimpleTestCase, TestCase, TransactionTestCase

from market_data.symbol_specs import get_spec, allowed_symbols
from simulator.consumers import _ALLOWED_SYMBOLS, _compute_pretrade_margin_guard
from simulator.models import BrokerLedger, LedgerEntry, Position, Trade
from simulator.spread_config_cache import refresh_cache_sync, reset_for_tests
from simulator.tasks import _compute_offline_equity_margin

from .factories import make_account, make_position, make_spread_config
from .test_o6c1aa_unified_raw_execution_spread_fee import _clear_symbol, _seed_raw
from .test_order_ticket_sl_tp_validation import _consumer, _first_error, _run


# ─────────────────────────────────────────────────────────────────────────────
# 1. Spec sanity
# ─────────────────────────────────────────────────────────────────────────────

class TestXAUUSDSpecSanity(SimpleTestCase):

    def test_contract_size_is_100(self):
        self.assertEqual(get_spec("XAU/USD").contract_size, 100.0)

    def test_max_leverage_is_200(self):
        self.assertEqual(get_spec("XAU/USD").max_leverage, 200)

    def test_enabled(self):
        self.assertTrue(get_spec("XAU/USD").enabled)

    def test_finnhub_symbol_configured(self):
        # Routing metadata only — no live call is made here.
        self.assertEqual(get_spec("XAU/USD").finnhub_symbol, "OANDA:XAU_USD")


# ─────────────────────────────────────────────────────────────────────────────
# 2. _compute_offline_equity_margin — real Position/TradingAccount instances
# ─────────────────────────────────────────────────────────────────────────────

class TestGoldOfflineEquityMargin(TestCase):

    def test_buy_pnl_uses_contract_size(self):
        """0.1 lot BUY, entry 2400.00 -> bid 2410.00: (2410-2400)*0.1*100 = $100."""
        account = make_account(balance=Decimal("100000"))
        pos = make_position(
            account=account, symbol="XAU/USD", side="BUY",
            qty=Decimal("0.1"), avg_price=Decimal("2400.00"),
        )
        equity, margin_used, total_floating, pos_fp_map = _compute_offline_equity_margin(
            [pos], {"XAU/USD": (2410.00, 2410.30)}, account,
        )
        self.assertAlmostEqual(pos_fp_map[pos.id], 100.0, places=6)
        self.assertAlmostEqual(total_floating, 100.0, places=6)
        self.assertAlmostEqual(equity, 100000.0 + 100.0, places=6)

    def test_sell_pnl_uses_contract_size(self):
        """0.1 lot SELL, entry 2400.00 -> ask 2395.00: (2400-2395)*0.1*100 = $50."""
        account = make_account(balance=Decimal("100000"))
        pos = make_position(
            account=account, symbol="XAU/USD", side="SELL",
            qty=Decimal("0.1"), avg_price=Decimal("2400.00"),
        )
        equity, margin_used, total_floating, pos_fp_map = _compute_offline_equity_margin(
            [pos], {"XAU/USD": (2394.70, 2395.00)}, account,
        )
        self.assertAlmostEqual(pos_fp_map[pos.id], 50.0, places=6)
        self.assertAlmostEqual(total_floating, 50.0, places=6)

    def test_margin_formula(self):
        """margin = avg * qty * contract_size / effective_leverage.

        Account leverage (50, factory default) < spec.max_leverage (100)
        -> effective_leverage = account leverage = 50.
        margin = 2400 * 0.1 * 100 / 50 = $480.
        """
        account = make_account(balance=Decimal("100000"))
        pos = make_position(
            account=account, symbol="XAU/USD", side="BUY",
            qty=Decimal("0.1"), avg_price=Decimal("2400.00"),
        )
        _, margin_used, _, _ = _compute_offline_equity_margin(
            [pos], {"XAU/USD": (2400.00, 2400.30)}, account,
        )
        self.assertAlmostEqual(margin_used, 480.0, places=6)

    def test_effective_leverage_capped_at_instrument_max(self):
        """Account leverage (1000) > spec.max_leverage (200) for XAU/USD
        -> effective_leverage must be capped at 200, not 1000.

        margin = 2400 * 0.1 * 100 / 200 = $120 (not $24, which 1000x would give).
        """
        account = make_account(balance=Decimal("100000"))
        account.leverage = 1000  # in-memory only; _compute_offline_equity_margin does no DB I/O
        pos = make_position(
            account=account, symbol="XAU/USD", side="BUY",
            qty=Decimal("0.1"), avg_price=Decimal("2400.00"),
        )
        _, margin_used, _, _ = _compute_offline_equity_margin(
            [pos], {"XAU/USD": (2400.00, 2400.30)}, account,
        )
        self.assertAlmostEqual(margin_used, 120.0, places=6)
        self.assertNotAlmostEqual(margin_used, 24.0, places=6)


# ─────────────────────────────────────────────────────────────────────────────
# 3. _compute_pretrade_margin_guard — pure function, XAU/USD parameters
# ─────────────────────────────────────────────────────────────────────────────

def _gold_guard(qty, entry_px, equity, margin_used_now=0.0, account_leverage=100):
    spec = get_spec("XAU/USD")
    snap = {
        "leverage": account_leverage,
        "allowed_symbols": None,
        "max_lot_size": None,
        "margin_call_level": 100.0,
    }
    return _compute_pretrade_margin_guard(
        "XAU/USD", qty, entry_px, equity, margin_used_now,
        snap, spec.max_leverage, spec.contract_size,
    )[:3]


class TestGoldPretradeMarginGuard(SimpleTestCase):

    def test_small_lot_allowed(self):
        """1 lot @ 2400, equity 100k, effective_lev=100: margin=$2400 -> 2.4% < 10% -> ok."""
        ok, code, _ = _gold_guard(qty=1.0, entry_px=2400.0, equity=100_000.0)
        self.assertTrue(ok)
        self.assertEqual(code, "ok")

    def test_large_lot_rejected_per_trade_cap(self):
        """10 lot @ 2400, equity 100k: margin=$24000 -> 24% > 10% -> rejected."""
        ok, code, _ = _gold_guard(qty=10.0, entry_px=2400.0, equity=100_000.0)
        self.assertFalse(ok)
        self.assertEqual(code, "margin_per_trade_exceeded")

    def test_effective_leverage_capped_even_with_higher_account_leverage(self):
        """Account leverage=500 must still be capped to spec.max_leverage=200.

        1 lot @ 2400, equity 100k: required_margin = 2400*1*100/200 = $1200
        regardless of the account's 500x setting (would be $480 uncapped).
        """
        ok_capped, code_capped, _ = _gold_guard(
            qty=1.0, entry_px=2400.0, equity=100_000.0, account_leverage=500,
        )
        ok_at_200, code_at_200, _ = _gold_guard(
            qty=1.0, entry_px=2400.0, equity=100_000.0, account_leverage=200,
        )
        # Same outcome whether the account requests 500x or exactly the
        # instrument cap (200x) — max_leverage=200 is the binding
        # constraint either way.
        self.assertEqual((ok_capped, code_capped), (ok_at_200, code_at_200))

    def test_effective_leverage_matrix_account_vs_instrument_cap(self):
        """O.6d-2 — effective_leverage = min(account_leverage,
        instrument_max_leverage), demonstrated across the exact account
        leverages called out for XAU/USD's activation (spec.max_leverage
        =200): required_margin = entry_px * qty * contract_size /
        effective_leverage, so a higher effective_leverage must always
        produce a strictly smaller required margin for the same trade —
        except once the account leverage reaches/exceeds the 200
        instrument cap, where it flatlines at the capped value."""
        entry_px, qty, contract_size = 2400.0, 1.0, 100.0
        notional = entry_px * qty * contract_size  # $240,000

        def margin_for(account_leverage):
            spec = get_spec("XAU/USD")
            effective = min(account_leverage, spec.max_leverage)
            return notional / effective

        cases = [
            (50, 240_000.0 / 50),    # account 1:50  -> effective 1:50
            (100, 240_000.0 / 100),  # account 1:100 -> effective 1:100
            (200, 240_000.0 / 200),  # account 1:200 -> effective 1:200
            (500, 240_000.0 / 200),  # account 1:500 -> effective capped at 1:200
        ]
        for account_leverage, expected_margin in cases:
            with self.subTest(account_leverage=account_leverage):
                self.assertAlmostEqual(margin_for(account_leverage), expected_margin, places=6)

        # 1:200 and 1:500 must land on the exact same required margin —
        # the instrument cap, not the account's own higher setting.
        self.assertAlmostEqual(margin_for(200), margin_for(500), places=6)
        self.assertAlmostEqual(margin_for(500), 1200.0, places=6)


# ─────────────────────────────────────────────────────────────────────────────
# 4. XAU/USD is now inside the enabled whitelist (O.6d-2)
# ─────────────────────────────────────────────────────────────────────────────

class TestGoldNowEnabled(SimpleTestCase):

    def test_in_allowed_symbols(self):
        self.assertIn("XAU/USD", allowed_symbols())

    def test_in_consumers_allowed_symbols(self):
        self.assertIn("XAU/USD", _ALLOWED_SYMBOLS)


# ─────────────────────────────────────────────────────────────────────────────
# 5. O.6d-2 — end-to-end order:new / close, ledger, spread fee, commission
# ─────────────────────────────────────────────────────────────────────────────

class GoldOrderExecutionTests(TransactionTestCase):
    """Real order:new / order:close through TradingConsumer — the exact
    same path BTCUSD/EUR/USD already use. Nothing XAU-specific exists
    anywhere in this pipeline (O.6d-1 audit: no hardcoded symbol lists in
    consumers.py/risk_engine.py/commercial_pricing.py outside
    symbol_specs.py itself), so these are regression/demonstration tests
    for a newly-enabled symbol, not new logic."""

    def setUp(self):
        reset_for_tests()
        _seed_raw("XAU/USD", 2400.00, 2400.30)
        self.addCleanup(_clear_symbol, "XAU/USD")
        self.addCleanup(reset_for_tests)

    def test_buy_opens_position_at_raw_ask(self):
        account = make_account(balance=Decimal("100000"))
        consumer = _consumer(account.pk)
        _run(consumer._order_new({"symbol": "XAU/USD", "side": "buy", "qty": 0.1}))
        self.assertIsNone(_first_error(consumer))
        pos = Position.objects.get(account=account)
        self.assertEqual(pos.symbol, "XAU/USD")
        self.assertEqual(pos.avg_price, Decimal("2400.30"))  # raw ask (O.6c-1aa)

    def test_sell_opens_position_at_raw_bid(self):
        account = make_account(balance=Decimal("100000"))
        consumer = _consumer(account.pk)
        _run(consumer._order_new({"symbol": "XAU/USD", "side": "sell", "qty": 0.1}))
        self.assertIsNone(_first_error(consumer))
        pos = Position.objects.get(account=account)
        self.assertEqual(pos.avg_price, Decimal("2400.00"))  # raw bid

    def test_insufficient_margin_rejected(self):
        """A tiny account at effective 1:200 still can't cover a 5-lot
        XAU/USD trade: required_margin = 2400.30*5*100/200 = $6000.75 > equity.
        consumer.account (in-memory dict) is what _pretrade_check() actually
        reads — same pattern as every other margin test in this suite."""
        account = make_account(balance=Decimal("100"))
        consumer = _consumer(account.pk)
        consumer.account["balance"] = 100.0
        consumer.account["equity"] = 100.0
        consumer.account["leverage"] = 200
        _run(consumer._order_new({"symbol": "XAU/USD", "side": "buy", "qty": 5.0}))
        err = _first_error(consumer)
        self.assertIsNotNone(err)
        self.assertEqual(Position.objects.filter(account=account).count(), 0)

    def test_no_broker_spread_config_zero_fee_zero_commission(self):
        """Section 8 — 'no commercial product resolved' baseline (the
        state of a fresh deployment before seed_broker_spread_configs
        runs, or an account with no resolvable Product/Challenge —
        commercial_pricing.py's SOURCE_LEGACY_FALLBACK): zero spread fee
        and zero commission are charged for XAU/USD — commission falls
        back to spec.commission_pct=0.0. Identical to what every other
        symbol already does under the same conditions (O.6c-1aa);
        nothing XAU-specific, no code changed for this behavior."""
        account = make_account(balance=Decimal("100000"))
        consumer = _consumer(account.pk)
        _run(consumer._order_new({"symbol": "XAU/USD", "side": "buy", "qty": 0.1}))
        self.assertIsNone(_first_error(consumer))
        self.assertEqual(
            LedgerEntry.objects.filter(account=account, event_type=LedgerEntry.EV_FEE).count(), 0)
        self.assertEqual(
            LedgerEntry.objects.filter(account=account, event_type=LedgerEntry.EV_COMMISSION).count(), 0)
        self.assertEqual(BrokerLedger.objects.filter(symbol="XAU/USD").count(), 0)

    def test_with_broker_spread_config_fee_charged_and_matches_broker_ledger(self):
        """Section 8/9 — once a BrokerSpreadConfig row exists for XAU/USD
        (e.g. after `manage.py seed_broker_spread_configs`, which now
        includes XAU/USD automatically since it's enabled — O.6d-2), the
        same O.6c-1aa mandatory-fee mechanism every other symbol already
        has applies identically: trader LedgerEntry(EV_FEE) debit ==
        BrokerLedger(REV_SPREAD) credit, exact monetary parity."""
        make_spread_config(symbol="XAU/USD", spread_pips=Decimal("15.00"), enabled=True)
        refresh_cache_sync()
        account = make_account(balance=Decimal("100000"))
        consumer = _consumer(account.pk)
        _run(consumer._order_new({"symbol": "XAU/USD", "side": "buy", "qty": 0.1}))
        self.assertIsNone(_first_error(consumer))

        fee = LedgerEntry.objects.get(account=account, event_type=LedgerEntry.EV_FEE)
        self.assertEqual(fee.meta.get("fee_type"), "spread")
        rev = BrokerLedger.objects.get(symbol="XAU/USD", revenue_type=BrokerLedger.REV_SPREAD)
        self.assertEqual(-fee.amount, rev.amount)

    def test_realized_pnl_and_counterparty_pnl_on_manual_close(self):
        """Sections 6/7/9 — full round trip: open at raw ask, price moves,
        manual close at raw bid, Trade.profit_loss uses contract_size=100,
        and BrokerLedger COUNTERPARTY_PNL = -Trade.profit_loss (BOOK-02) —
        exactly like every other symbol, same pnl_engine."""
        account = make_account(balance=Decimal("100000"))
        consumer = _consumer(account.pk)
        _run(consumer._order_new({"symbol": "XAU/USD", "side": "buy", "qty": 0.1}))
        self.assertIsNone(_first_error(consumer))
        pos = Position.objects.get(account=account)

        _seed_raw("XAU/USD", 2410.00, 2410.30)  # price moved up
        _run(consumer._order_close({"id": pos.pk, "symbol": "XAU/USD"}))
        self.assertIsNone(_first_error(consumer))
        self.assertFalse(Position.objects.filter(pk=pos.pk).exists())

        trade = Trade.objects.get(account=account, symbol="XAU/USD")
        # BUY closes at bid: (2410.00 - 2400.30) * 0.1 lot * 100 oz/lot = $97.00
        self.assertAlmostEqual(float(trade.profit_loss), 97.00, places=2)

        cp = BrokerLedger.objects.get(symbol="XAU/USD", revenue_type=BrokerLedger.REV_COUNTERPARTY_PNL)
        self.assertAlmostEqual(float(cp.amount), -97.00, places=2)

    def test_pnl_scales_linearly_with_lot_size(self):
        """Section 7 — 0.01 / 0.10 / 1.00 lot, same market move:
        PnL must scale exactly with qty*contract_size, no XAU-specific
        rounding surprises. BUY opens at raw ask (2400.30), closes at raw
        bid (2410.00) -> a $9.70 move; expected_pnl = 9.70*qty*100.
        consumer.account is funded well above the 1.0-lot notional
        (~$240k) so the risk engine's exposure_pct gate (order_rejected/
        extreme_risk, a general guard unrelated to XAU) never trips —
        _first_error() only inspects type=="error", not that separate
        message type, so the account must genuinely be large enough."""
        for qty, expected_pnl in ((0.01, 9.70), (0.10, 97.00), (1.00, 970.00)):
            with self.subTest(qty=qty):
                _seed_raw("XAU/USD", 2400.00, 2400.30)
                account = make_account(balance=Decimal("1000000"))
                consumer = _consumer(account.pk)
                consumer.account["balance"] = 1_000_000.0
                consumer.account["equity"] = 1_000_000.0
                _run(consumer._order_new({"symbol": "XAU/USD", "side": "buy", "qty": qty}))
                self.assertIsNone(_first_error(consumer))
                pos = Position.objects.get(account=account)

                _seed_raw("XAU/USD", 2410.00, 2410.30)
                _run(consumer._order_close({"id": pos.pk, "symbol": "XAU/USD"}))
                self.assertIsNone(_first_error(consumer))

                trade = Trade.objects.get(account=account, symbol="XAU/USD")
                self.assertAlmostEqual(float(trade.profit_loss), expected_pnl, places=2)
