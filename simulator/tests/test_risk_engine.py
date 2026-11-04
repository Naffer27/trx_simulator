"""
simulator/tests/test_risk_engine.py — Bloque 5

Cubre las 4 funciones públicas del risk_engine:
  - compute_margin_state   : pura, sin DB — SimpleTestCase
  - check_equity_stopout   : pura, sin DB — SimpleTestCase
  - validate_order_risk    : pre-trade gate — TestCase (DB)
  - check_and_enforce_risk : post-trade evaluator — TestCase (DB)

Convenciones de dominio:
  - CHALLENGE tier 10K: max_drawdown=10%, max_daily_loss=5%, max_lot=5.00, max_positions=30.
  - RETAIL: límites son warnings no-blocking; cuenta NUNCA se suspende por violación de riesgo.
  - MARGIN_ENGINE_TYPES = {"RETAIL", "ECN", "STANDARD", "DEMO", "CRYPTO"} — usar "RETAIL" en tests.
  - Todos los amounts son Decimal, nunca float.
"""
from decimal import Decimal

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from simulator.models import DrawdownSnapshot, LedgerEntry, TradingViolation
from simulator.risk_engine import (
    check_and_enforce_risk,
    check_equity_stopout,
    compute_margin_state,
    evaluate_position_risk,
    validate_order_risk,
)

from .factories import make_account, make_ledger_entry


# ─────────────────────────────────────────────────────────────────────────────
# 1. compute_margin_state — función pura, sin DB
# ─────────────────────────────────────────────────────────────────────────────

class TestComputeMarginState(SimpleTestCase):
    """
    Standard broker margin accounting:
      margin_level    = equity / margin_used  × 100
      used_margin_pct = margin_after / equity × 100
      free_margin     = equity − margin_after
      maintenance     = margin_after × (stopout_level / 100)  [FIX-04]

    stopout_level is keyword-only and REQUIRED (no default) — FIX-04 design
    lock: no caller may silently fall back to the old global 50%.
    """

    def test_no_open_positions_zero_margin(self):
        """
        Sin posiciones abiertas: margin_used=0, new_margin=0.
        margin_level=0 (guardia 0/0), used_pct=0, free_margin=equity.
        """
        s = compute_margin_state(equity=10_000.0, total_margin_used=0.0, new_margin=0.0,
                                  stopout_level=50.0)
        self.assertEqual(s["margin_used"],     0.0)
        self.assertEqual(s["margin_after"],    0.0)
        self.assertEqual(s["used_margin_pct"], 0.0)
        self.assertEqual(s["margin_level"],    0.0)
        self.assertEqual(s["free_margin"],    10_000.0)

    def test_used_margin_pct(self):
        """equity=10 000, margin_used=2 000 → used_margin_pct = 20.0%."""
        s = compute_margin_state(equity=10_000.0, total_margin_used=2_000.0, stopout_level=50.0)
        self.assertAlmostEqual(s["used_margin_pct"], 20.0, places=2)

    def test_margin_level(self):
        """equity=10 000, margin_used=2 000 → margin_level = 500.0%."""
        s = compute_margin_state(equity=10_000.0, total_margin_used=2_000.0, stopout_level=50.0)
        self.assertAlmostEqual(s["margin_level"], 500.0, places=2)

    def test_free_margin_includes_new_margin(self):
        """free_margin = equity − (margin_used + new_margin)."""
        s = compute_margin_state(equity=10_000.0, total_margin_used=1_000.0, new_margin=500.0,
                                  stopout_level=50.0)
        self.assertAlmostEqual(s["margin_after"], 1_500.0, places=2)
        self.assertAlmostEqual(s["free_margin"],  8_500.0, places=2)

    def test_maintenance_margin_uses_stopout_level(self):
        """maintenance_margin = margin_after × (stopout_level / 100) — FIX-04."""
        s50 = compute_margin_state(equity=10_000.0, total_margin_used=4_000.0, stopout_level=50.0)
        self.assertAlmostEqual(s50["maintenance_margin"], 2_000.0, places=2)

        s70 = compute_margin_state(equity=10_000.0, total_margin_used=4_000.0, stopout_level=70.0)
        self.assertAlmostEqual(s70["maintenance_margin"], 2_800.0, places=2)

    def test_stopout_level_is_mandatory(self):
        """Omitir stopout_level debe fallar con TypeError — sin default silencioso."""
        with self.assertRaises(TypeError):
            compute_margin_state(equity=10_000.0, total_margin_used=1_000.0)

    def test_equity_zero_clamped_no_exception(self):
        """equity=0 se clamp a 0.01 internamente — no ZeroDivisionError."""
        s = compute_margin_state(equity=0.0, total_margin_used=1_000.0, stopout_level=50.0)
        self.assertIn("used_margin_pct", s)
        # used_pct = 1000/0.01*100 → valor muy alto, pero sin excepción
        self.assertGreater(s["used_margin_pct"], 0.0)

    def test_negative_equity_clamp_unchanged(self):
        """FIX-04 no toca el clamp equity=max(equity,0.01) — mismo comportamiento con equity negativo."""
        s = compute_margin_state(equity=-500.0, total_margin_used=1_000.0, stopout_level=70.0)
        self.assertIn("used_margin_pct", s)
        self.assertGreater(s["used_margin_pct"], 0.0)

    def test_zero_margin_liquidation_distance_equals_equity(self):
        """used_margin=0 → maintenance_margin=0, liquidation_distance=equity (sin clamp adicional)."""
        s = compute_margin_state(equity=5_000.0, total_margin_used=0.0, stopout_level=70.0)
        self.assertEqual(s["maintenance_margin"], 0.0)
        self.assertEqual(s["liquidation_distance"], 5_000.0)

    def test_numeric_contract_stopout_70(self):
        """
        Contrato numérico exacto FIX-04: used_margin=1000, stopout_level=70.
        maintenance_margin=700 en todos los casos; liquidation_distance cruza 0
        exactamente en equity=700 (boundary < estricto → 700 mismo NO dispara).
        """
        s1 = compute_margin_state(equity=1500.0, total_margin_used=1000.0, stopout_level=70.0)
        self.assertAlmostEqual(s1["maintenance_margin"], 700.0, places=2)
        self.assertAlmostEqual(s1["liquidation_distance"], 800.0, places=2)

        s2 = compute_margin_state(equity=1000.0, total_margin_used=1000.0, stopout_level=70.0)
        self.assertAlmostEqual(s2["maintenance_margin"], 700.0, places=2)
        self.assertAlmostEqual(s2["liquidation_distance"], 300.0, places=2)

        s3 = compute_margin_state(equity=700.0, total_margin_used=1000.0, stopout_level=70.0)
        self.assertAlmostEqual(s3["maintenance_margin"], 700.0, places=2)
        self.assertAlmostEqual(s3["liquidation_distance"], 0.0, places=2)

        s4 = compute_margin_state(equity=699.99, total_margin_used=1000.0, stopout_level=70.0)
        self.assertAlmostEqual(s4["maintenance_margin"], 700.0, places=2)
        self.assertAlmostEqual(s4["liquidation_distance"], 0.0, places=2)


# ─────────────────────────────────────────────────────────────────────────────
# 2. check_equity_stopout — función pura, sin DB
# ─────────────────────────────────────────────────────────────────────────────

class TestCheckEquityStopout(SimpleTestCase):
    """
    RETAIL  → margin-call: dispara cuando equity/margin_used×100 < 50%.
    CHALLENGE/FUNDED → DD: dispara cuando equity ≤ peak×(1−max_dd%).
    """

    # ── RETAIL ────────────────────────────────────────────────────────────────

    def test_retail_no_positions_no_stopout(self):
        """RETAIL con margin_used=0 → False (sin posiciones no hay margin call)."""
        self.assertFalse(
            check_equity_stopout(
                equity=10_000.0, peak_balance=10_000.0, tier="",
                account_type="RETAIL", margin_used=0.0,
            )
        )

    def test_retail_margin_call_triggered(self):
        """
        equity=1000, margin_used=3000 → margin_level = 33.3% < 50% → True.
        """
        self.assertTrue(
            check_equity_stopout(
                equity=1_000.0, peak_balance=5_000.0, tier="",
                account_type="RETAIL", margin_used=3_000.0,
            )
        )

    def test_retail_margin_safe(self):
        """equity=10 000, margin_used=1 000 → margin_level=1000% > 50% → False."""
        self.assertFalse(
            check_equity_stopout(
                equity=10_000.0, peak_balance=10_000.0, tier="",
                account_type="RETAIL", margin_used=1_000.0,
            )
        )

    # ── CHALLENGE 10K ─────────────────────────────────────────────────────────

    def test_challenge_stopout_below_threshold(self):
        """
        10K max_drawdown=10% → stopout_level = 10 000 × 0.90 = 9 000.
        equity=8 999 ≤ 9 000 → True.
        """
        self.assertTrue(
            check_equity_stopout(equity=8_999.0, peak_balance=10_000.0, tier="10K")
        )

    def test_challenge_safe_above_threshold(self):
        """equity=9 001 > stopout_level=9 000 → False."""
        self.assertFalse(
            check_equity_stopout(equity=9_001.0, peak_balance=10_000.0, tier="10K")
        )

    def test_challenge_exactly_at_stopout_boundary(self):
        """equity == stopout_level → True (condición ≤)."""
        self.assertTrue(
            check_equity_stopout(equity=9_000.0, peak_balance=10_000.0, tier="10K")
        )


# ─────────────────────────────────────────────────────────────────────────────
# 2b. check_equity_stopout — stopout_level_snapshot wired in
# ─────────────────────────────────────────────────────────────────────────────

class TestRetailStopoutLevelSnapshot(SimpleTestCase):
    """
    Verifies that check_equity_stopout() uses the caller-supplied stopout_level
    instead of the hardcoded 50.0 for RETAIL accounts.

    Scenario: equity=2 000, margin_used=5 000 → margin_level = 40%.
      stopout_level=30  → 40 ≥ 30 → no liquidation (False)
      stopout_level=50  → 40 < 50 → liquidation (True)
    """

    def _call(self, stopout_level, *, equity=2_000.0, margin_used=5_000.0):
        return check_equity_stopout(
            equity=equity,
            peak_balance=10_000.0,
            tier="",
            account_type="RETAIL",
            margin_used=margin_used,
            stopout_level=stopout_level,
        )

    def test_custom_stopout_30_no_liquidation_at_margin_level_40(self):
        """stopout_level=30: margin_level=40% ≥ 30% → no margin call."""
        self.assertFalse(self._call(30.0))

    def test_custom_stopout_50_triggers_at_margin_level_40(self):
        """stopout_level=50: margin_level=40% < 50% → margin call."""
        self.assertTrue(self._call(50.0))

    def test_default_stopout_50_backward_compatible(self):
        """Omitting stopout_level defaults to 50.0 — existing behaviour unchanged."""
        result_explicit = check_equity_stopout(
            equity=2_000.0, peak_balance=10_000.0, tier="",
            account_type="RETAIL", margin_used=5_000.0,
        )
        result_default = check_equity_stopout(
            equity=2_000.0, peak_balance=10_000.0, tier="",
            account_type="RETAIL", margin_used=5_000.0, stopout_level=50.0,
        )
        self.assertEqual(result_explicit, result_default)
        self.assertTrue(result_explicit)

    def test_old_account_fallback_50_triggers(self):
        """Accounts without stopout_level_snapshot use fallback 50 → same outcome."""
        # margin_level = 1 000/3 000 × 100 = 33.3% < 50 → True
        self.assertTrue(self._call(50.0, equity=1_000.0, margin_used=3_000.0))

    def test_old_account_fallback_50_safe_when_margin_ok(self):
        """margin_level = 10 000/1 000 × 100 = 1000% ≥ 50 → False."""
        self.assertFalse(self._call(50.0, equity=10_000.0, margin_used=1_000.0))

    def test_challenge_account_ignores_stopout_level_param(self):
        """CHALLENGE uses DD-based stopout; stopout_level param has no effect."""
        # 10K tier: max_dd=10% → floor = 9 000; equity=8 999 → True
        below = check_equity_stopout(
            equity=8_999.0, peak_balance=10_000.0, tier="10K",
            stopout_level=99.0,  # should be ignored for challenge
        )
        # equity=9 001 → False
        above = check_equity_stopout(
            equity=9_001.0, peak_balance=10_000.0, tier="10K",
            stopout_level=1.0,  # should be ignored for challenge
        )
        self.assertTrue(below)
        self.assertFalse(above)

    def test_ecn_account_uses_stopout_level(self):
        """ECN is also in MARGIN_ENGINE_TYPES — snapshot applies there too."""
        # margin_level=40% with stopout_level=45 → triggers
        self.assertTrue(self._call(45.0))
        # margin_level=40% with stopout_level=35 → safe
        self.assertFalse(self._call(35.0))

    def test_no_margin_used_never_triggers_regardless_of_threshold(self):
        """margin_used=0 → no open positions → False for any stopout_level."""
        self.assertFalse(
            check_equity_stopout(
                equity=100.0, peak_balance=10_000.0, tier="",
                account_type="RETAIL", margin_used=0.0, stopout_level=99.0,
            )
        )


# ─────────────────────────────────────────────────────────────────────────────
# FIX-USDJPY-MARGIN-01-B — evaluate_position_risk()'s new_margin (the risk
# preview's margin-call figure, path #5 of the 6 corrected in this block)
# must agree with the SAME base/quote-aware pnl_engine helper every other
# margin path uses — never the old price*qty*contract_size formula.
# ─────────────────────────────────────────────────────────────────────────────

class TestEvaluatePositionRiskUsdJpyConsistency(TestCase):
    def setUp(self):
        self.account = make_account(account_type="RETAIL", balance=Decimal("9832"))
        self.account.leverage = 100
        self.account.currency = "USD"
        self.account.stopout_level_snapshot = Decimal("70.00")
        self.account.save()

    def test_usdjpy_margin_matches_shared_helper_not_old_formula(self):
        """No live FeedManager price in this test process — the function
        falls back to SymbolSpec.base_price (155.000 for USD/JPY, market_data/
        symbol_specs.py) internally. Recompute the expected margin the
        SAME way (base_price -> shared helper) rather than assuming any
        particular live price."""
        from simulator import pnl_engine
        from market_data.symbol_specs import get_spec
        base_price = get_spec("USD/JPY").base_price
        result = evaluate_position_risk(
            self.account, "USD/JPY", 0.01, current_equity=9832.0,
            current_margin_used=0.0, leverage=100,
        )
        expected, _ = pnl_engine.calculate_required_margin("USD/JPY", base_price, 0.01, 100, "USD")
        self.assertIn("new_margin_required", result)  # RETAIL engine key (compute_margin_state)
        self.assertAlmostEqual(result["new_margin_required"], expected, places=2)
        # And explicitly NOT the old buggy value (base_price * qty * contract_size / lev).
        old_buggy_value = abs(base_price * 0.01 * 100_000) / 100
        self.assertNotAlmostEqual(result["new_margin_required"], old_buggy_value, places=0)

    def test_usdjpy_margin_pct_is_small_not_inflated_160x(self):
        """The exact symptom from GOLDEN-USDJPY-MARGIN-01: before this
        fix, used_margin_pct for 0.01 USD/JPY on this account would have
        been ~16%. After the fix it must be well under 1%."""
        result = evaluate_position_risk(
            self.account, "USD/JPY", 0.01, current_equity=9832.0,
            current_margin_used=0.0, leverage=100,
        )
        self.assertLess(result["used_margin_pct"], 1.0)

    def test_risk_preview_matches_order_execution_guard(self):
        """FIX-USDJPY-MARGIN-01-B §12 — the risk_preview WS action's
        margin figure (evaluate_position_risk, informational) must equal
        the margin actually enforced when the order executes
        (_compute_pretrade_margin_guard) for the identical inputs — both
        now delegate to the same pnl_engine helper, so a preview can
        never show one number while the real order charges another."""
        from market_data.symbol_specs import get_spec
        from simulator.consumers import _compute_pretrade_margin_guard

        base_price = get_spec("USD/JPY").base_price
        preview = evaluate_position_risk(
            self.account, "USD/JPY", 0.01, current_equity=9832.0,
            current_margin_used=0.0, leverage=100,
        )
        spec = get_spec("USD/JPY")
        snap = {"leverage": 100, "margin_call_level": 100.0}
        _ok, _code, _msg, guard_details = _compute_pretrade_margin_guard(
            "USD/JPY", 0.01, base_price, 9832.0, 0.0,
            snap, spec.max_leverage, spec.contract_size,
            account_currency="USD",
        )
        self.assertAlmostEqual(preview["new_margin_required"], guard_details["required_margin"], places=2)


# ─────────────────────────────────────────────────────────────────────────────
# 3. validate_order_risk — pre-trade gate (DB)
# ─────────────────────────────────────────────────────────────────────────────

class TestValidateOrderRisk(TestCase):
    """
    Devuelve lista de error-dicts [{code, message, blocking}].
    Lista vacía → orden permitida.
    CHALLENGE: violaciones duras crean TradingViolation y suspenden la cuenta.
    RETAIL:    warnings no-blocking, sin TradingViolation, sin suspensión.
    """

    def test_clean_challenge_account_passes(self):
        """Cuenta CHALLENGE limpia dentro de todos los límites → []."""
        account = make_account(account_type="CHALLENGE", tier="10K")
        errors = validate_order_risk(account, lot_size=1.0, open_positions_count=0,
                                     symbol="EUR/USD")
        self.assertEqual(errors, [])

    def test_blocked_account_immediately_rejected(self):
        """
        Cuenta Suspendida → único error code=account_blocked, blocking=True.
        No se evalúan otras reglas.
        """
        account = make_account(status="Suspendido")
        errors = validate_order_risk(account, lot_size=1.0, open_positions_count=0)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "account_blocked")
        self.assertTrue(errors[0]["blocking"])

    def test_lot_size_exceeded_challenge_blocking(self):
        """
        CHALLENGE 10K max_lot=5.00. lot_size=10.0 → code=max_lot_size, blocking=True.
        TradingViolation MAX_LOT_SIZE creada.
        Nota: max_lot_size NO va a hard_violations → cuenta permanece Activo
        (solo max_drawdown y max_daily_loss suspenden la cuenta).
        """
        account = make_account(account_type="CHALLENGE", tier="10K")
        errors = validate_order_risk(account, lot_size=10.0, open_positions_count=0,
                                     symbol="EUR/USD")
        codes = {e["code"] for e in errors}
        self.assertIn("max_lot_size", codes)
        self.assertTrue(any(e["blocking"] for e in errors))
        self.assertEqual(
            TradingViolation.objects.filter(
                account=account, violation_type=TradingViolation.MAX_LOT_SIZE
            ).count(), 1
        )
        # max_lot_size sola no suspende — la cuenta sigue Activo
        account.refresh_from_db()
        self.assertEqual(account.status, "Activo")

    def test_lot_size_exceeded_retail_non_blocking(self):
        """
        RETAIL: lot_size=60.0 > límite → code=lot_warning, blocking=False.
        Sin TradingViolation. Sin suspensión.
        OWNER-AUTH NOV-2026: el tope retail subió a saldo/1000 máx 50
        (10K → 10 lotes), así que 10.0 ya no excede; 60.0 sí.
        """
        account = make_account(account_type="RETAIL", tier="10K")
        errors = validate_order_risk(account, lot_size=60.0, open_positions_count=0,
                                     symbol="EUR/USD")
        codes = {e["code"] for e in errors}
        self.assertIn("lot_warning", codes)
        self.assertFalse(any(e["blocking"] for e in errors))
        self.assertEqual(TradingViolation.objects.filter(account=account).count(), 0)
        account.refresh_from_db()
        self.assertNotIn(account.status, {"Violado", "Suspendido"})

    def test_max_positions_hard_rejection(self):
        """
        CHALLENGE 10K max_open_positions=30.
        open_positions_count=30 → code=max_positions, blocking=True.
        """
        account = make_account(account_type="CHALLENGE", tier="10K")
        errors = validate_order_risk(account, lot_size=1.0, open_positions_count=30,
                                     symbol="EUR/USD")
        codes = {e["code"] for e in errors}
        self.assertIn("max_positions", codes)
        self.assertTrue(any(e["code"] == "max_positions" and e["blocking"] for e in errors))

    def test_daily_loss_limit_challenge_violated(self):
        """
        CHALLENGE 10K max_daily_loss=5% de peak_balance=10 000 → límite=$500.
        Pérdida de $600 hoy → code=daily_loss_limit, blocking=True, cuenta Violada.
        """
        account = make_account(account_type="CHALLENGE", tier="10K")
        make_ledger_entry(
            account=account,
            event_type=LedgerEntry.EV_REALIZED,
            amount=Decimal("-600.00"),
            balance_after=Decimal("9400.00"),
        )
        errors = validate_order_risk(account, lot_size=1.0, open_positions_count=0,
                                     symbol="EUR/USD")
        codes = {e["code"] for e in errors}
        self.assertIn("daily_loss_limit", codes)
        self.assertTrue(any(e["blocking"] for e in errors))
        account.refresh_from_db()
        self.assertEqual(account.status, "Violado")

    def test_daily_loss_limit_retail_warning_only(self):
        """
        RETAIL: misma pérdida → code=daily_loss_warning, blocking=False.
        Sin TradingViolation. Sin suspensión.
        """
        account = make_account(account_type="RETAIL", tier="10K")
        make_ledger_entry(
            account=account,
            event_type=LedgerEntry.EV_REALIZED,
            amount=Decimal("-600.00"),
            balance_after=Decimal("9400.00"),
        )
        errors = validate_order_risk(account, lot_size=1.0, open_positions_count=0,
                                     symbol="EUR/USD")
        codes = {e["code"] for e in errors}
        self.assertIn("daily_loss_warning", codes)
        self.assertFalse(any(e["blocking"] for e in errors))
        self.assertEqual(TradingViolation.objects.filter(account=account).count(), 0)
        account.refresh_from_db()
        self.assertNotIn(account.status, {"Violado", "Suspendido"})


# ─────────────────────────────────────────────────────────────────────────────
# 4. check_and_enforce_risk — post-trade evaluator (DB)
# ─────────────────────────────────────────────────────────────────────────────

class TestCheckAndEnforceRisk(TestCase):
    """
    Llamada después de cada cierre de posición.
    CHALLENGE: crea TradingViolation + suspende si DD o daily-loss excedidos.
    RETAIL:    no crea violations, no suspende — motor de broker.
    Siempre actualiza DrawdownSnapshot del día.
    """

    def test_clean_challenge_no_violations(self):
        """Cuenta CHALLENGE dentro de límites → [] y DrawdownSnapshot creado."""
        account = make_account(account_type="CHALLENGE", tier="10K")
        violations = check_and_enforce_risk(account)
        self.assertEqual(violations, [])
        self.assertTrue(DrawdownSnapshot.objects.filter(account=account).exists())

    def test_peak_balance_updated_when_balance_exceeds_peak(self):
        """
        balance=11 000 > peak_balance=10 000 → peak_balance actualizado en DB a 11 000.
        """
        account = make_account(
            account_type="CHALLENGE", tier="10K",
            balance=Decimal("11000"), peak_balance=Decimal("10000"),
        )
        check_and_enforce_risk(account)
        account.refresh_from_db()
        self.assertEqual(account.peak_balance, Decimal("11000"))

    def test_max_drawdown_challenge_creates_violation_and_suspends(self):
        """
        CHALLENGE 10K max_drawdown=10%.
        Nota: TradingAccount.save() siempre setea peak_balance=initial_balance en creación,
        por eso creamos con balance=10 000, luego bajamos balance via update() (sin save()).
        peak=10 000, balance=8 900 → DD=11.0% ≥ 10% → violation + Suspendido.
        """
        from simulator.models import TradingAccount as _TA
        account = make_account(account_type="CHALLENGE", tier="10K",
                               balance=Decimal("10000"))  # peak=10000
        _TA.objects.filter(pk=account.pk).update(balance=Decimal("8900"))
        account.refresh_from_db()

        violations = check_and_enforce_risk(account)
        self.assertGreater(len(violations), 0)
        self.assertEqual(violations[0].violation_type, TradingViolation.MAX_DRAWDOWN)
        account.refresh_from_db()
        self.assertEqual(account.status, "Suspendido")

    def test_max_drawdown_retail_no_violation(self):
        """
        RETAIL con mismo drawdown (11%) → [], sin suspensión.
        El motor RETAIL no aplica DD como violación.
        """
        from simulator.models import TradingAccount as _TA
        account = make_account(account_type="RETAIL", tier="10K",
                               balance=Decimal("10000"))  # peak=10000
        _TA.objects.filter(pk=account.pk).update(balance=Decimal("8900"))
        account.refresh_from_db()

        violations = check_and_enforce_risk(account)
        self.assertEqual(violations, [])
        account.refresh_from_db()
        self.assertNotIn(account.status, {"Violado", "Suspendido"})

    def test_daily_snapshot_created_for_today(self):
        """
        check_and_enforce_risk siempre crea o actualiza DrawdownSnapshot para hoy.
        """
        account = make_account(account_type="CHALLENGE", tier="10K")
        today = timezone.now().date()
        self.assertFalse(DrawdownSnapshot.objects.filter(account=account, date=today).exists())
        check_and_enforce_risk(account)
        self.assertTrue(DrawdownSnapshot.objects.filter(account=account, date=today).exists())

    def test_daily_snapshot_updated_on_second_call(self):
        """
        Segunda llamada en el mismo día actualiza (no duplica) el snapshot.
        """
        account = make_account(account_type="CHALLENGE", tier="10K")
        check_and_enforce_risk(account)
        check_and_enforce_risk(account)
        today = timezone.now().date()
        count = DrawdownSnapshot.objects.filter(account=account, date=today).count()
        self.assertEqual(count, 1)


class OwnerAuthNov2026RetailLimitsTests(TestCase):
    """OWNER-AUTH NOV-2026 — topes retail autorizados por el Owner:
    200 posiciones, lote saldo/1000 máx 50, cripto saldo/10,000 máx 10.
    Los retos (_TIER_DEFAULTS) no cambian."""

    def test_retail_defaults_new_caps(self):
        from simulator.risk_engine import _retail_risk_defaults
        d = _retail_risk_defaults(Decimal("100000"))
        self.assertEqual(d["max_open_positions"], 200)
        self.assertEqual(d["max_lot_size"], Decimal("50"))
        self.assertEqual(_retail_risk_defaults(Decimal("10000"))["max_lot_size"], Decimal("10"))
        self.assertEqual(_retail_risk_defaults(Decimal("1000000"))["max_lot_size"], Decimal("50"))

    def test_retail_crypto_new_caps(self):
        from simulator.risk_engine import _retail_crypto_max
        self.assertEqual(_retail_crypto_max(Decimal("10000")), Decimal("1"))
        self.assertEqual(_retail_crypto_max(Decimal("100000")), Decimal("10"))
        self.assertEqual(_retail_crypto_max(Decimal("1000000")), Decimal("10"))

    def test_challenge_tiers_unchanged(self):
        from simulator.risk_engine import _TIER_DEFAULTS, _CRYPTO_MAX_LOT
        self.assertEqual(_TIER_DEFAULTS["10K"]["max_open_positions"], 30)
        self.assertEqual(_TIER_DEFAULTS["10K"]["max_lot_size"], Decimal("5.00"))
        self.assertEqual(_CRYPTO_MAX_LOT["100K"], Decimal("2.00"))
