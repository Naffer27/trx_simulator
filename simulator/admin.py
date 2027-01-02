# simulator/admin.py
from .ib_network_controls import IBPaymentBlocked
from . import crypto_runtime as crypto_terms
from .deposit_admin_overview import UnifiedDepositAdminMixin
from decimal import Decimal

from django import forms
from django.contrib import admin, messages
from django.utils.translation import gettext_lazy as _
from django.db.models import Sum, Count, Q
from django.urls import path, reverse
from django.shortcuts import redirect, render
from django.utils.timezone import now
from django.utils.html import format_html, format_html_join
from django.db import transaction

from .models import (
    TradingAccount, Position, Trade, LedgerEntry,
    Purchase, Deposit, WithdrawalRequest, Wallet, WalletTransaction, InternalTransfer,
    PayoutAttempt, PayoutWebhookEvent, ProviderCostRecord,
    TreasuryOperationRequest,
    RiskRule, DrawdownSnapshot, TradingViolation, TraderScore,
    BrokerSnapshot, SymbolExposure, TraderClassExposure,
    AuditLog,
    CalendarEvent, Referral, ReferralAttribution, Bonus, BrokerDocument, ExpertAdvisor,
    BrokerLedger, BrokerSpreadConfig, WithdrawalFeeConfig, Instrument,
    BrokerEquitySnapshot, BrokerRevenueSnapshot,
    AccountProduct, ChallengeProduct, ChallengeEnrollment, FundedConfig,
    KYCProfile, SupportTicket, EmailVerification, TermsAcceptance, TOTPDevice,
    FundedPayoutRequest,
    BrokerAuditEvent,
    RoutingDecision,
    LiquidityProvider, LiquidityDecision, LiquidityLedger,
    DealingDeskDecision,
    PendingOrder,
    WithdrawalEmailOTPChallenge, VerifiedWithdrawalWallet,
    OwnerRoot, OpsAdminProfile, ManualBalanceAdjustment, OwnerWalletAdjustment,
    BrokerEconomicAdjustment,
)
from . import challenge_engine
from .secure_media import broker_document_secure_widget
from .funded_payouts import (
    FundedPayoutAlreadyProcessed,
    InsufficientFundedBalance,
    approve_sim_payout,
    approve_internal_payout,
)
from .permissions import superuser_required_action


# ─────────────────────────────────────────────
# Color helpers
# ─────────────────────────────────────────────

_STATUS_COLORS = {
    "Activo":     ("#1a472a", "#27ae60"),   # bg, fg
    "Suspendido": ("#4a1a00", "#e67e22"),
    "Violado":    ("#4a0000", "#e74c3c"),
    "Cerrado":    ("#1a1a1a", "#888888"),
    "Completado": ("#0a2a4a", "#3498db"),
}

_CLASS_COLORS = {
    "ELITE":      ("#0a2a1a", "#00e676"),
    "CONSISTENT": ("#0a2218", "#26a69a"),
    "NORMAL":     ("#1a1a2a", "#7986cb"),
    "RISKY":      ("#2a1a00", "#ffa726"),
    "MARTINGALE": ("#2a0a00", "#ff7043"),
    "TOXIC":      ("#2a0000", "#ef5350"),
    "GAMBLER":    ("#2a1f00", "#f1c40f"),
    "SCALPER":    ("#001a2a", "#29b6f6"),
}

_VIOLATION_COLORS = {
    "MAX_DRAWDOWN":       "#e74c3c",
    "MAX_DAILY_LOSS":     "#e67e22",
    "MAX_LOT_SIZE":       "#f1c40f",
    "MAX_EXPOSURE":       "#e74c3c",
    "RATE_LIMITED":       "#3498db",
    "MARTINGALE_PATTERN": "#ff7043",
}


def _badge(text, bg, fg):
    return format_html(
        '<span style="background:{};color:{};padding:2px 10px;border-radius:12px;'
        'font-size:11px;font-weight:700;white-space:nowrap">{}</span>',
        bg, fg, text,
    )


# ─────────────────────────────────────────────
# Inlines
# ─────────────────────────────────────────────

class PositionInline(admin.TabularInline):
    model = Position
    extra = 0
    fields = ("symbol", "side", "qty", "avg_price", "sl", "tp", "external_id", "opened_at")
    readonly_fields = ("opened_at",)
    show_change_link = True


class TradeInline(admin.TabularInline):
    model = Trade
    extra = 0
    fields = (
        "symbol", "trade_type", "lot_size",
        "entry_price", "exit_price", "profit_loss", "opened_at", "closed_at",
    )
    readonly_fields = ("opened_at", "closed_at")
    show_change_link = True
    ordering = ("-closed_at",)

    def get_queryset(self, request):
        # Do NOT slice here — Django needs to add .filter(account=parent) after
        return super().get_queryset(request).order_by("-closed_at")


class RiskRuleInline(admin.StackedInline):
    def get_readonly_fields(self, request, obj=None):
        if obj and obj.account_type == "DEMO":
            return ("max_exposure_usd",)
        return super().get_readonly_fields(request, obj)

    model = RiskRule
    extra = 0
    can_delete = False
    verbose_name = "Risk Rule"
    verbose_name_plural = "Risk Rule"
    fields = (
        ("max_daily_loss_pct", "max_drawdown_pct"),
        ("max_lot_size", "max_open_positions"),
        "max_exposure_usd",
    )


class ViolationInline(admin.TabularInline):
    model = TradingViolation
    extra = 0
    can_delete = False
    readonly_fields = ("violation_type", "value_at_violation", "limit_value", "created_at", "meta")
    fields = ("violation_type", "value_at_violation", "limit_value", "created_at")
    ordering = ("-created_at",)
    max_num = 10
    verbose_name = "Recent Violation"
    verbose_name_plural = "Recent Violations (last 10)"

    def get_queryset(self, request):
        return super().get_queryset(request).order_by("-created_at")


class DrawdownSnapshotInline(admin.TabularInline):
    model = DrawdownSnapshot
    extra = 0
    can_delete = False
    readonly_fields = ("date", "balance_start", "balance_end", "daily_pnl",
                       "daily_pnl_pct", "peak_balance", "drawdown_from_peak")
    fields = ("date", "balance_start", "balance_end", "daily_pnl",
              "daily_pnl_pct", "drawdown_from_peak")
    ordering = ("-date",)
    max_num = 0
    verbose_name = "Drawdown Snapshot"
    verbose_name_plural = "Drawdown History (last 14 days)"

    def get_queryset(self, request):
        return super().get_queryset(request).order_by("-date")


class TraderIntelligenceInline(admin.StackedInline):
    model = TraderScore
    extra = 0
    can_delete = False
    verbose_name = "Trader Intelligence"
    verbose_name_plural = "Trader Intelligence"
    readonly_fields = ("intelligence_panel",)
    fields = ("intelligence_panel",)

    def has_add_permission(self, request, obj=None):
        return False

    @admin.display(description="")
    def intelligence_panel(self, obj):
        if not obj or not obj.pk:
            return format_html(
                '<p style="color:#55556a;font-style:italic;padding:8px 0">'
                'Sin datos — se calcula al cerrar el primer trade.</p>'
            )
        from django.utils.html import mark_safe

        _CLS_BG = {
            "ELITE": "#0a2a1a", "CONSISTENT": "#0a2218", "NORMAL": "#1a1a2a",
            "GAMBLER": "#2a1f00", "MARTINGALE": "#2a0a00", "RISKY": "#2a1a00",
            "SCALPER": "#001a2a", "TOXIC": "#2a0000",
        }
        _CLS_FG = {
            "ELITE": "#00e676", "CONSISTENT": "#26a69a", "NORMAL": "#7986cb",
            "GAMBLER": "#f1c40f", "MARTINGALE": "#ff7043", "RISKY": "#ffa726",
            "SCALPER": "#29b6f6", "TOXIC": "#ef5350",
        }
        _RT_BG = {
            "ELITE": "#0a2a1a", "INTERNAL": "#1a1a2a",
            "REVIEW": "#2a1a00", "HEDGE_CANDIDATE": "#2a0000",
        }
        _RT_FG = {
            "ELITE": "#00e676", "INTERNAL": "#7986cb",
            "REVIEW": "#ffa726", "HEDGE_CANDIDATE": "#ef5350",
        }

        cls     = obj.trader_class
        routing = obj.routing_profile
        cls_bg  = _CLS_BG.get(cls, "#1a1a2a")
        cls_fg  = _CLS_FG.get(cls, "#aaa")
        rt_bg   = _RT_BG.get(routing, "#1a1a2a")
        rt_fg   = _RT_FG.get(routing, "#aaa")

        # Numeric values
        win_rate    = float(obj.win_rate    or 0)
        pf          = float(obj.profit_factor or 0)
        consistency = float(obj.consistency_score or 0)
        toxicity    = float(obj.toxicity_score or 0)
        gambler     = float(obj.gambler_score  or 0)
        martingale  = float(obj.martingale_rate or 0) * 100
        scalping    = float(obj.scalping_ratio  or 0) * 100
        hold_s      = float(obj.avg_hold_time_seconds or 0)
        freq        = float(obj.trade_frequency or 0)
        avg_rr      = float(obj.avg_rr          or 0)
        pnl_vol     = float(obj.pnl_volatility  or 0)
        lot_growth  = float(obj.lot_growth_rate or 0)
        cons_l      = obj.max_consecutive_losses
        cons_w      = obj.max_consecutive_wins
        avg_lot     = float(obj.avg_lot_size or 0)
        last_eval   = obj.last_evaluated.strftime("%Y-%m-%d %H:%i") if obj.last_evaluated else "—"
        if obj.last_evaluated:
            last_eval = obj.last_evaluated.strftime("%Y-%m-%d %H:%M")

        hold_str = (f"{hold_s/3600:.1f}h" if hold_s >= 3600
                    else f"{hold_s/60:.1f}m" if hold_s >= 60
                    else f"{hold_s:.0f}s")

        def _color3(v, hi, mid, hi_c, mid_c, lo_c):
            return hi_c if v >= hi else mid_c if v >= mid else lo_c

        tox_c   = _color3(toxicity,  70, 40, "#ef5350", "#e67e22", "#27ae60")
        gam_c   = _color3(gambler,   60, 30, "#f1c40f", "#e67e22", "#27ae60")
        con_c   = _color3(consistency, 60, 40, "#27ae60", "#e67e22", "#ef5350")
        wr_c    = _color3(win_rate,  55, 40, "#27ae60", "#e67e22", "#ef5350")
        pf_c    = _color3(pf,        1.5, 1.0, "#27ae60", "#e67e22", "#ef5350")
        rr_c    = _color3(avg_rr,    1.5, 1.0, "#27ae60", "#e67e22", "#ef5350")
        mart_c  = "#ef5350" if martingale >= 25 else "#e67e22" if martingale >= 10 else "#27ae60"
        freq_c  = "#ef5350" if freq >= 20 else "#e67e22" if freq >= 10 else "#27ae60"
        scal_c  = "#e67e22" if scalping >= 60 else "#27ae60"
        cl_c    = "#ef5350" if cons_l >= 5 else "#e67e22" if cons_l >= 3 else "#27ae60"
        cw_c    = "#27ae60" if cons_w >= 5 else "#e67e22"

        def _kv(label, val, color="#c8ccd8"):
            return (f'<div style="display:flex;justify-content:space-between;padding:4px 0;'
                    f'border-bottom:1px solid rgba(255,255,255,.03);">'
                    f'<span style="font-size:11px;color:#55556a;">{label}</span>'
                    f'<span style="font-size:12px;font-weight:700;color:{color};">{val}</span>'
                    f'</div>')

        def _score_card(icon, label, val, color, pct):
            pct = min(max(pct, 0), 100)
            return (f'<div style="background:#13131f;border:1px solid rgba(255,255,255,.06);'
                    f'border-top:2px solid {color};border-radius:6px;padding:10px 12px;">'
                    f'<div style="font-size:10px;color:#55556a;text-transform:uppercase;'
                    f'letter-spacing:.08em;margin-bottom:4px;">{icon} {label}</div>'
                    f'<div style="font-size:1.5rem;font-weight:800;color:{color};">{val:.0f}</div>'
                    f'<div style="background:rgba(255,255,255,.05);border-radius:3px;height:4px;margin-top:6px;">'
                    f'<div style="width:{pct:.0f}%;height:4px;border-radius:3px;background:{color};"></div>'
                    f'</div></div>')

        perf_html = (
            _kv("Win Rate",      f"{win_rate:.1f}%",   wr_c)
            + _kv("Profit Factor", f"{pf:.2f}",          pf_c)
            + _kv("Avg RR",        f"{avg_rr:.2f}",      rr_c)
            + _kv("Avg Lot Size",  f"{avg_lot:.4f}",     "#c8ccd8")
            + _kv("PnL Volatility",f"{pnl_vol:.3f}",     "#c8ccd8")
        )
        beh_html = (
            _kv("Hold Time",        hold_str,             "#c8ccd8")
            + _kv("Scalping Ratio",   f"{scalping:.1f}%",   scal_c)
            + _kv("Martingale Rate",  f"{martingale:.1f}%",  mart_c)
            + _kv("Trade Freq/día",   f"{freq:.1f}",         freq_c)
            + _kv("Lot Growth Rate",  f"{lot_growth:+.3f}",  "#c8ccd8")
            + _kv("Racha Ganancias",  str(cons_w),           cw_c)
            + _kv("Racha Pérdidas",   str(cons_l),           cl_c)
        )

        html = (
            '<div style="background:#0f0f1c;border:1px solid #1e1e30;border-radius:8px;padding:16px;">'

            # Header badges
            '<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:16px;">'
            f'<span style="background:{cls_bg};color:{cls_fg};padding:5px 18px;border-radius:20px;'
            f'font-size:13px;font-weight:800;letter-spacing:.06em;">{cls}</span>'
            f'<span style="background:{rt_bg};color:{rt_fg};padding:3px 12px;border-radius:12px;'
            f'font-size:11px;font-weight:700;">{routing}</span>'
            f'<span style="color:#55556a;font-size:11px;margin-left:auto;">eval {last_eval}</span>'
            '</div>'

            # 3 score cards
            '<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:16px;">'
            + _score_card("☠", "Toxicity",    toxicity,    tox_c, toxicity)
            + _score_card("🎰", "Gambler",    gambler,     gam_c, gambler)
            + _score_card("📊", "Consistency", consistency, con_c, consistency)
            + '</div>'

            # Two-column metrics
            '<div style="display:grid;grid-template-columns:1fr 1fr;gap:16px;">'

            '<div>'
            '<div style="font-size:10px;color:#55556a;text-transform:uppercase;letter-spacing:.08em;'
            'margin-bottom:8px;padding-bottom:4px;border-bottom:1px solid #1e1e30;">Performance</div>'
            + perf_html +
            '</div>'

            '<div>'
            '<div style="font-size:10px;color:#55556a;text-transform:uppercase;letter-spacing:.08em;'
            'margin-bottom:8px;padding-bottom:4px;border-bottom:1px solid #1e1e30;">Behavioral Signals</div>'
            + beh_html +
            '</div>'

            '</div></div>'
        )
        return mark_safe(html)


# ─────────────────────────────────────────────
# Admin actions
# ─────────────────────────────────────────────

_ACCOUNT_TYPE_COLORS = {
    "CHALLENGE": ("#3d1a00", "#e67e22"),
    "FUNDED":    ("#0a2a1a", "#27ae60"),
    "RETAIL":    ("#0a1a2a", "#3498db"),
}

_TIER_INITIAL = {"10K": 10000, "50K": 50000, "100K": 100000}


@admin.action(description="Resetear balance al valor inicial")
def reset_balance(modeladmin, request, queryset):
    updated = 0
    for acc in queryset:
        base = acc.initial_balance or _TIER_INITIAL.get(getattr(acc, "tier", "10K"), 10000)
        acc.balance = base
        acc.equity = base
        acc.peak_balance = base
        acc.save(update_fields=["balance", "equity", "peak_balance"])
        updated += 1
    modeladmin.message_user(request, f"{updated} cuenta(s) reseteadas.")


reset_balance = superuser_required_action(reset_balance)


@admin.action(description="Suspender cuentas seleccionadas")
def suspend_accounts(modeladmin, request, queryset):
    rows = queryset.update(status="Suspendido")
    modeladmin.message_user(request, f"{rows} cuenta(s) suspendidas.")


@admin.action(description="Reactivar cuentas seleccionadas")
def activate_accounts(modeladmin, request, queryset):
    rows = queryset.update(status="Activo")
    modeladmin.message_user(request, f"{rows} cuenta(s) reactivadas.")


@admin.action(description="Activar NETTING (consolidar por símbolo/side)")
def enable_netting(modeladmin, request, queryset):
    rows = queryset.update(netting_mode=True)
    modeladmin.message_user(request, f"{rows} cuenta(s) con NETTING activado.")


@admin.action(description="Desactivar NETTING → HEDGING")
def disable_netting(modeladmin, request, queryset):
    rows = queryset.update(netting_mode=False)
    modeladmin.message_user(request, f"{rows} cuenta(s) en modo HEDGING.")


@admin.action(description="Recalcular Risk Rule (aplicar defaults del tier)")
def recalc_risk_rules(modeladmin, request, queryset):
    from .risk_engine import get_or_create_risk_rule
    for acc in queryset:
        get_or_create_risk_rule(acc)
    modeladmin.message_user(request, f"Risk rules verificadas/creadas para {queryset.count()} cuenta(s).")


@admin.action(description="Recalcular Trader Intelligence (score + routing)")
def recalc_trader_scores(modeladmin, request, queryset):
    from .intelligence_engine import update_intelligence
    count = 0
    for obj in queryset:
        account = obj.account if isinstance(obj, TraderScore) else obj
        update_intelligence(account)
        count += 1
    modeladmin.message_user(request, f"Intelligence actualizado para {count} cuenta(s).")


# ─────────────────────────────────────────────
# TradingAccount
# ─────────────────────────────────────────────

def _retail_total_margin(account, positions):
    """
    INTERNAL-BROKER-TRADING-CERTIFICATION-01A — authoritative margin
    aggregate for admin display. Reuses pnl_engine.calculate_required_margin()
    per open position — the same formula/effective-leverage clamp as the
    live order-open and pretrade-risk-guard path (consumers.py) — instead
    of the ad-hoc `avg_price * qty / leverage` shortcut this replaces,
    which omitted contract_size entirely and understated forex margin by
    ~100,000x (see INTERNAL-BROKER-TRADING-CERTIFICATION-01 audit, K.1).

    effective_leverage mirrors the real order-open derivation exactly:
    min(account.leverage, symbol.max_leverage). A position whose margin
    can't be converted to account currency (Case C — no explicit rate;
    unreachable for any currently-enabled symbol) contributes 0.0, never
    a fabricated number — same fail-closed contract calculate_required_margin()
    itself documents.
    """
    from . import pnl_engine
    from market_data.symbol_specs import get_spec

    account_lev = max(1, account.leverage or 50)
    total = 0.0
    for p in positions:
        try:
            spec = get_spec(p.symbol)
        except Exception:
            continue
        effective_lev = crypto_terms.position_leverage(p, account_lev)
        margin, _err = pnl_engine.calculate_required_margin(
            p.symbol, p.avg_price, p.qty, effective_lev, account.currency,
            contract_size=crypto_terms.contract(p),
        )
        if margin is not None:
            total += margin
    return total


@admin.register(TradingAccount)
class TradingAccountAdmin(admin.ModelAdmin):
    from .forms import TradingAccountAdminForm
    form = TradingAccountAdminForm

    # ── Computed display columns ──

    @admin.display(description="Type", ordering="account_type")
    def account_type_badge(self, obj):
        bg, fg = _ACCOUNT_TYPE_COLORS.get(obj.account_type, ("#1a1a1a", "#aaa"))
        return _badge(obj.account_type, bg, fg)

    @admin.display(description="Status", ordering="status")
    def status_badge(self, obj):
        bg, fg = _STATUS_COLORS.get(obj.status, ("#1a1a1a", "#aaa"))
        return _badge(obj.status, bg, fg)

    @admin.display(description="Total DD %")
    def total_dd_pct(self, obj):
        if not obj.peak_balance or obj.peak_balance == 0:
            return "—"
        pct = float((obj.peak_balance - obj.balance) / obj.peak_balance * 100)
        color = "#e74c3c" if pct >= 7 else "#e67e22" if pct >= 3 else "#27ae60"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, f"{pct:.2f}%")

    @admin.display(description="Peak Balance")
    def peak_balance_display(self, obj):
        return f"${float(obj.peak_balance):,.2f}"

    @admin.display(description="Retail Margin Engine")
    def margin_panel(self, obj):
        if not obj or obj.account_type != "RETAIL":
            return "Solo visible para cuentas RETAIL."
        from .models import Position
        from .risk_engine import compute_margin_state, _MARGIN_THRESHOLDS
        from django.utils.html import mark_safe

        lev = max(1, obj.leverage or 50)
        positions = list(Position.objects.filter(account=obj))
        total_margin = _retail_total_margin(obj, positions)
        equity = float(obj.equity or obj.balance or 0)
        balance = float(obj.balance or 0)
        mcl = float(obj.margin_call_level_snapshot or 100)
        sol = float(obj.stopout_level_snapshot or 50)
        mg = compute_margin_state(equity, total_margin, stopout_level=sol)

        used_pct = mg["used_margin_pct"]
        mlevel = mg["margin_level"]
        if used_pct >= _MARGIN_THRESHOLDS["DANGER"]:
            bar_color, status_label = "#e74c3c", "DANGER"
        elif used_pct >= _MARGIN_THRESHOLDS["HIGH"]:
            bar_color, status_label = "#e67e22", "HIGH RISK"
        elif used_pct >= _MARGIN_THRESHOLDS["WARNING"]:
            bar_color, status_label = "#f1c40f", "WARNING"
        else:
            bar_color, status_label = "#27ae60", "NORMAL"

        bar_w = min(int(used_pct), 100)
        # FIX-04: Margin Level color mirrors the client-side boundary
        # contract exactly (< SOL → CRITICAL, <= MCL → WARNING, else NORMAL) —
        # sourced from the account's real snapshot, no more 100/150 literals.
        ml_color = ("#e74c3c" if (mlevel > 0 and mlevel < sol)
                    else "#e67e22" if (mlevel > 0 and mlevel <= mcl)
                    else "#27ae60")

        def _kv(label, val, color="#c8ccd8"):
            return (f'<div style="display:flex;justify-content:space-between;padding:5px 0;'
                    f'border-bottom:1px solid rgba(255,255,255,.04);">'
                    f'<span style="font-size:11px;color:#55556a;">{label}</span>'
                    f'<span style="font-size:12px;font-weight:700;color:{color};">{val}</span></div>')

        rows = (
            _kv("Balance",       f"${balance:,.2f}")
            + _kv("Equity",        f"${equity:,.2f}")
            + _kv("Margin Used",   f"${mg['margin_used']:,.2f}")
            + _kv("Free Margin",   f"${mg['free_margin']:,.2f}",
                  "#27ae60" if mg["free_margin"] >= 0 else "#e74c3c")
            + _kv("Used Margin %", f"{used_pct:.2f}%", bar_color)
            + _kv("Margin Level",
                  f"{mlevel:.0f}%" if mg["margin_used"] > 0 else "—",
                  ml_color if mg["margin_used"] > 0 else "#55556a")
            + _kv("Margin Call", f"{mcl:.0f}%")
            + _kv("Stop-Out", f"{sol:.0f}%")
            + _kv("Maintenance Req.", f"${mg['maintenance_margin']:,.2f}")
            + _kv("Liq. Distance",
                  f"${mg['liquidation_distance']:,.2f}",
                  "#27ae60" if mg["liquidation_distance"] > balance * 0.1 else "#e74c3c")
            + _kv("Open Positions", str(len(positions)))
            + _kv("Leverage", f"1:{lev}")
        )

        html = (
            '<div style="background:#0f0f1c;border:1px solid #1e1e30;border-radius:8px;padding:16px;">'
            '<div style="display:flex;align-items:center;gap:10px;margin-bottom:14px;">'
            '<span style="background:#0a1a2a;color:#3498db;padding:3px 12px;border-radius:12px;'
            'font-size:11px;font-weight:700;">RETAIL MARGIN ENGINE</span>'
            f'<span style="padding:3px 10px;border-radius:8px;font-size:11px;font-weight:800;'
            f'color:{bar_color};background:rgba(0,0,0,.3);border:1px solid {bar_color}33;">'
            f'{status_label}</span>'
            '</div>'
            '<div style="margin-bottom:14px;">'
            '<div style="display:flex;justify-content:space-between;margin-bottom:6px;">'
            '<span style="font-size:10px;color:#55556a;text-transform:uppercase;letter-spacing:.08em;">'
            'Margin Utilization</span>'
            f'<span style="font-size:14px;font-weight:800;color:{bar_color};">{used_pct:.2f}%</span>'
            '</div>'
            '<div style="background:rgba(255,255,255,.05);border-radius:4px;height:10px;overflow:hidden;">'
            f'<div style="width:{bar_w}%;height:10px;border-radius:4px;background:{bar_color};"></div>'
            '</div>'
            '<div style="display:flex;justify-content:space-between;margin-top:4px;">'
            '<span style="font-size:9px;color:#55556a;">0%  NORMAL</span>'
            '<span style="font-size:9px;color:#f1c40f;">20% WARN</span>'
            '<span style="font-size:9px;color:#e67e22;">50% HIGH</span>'
            '<span style="font-size:9px;color:#e74c3c;">80% DANGER</span>'
            '</div></div>'
            + rows +
            '</div>'
        )
        return mark_safe(html)

    @admin.display(description="Desk")
    def dealing_link(self, obj):
        url = reverse("admin:simulator_tradingaccount_dealing_desk", args=[obj.pk])
        return format_html('<a class="button" href="{}">→ Desk</a>', url)

    class Media:
        js = ("simulator/admin/account_type_toggle.js",)

    # ── List config ──

    list_display = (
        "id", "user", "account_type_badge", "tier", "phase",
        "balance", "equity", "peak_balance_display",
        "total_dd_pct", "open_positions", "violations_count",
        "status_badge", "trader_class_badge",
        "leverage", "netting_mode", "created_at",
        "dealing_link",
    )
    list_filter  = ("account_type", "tier", "phase", "status", "netting_mode", "created_at")
    search_fields = ("user__username", "user__email")
    # On change forms: peak_balance and drawdown are read-only computed values.
    # On add forms they are excluded entirely (save() auto-derives them from balance).
    # FIX-03 — margin_call_level_snapshot/stopout_level_snapshot added,
    # read-only, purely for operational visibility (support/ops could not
    # previously see which frozen policy a given account actually has
    # without a shell/DB query). No edit path — never in a non-readonly
    # fieldset, no action added.
    readonly_fields = (
        "created_at", "peak_balance", "drawdown", "margin_panel",
        "margin_call_level_snapshot", "stopout_level_snapshot",
    )

    # ── Add form: only the fields the operator actually needs to fill in ──
    _ADD_FIELDSETS = (
        ("Cuenta", {
            "fields": ("user", "account_type", "status"),
        }),
        ("Balance inicial", {
            "description": (
                "Selecciona Demo para elegir el saldo virtual inicial desde 50 USD."
            ),
            "fields": ("demo_initial_balance",),
        }),
        ("Configuración", {
            "fields": ("leverage", "currency", "netting_mode"),
        }),
        ("Challenge / Funded", {
            "classes": ("challenge-section", "collapse"),
            "description": "Solo para cuentas Challenge y Funded.",
            "fields": ("tier", "phase", "profit_target", "max_drawdown"),
        }),
    )

    # ── Change form: full view including computed fields ──────────────────
    _CHANGE_FIELDSETS = (
        ("Cuenta", {
            "fields": ("user", "account_type", "status"),
        }),
        ("Balances", {
            "fields": ("initial_balance", "balance", "equity", "peak_balance", "drawdown"),
        }),
        ("Configuración", {
            "fields": ("leverage", "currency", "netting_mode"),
        }),
        ("Challenge / Funded", {
            "classes": ("challenge-section", "collapse"),
            "description": "Estos campos aplican solo a cuentas Challenge y Funded.",
            "fields": ("tier", "phase", "profit_target", "max_drawdown"),
        }),
        ("Retail — Margin Engine", {
            "description": "Estado en tiempo real del motor de margen. Solo para cuentas RETAIL.",
            "fields": ("margin_panel", "margin_call_level_snapshot", "stopout_level_snapshot"),
        }),
        ("Metadatos", {
            "classes": ("collapse",),
            "fields": ("created_at",),
        }),
    )

    # fieldsets required by ModelAdmin (used as default; overridden by get_fieldsets)
    fieldsets = _CHANGE_FIELDSETS

    def get_fieldsets(self, request, obj=None):
        return self._ADD_FIELDSETS if obj is None else self._CHANGE_FIELDSETS

    # MONEY-INTEGRITY-FIX-02 (closes Finding #2 of
    # MONEY-INTEGRITY-AND-FRAUD-SURFACE-AUDIT-01) — balance/equity/
    # initial_balance are readonly for EVERYONE now, superusers and Owner
    # Root included, on both the add and change forms. Editing them here
    # used to be the exact exploit path (no LedgerEntry, no AuditLog, no
    # second actor, no TOTP). The only sanctioned way to move a
    # TradingAccount's balance now is owner_actions.
    # owner_trading_account_adjustment() (Owner Root only, TOTP-gated,
    # fully audited) or the existing transfer_to_account()/
    # transfer_to_wallet() ledger functions — never this form, for anyone.
    _BALANCE_FIELDS = ("balance", "equity", "initial_balance")

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ("created_at",) + self._BALANCE_FIELDS
        return self.readonly_fields + self._BALANCE_FIELDS

    inlines = [RiskRuleInline, TraderIntelligenceInline, ViolationInline, DrawdownSnapshotInline, PositionInline, TradeInline]
    actions = [reset_balance, suspend_accounts, activate_accounts, enable_netting, disable_netting,
               recalc_risk_rules, recalc_trader_scores]

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        qs = qs.annotate(
            _violations_count=Count("violations"),
            _open_positions=Count("positions"),
        ).prefetch_related("trader_score")
        return qs

    @admin.display(description="Violations")
    def violations_count(self, obj):
        n = obj._violations_count
        if n == 0:
            return "—"
        color = "#e74c3c" if n >= 3 else "#e67e22"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, n)

    @admin.display(description="Open Pos.")
    def open_positions(self, obj):
        n = obj._open_positions
        if n == 0:
            return "—"
        return format_html('<span style="color:#3498db;font-weight:700">{}</span>', n)

    @admin.display(description="Trader Class")
    def trader_class_badge(self, obj):
        try:
            score = obj.trader_score
        except Exception:
            return "—"
        bg, fg = _CLASS_COLORS.get(score.trader_class, ("#1a1a2a", "#aaa"))
        return _badge(score.trader_class, bg, fg)

    # ── Dealing Desk custom view ──

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "<int:account_id>/dealing-desk/",
                self.admin_site.admin_view(self.dealing_desk_view),
                name="simulator_tradingaccount_dealing_desk",
            ),
        ]
        return custom + urls

    def dealing_desk_view(self, request, account_id: int):
        from decimal import Decimal
        account = TradingAccount.objects.filter(pk=account_id).first()
        if not account:
            messages.error(request, "Cuenta no encontrada.")
            return redirect("admin:simulator_tradingaccount_changelist")

        # ── Quick actions (POST) ──
        if request.method == "POST":
            desk_action = request.POST.get("action", "")

            if desk_action == "suspend":
                account.status = "Suspendido"
                account.save(update_fields=["status"])
                messages.warning(request, f"Cuenta #{account_id} suspendida.")
                return redirect("admin:simulator_tradingaccount_dealing_desk", account_id=account.id)

            if desk_action == "activate":
                account.status = "Activo"
                account.save(update_fields=["status"])
                messages.success(request, f"Cuenta #{account_id} reactivada.")
                return redirect("admin:simulator_tradingaccount_dealing_desk", account_id=account.id)

            if desk_action == "reset":
                if not request.user.is_superuser:
                    messages.error(request, "Permiso denegado — esta acción requiere superusuario.")
                    return redirect("admin:simulator_tradingaccount_dealing_desk", account_id=account.id)
                base = account.initial_balance or Decimal(str(_TIER_INITIAL.get(account.tier, 10000)))
                account.balance = base
                account.equity = base
                account.peak_balance = base
                account.status = "Activo"
                account.save(update_fields=["balance", "equity", "peak_balance", "status"])
                messages.success(request, f"Cuenta #{account_id} reseteada a ${base:,.0f}.")
                return redirect("admin:simulator_tradingaccount_dealing_desk", account_id=account.id)

            if desk_action == "recalc_score":
                from .intelligence_engine import update_intelligence
                update_intelligence(account)
                messages.success(request, "Trader intelligence recalculado.")
                return redirect("admin:simulator_tradingaccount_dealing_desk", account_id=account.id)

            if desk_action == "recalc_risk":
                from .risk_engine import get_or_create_risk_rule
                get_or_create_risk_rule(account)
                messages.success(request, "Risk rule verificada/creada.")
                return redirect("admin:simulator_tradingaccount_dealing_desk", account_id=account.id)

            if desk_action == "force_close":
                if not request.user.is_superuser:
                    messages.error(request, "Permiso denegado — esta acción requiere superusuario.")
                    return redirect("admin:simulator_tradingaccount_dealing_desk", account_id=account.id)
                from django.db import transaction as db_tx
                symbol = (request.POST.get("symbol") or "").strip()
                try:
                    px = float(request.POST.get("price")) if request.POST.get("price") else None
                except Exception:
                    px = None
                total_closed, total_pnl = 0, 0.0
                with db_tx.atomic():
                    # PANEL-02 INVARIANTE-2 — global lock order is
                    # TradingAccount → Position (see the "global
                    # Position/TradingAccount lock order" note in
                    # consumers.py). Lock the account FIRST — this is the
                    # account's real mutex regardless of how many
                    # positions currently exist — THEN lock the matching
                    # Position rows, so the list below is guaranteed fresh
                    # (reflects every write any concurrent WS/daemon
                    # transaction for this SAME account already
                    # committed), never a pre-lock/stale snapshot.
                    locked_account = (
                        TradingAccount.objects.select_for_update().filter(pk=account.pk).first()
                    )
                    running_balance = float(locked_account.balance) if locked_account else float(account.balance or 0)

                    # .order_by("id") keeps multi-row lock acquisition
                    # order deterministic (defensive — with Account as the
                    # outer mutex, no two transactions ever hold
                    # overlapping Position locks for this account
                    # simultaneously, but this remains correct if that
                    # ever changes).
                    qs = Position.objects.select_for_update().filter(account=locked_account).order_by("id")
                    if symbol:
                        qs = qs.filter(symbol=symbol)
                    positions = list(qs)
                    account_currency = getattr(locked_account or account, "currency", "USD") or "USD"

                    from . import margin_policy
                    from .pnl_engine import position_pnl_float
                    practice = locked_account is not None and margin_policy.enabled(locked_account.account_type)

                    def closing_terms(pos):
                        exit_px = px if px is not None else float(pos.avg_price)
                        pnl = position_pnl_float(
                            pos.side, float(pos.avg_price), exit_px, float(pos.qty), pos.symbol,
                            account_currency=account_currency,
                            contract_size=crypto_terms.contract(pos),
                        )
                        fee = crypto_terms.close_fee(pos, pos.qty, exit_px)
                        return exit_px, float(margin_policy.cents(pnl)) if practice else pnl, fee

                    settlements = ((pos, *closing_terms(pos)) for pos in positions)
                    if practice:
                        settlements = sorted(
                            settlements,
                            key=lambda x: margin_policy.settlement_key(x[2], x[3], x[0].pk),
                        )
                    for pos, exit_px, pnl, fee in settlements:
                        force_close_trade = Trade.objects.create(
                            account=locked_account or account, symbol=pos.symbol,
                            execution_terms=pos.execution_terms,
                            pricing_context_open=pos.pricing_context,
                            trade_type=pos.side,          # record original side, consistent with WS consumer
                            lot_size=pos.qty, entry_price=pos.avg_price,
                            exit_price=Decimal(str(exit_px)), stop_loss=pos.sl,
                            take_profit=pos.tp, profit_loss=Decimal(str(pnl)),
                            opened_at=pos.opened_at, closed_at=now(),
                            # BOOK-04c — verbatim copy of the PRINCIPAL
                            # decision, read from the still-locked `pos`
                            # before pos.delete() later in this same loop
                            # iteration. NULL propagates honestly.
                            routing_decision=pos.routing_decision,
                        )
                        running_balance += pnl
                        if practice:
                            running_balance = float(margin_policy.cents(running_balance))
                        LedgerEntry.objects.create(
                            account=locked_account or account, event_type=LedgerEntry.EV_REALIZED,
                            amount=Decimal(str(pnl)), balance_after=Decimal(str(running_balance)),
                            meta={"reason": "admin_force_close", "symbol": pos.symbol},
                        )
                        running_balance -= float(fee)
                        if practice:
                            running_balance = float(margin_policy.cents(running_balance))
                        crypto_terms.record_close_fee(account.id, force_close_trade, fee, Decimal(str(running_balance)))
                        if practice and running_balance < 0:
                            margin_policy.protect(locked_account, force_close_trade, Decimal(str(running_balance)))
                            running_balance = 0.0
                        # BOOK-02 — broker's B-Book counterparty result for
                        # this same Trade, same transaction. This writes
                        # exactly one canonical FINANCIAL audit event
                        # (EV_POSITION_CLOSED_ADMIN) via broker_ledger.py's
                        # single writer — it has no access to a staff
                        # actor and does not try to record one.
                        from .broker_ledger import create_broker_counterparty_entry
                        create_broker_counterparty_entry(
                            force_close_trade, locked_account or account, pnl, "admin_force_close",
                        )
                        # BOOK-05d.3c — Liquidity Ledger. Purely observational,
                        # simulated — never affects Trade, LedgerEntry,
                        # BrokerLedger, BrokerAuditEvent, pos.delete(),
                        # running_balance, total_closed/total_pnl, or the
                        # admin success/info message below. Only runs if this
                        # Trade's principal RoutingDecision (copied verbatim
                        # onto force_close_trade.routing_decision at creation,
                        # above, from pos.routing_decision) has a
                        # LiquidityDecision associated with it. Mirrors
                        # TradingConsumer._db_close_position_atomic (3a) and
                        # tasks._close_position_sync (3b) exactly, adapted to
                        # this view's own transaction alias (db_tx) and run
                        # once per position inside this loop — a failure here
                        # must never abort the remaining positions in this
                        # same queryset, which is why the nested atomic below
                        # is a per-iteration savepoint, not a one-time guard.
                        #
                        # Two independent nested savepoints, not one:
                        #   - the one below protects the LiquidityDecision
                        #     lookup for THIS position only — a DatabaseError
                        #     here must never leave the outer db_tx.atomic()
                        #     (opened once for the whole queryset, above)
                        #     marked as needing a rollback, which would abort
                        #     every other position still pending in this loop;
                        #   - record_liquidity_ledger_entry()'s own internal
                        #     transaction.atomic() (BOOK-05d.2) separately
                        #     protects just its .create() call.
                        # The except below is deliberately OUTSIDE this
                        # savepoint — catching inside it would risk leaving
                        # the savepoint itself in a broken state; catching
                        # outside it, after the `with` has already unwound,
                        # is what guarantees this iteration continues normally
                        # to pos.delete() and that the loop proceeds to the
                        # next position, regardless of what happened here.
                        # The writer's return value is never checked.
                        # BOOK-05e.3c — the two ids below (liquidity_decision's
                        # own decision_id and RoutingDecision's own decision_id)
                        # are resolved HERE, still inside this same pre-existing
                        # per-iteration savepoint, precisely so the extra
                        # RoutingDecision lookup this block adds is covered by
                        # it too — a raw ORM query's DatabaseError corrupts the
                        # surrounding transaction's DB-level state even if a
                        # bare try/except catches it; only a savepoint recovers
                        # cleanly. Resolving it here reuses the savepoint
                        # BOOK-05d.3c already opened for the LiquidityDecision
                        # lookup, rather than requiring a second, new one — "no
                        # atomic() adicional" is satisfied by scope, not by
                        # skipping protection. Mirrors
                        # TradingConsumer._db_close_position_atomic (BOOK-05e.3a)
                        # and tasks._close_position_sync (BOOK-05e.3b) exactly.
                        _liquidity_ledger_entry = None
                        _liquidity_decision_uuid = None
                        _routing_decision_uuid = None
                        if force_close_trade.routing_decision_id is not None:
                            try:
                                with db_tx.atomic():
                                    liquidity_decision = (
                                        LiquidityDecision.objects
                                        .filter(routing_decision_id=force_close_trade.routing_decision_id)
                                        .order_by("-decided_at")
                                        .first()
                                    )

                                    if liquidity_decision is not None:
                                        from .liquidity_ledger import record_liquidity_ledger_entry
                                        _liquidity_ledger_entry = record_liquidity_ledger_entry(
                                            source_trade_id=force_close_trade.id,
                                            liquidity_decision_id=liquidity_decision.id,
                                            symbol=force_close_trade.symbol,
                                            simulated_pnl=(
                                                Decimal("0.00") if force_close_trade.profit_loss == 0
                                                else -force_close_trade.profit_loss
                                            ),
                                            meta={
                                                "trader_pnl": float(force_close_trade.profit_loss),
                                                "close_reason": "admin_force_close",
                                            },
                                        )
                                        if _liquidity_ledger_entry is not None:
                                            _liquidity_decision_uuid = liquidity_decision.decision_id
                                            _routing_decision_uuid = (
                                                RoutingDecision.objects
                                                .filter(pk=force_close_trade.routing_decision_id)
                                                .values_list("decision_id", flat=True)
                                                .first()
                                            )
                            except Exception as _liquidity_ledger_exc:
                                import logging
                                logger = logging.getLogger("simulator.admin")
                                logger.warning(
                                    "[liquidity_ledger] entry failed trade=%s: %s",
                                    force_close_trade.id, _liquidity_ledger_exc, exc_info=True,
                                )

                        # BOOK-05e.3c — Liquidity Ledger audit trail. A second,
                        # independent try/except from the write above (same
                        # rationale BOOK-05e.3a/3b already established:
                        # catching an audit-event failure inside the writer's
                        # own except would misattribute it as a
                        # "liquidity_ledger entry failed" instead of what it
                        # really is). Deliberately placed AFTER the nested
                        # `with db_tx.atomic()` above has already closed —
                        # never inside it — so that a failure constructing or
                        # sending this event can never roll back the
                        # LiquidityLedger row already committed a moment
                        # earlier, relative to its own savepoint, and can
                        # never abort the remaining positions in this same
                        # queryset loop. Still runs inside the outer
                        # db_tx.atomic() opened once for the whole queryset —
                        # no additional atomic() needed here:
                        # record_liquidity_event() (-> record_event()) already
                        # opens and fully contains its own internal savepoint
                        # and never raises. Only runs when the writer above
                        # actually produced a row for THIS position. Return
                        # value ignored, same as every other record_*_event()
                        # call site.
                        if _liquidity_ledger_entry is not None:
                            try:
                                from . import broker_audit as _audit
                                _audit.record_liquidity_event(
                                    event_type=_audit.EV_LIQUIDITY_LEDGER_RECORDED,
                                    description=(
                                        f"Liquidity ledger entry recorded for {force_close_trade.symbol} "
                                        f"(trade_id={force_close_trade.id})"
                                    ),
                                    account=locked_account or account,
                                    trade_id=force_close_trade.id,
                                    symbol=force_close_trade.symbol,
                                    source_module="simulator.admin",
                                    metadata={
                                        "liquidity_ledger_id": _liquidity_ledger_entry.id,
                                        "liquidity_decision_id": str(_liquidity_decision_uuid),
                                        "routing_decision_id": (
                                            str(_routing_decision_uuid) if _routing_decision_uuid else None
                                        ),
                                        "position_id": pos.id,
                                        "close_reason": "admin_force_close",
                                    },
                                )
                            except Exception as _liquidity_ledger_audit_exc:
                                import logging
                                logger = logging.getLogger("simulator.admin")
                                logger.warning(
                                    "[liquidity_ledger] audit event failed trade=%s: %s",
                                    force_close_trade.id, _liquidity_ledger_audit_exc, exc_info=True,
                                )
                        # AUDIT-01 (post-review correction) — a second,
                        # complementary ADMINISTRATIVE event, recorded
                        # only here because this is the one code path
                        # that actually holds the real staff actor
                        # (request.user). Not a duplicate of the
                        # financial event above: one describes the
                        # money fact, this one describes who did it.
                        from . import broker_audit as _audit
                        _audit.record_admin_event(
                            event_type=_audit.EV_ADMIN_POSITION_FORCE_CLOSE,
                            description=f"Staff {request.user.username} force-closed position on {pos.symbol}",
                            actor_id=request.user.id,
                            account=locked_account or account,
                            trade=force_close_trade,
                            symbol=pos.symbol,
                            request=request,
                            metadata={
                                "reason": "admin_force_close",
                                "pnl": float(pnl),
                                "exit_price": exit_px,
                            },
                        )
                        pos.delete()
                        total_closed += 1
                        total_pnl += pnl

                    if locked_account:
                        locked_account.balance = Decimal(str(running_balance))
                        locked_account.equity  = Decimal(str(running_balance))
                        locked_account.save(update_fields=["balance", "equity"])
                msg = (f"Cerradas {total_closed} posición(es). PnL total: ${total_pnl:+.2f}"
                       if total_closed else "No hay posiciones que coincidan.")
                (messages.success if total_closed else messages.info)(request, msg)
                return redirect("admin:simulator_tradingaccount_dealing_desk", account_id=account.id)

        # ── Build context ──
        open_positions = list(Position.objects.filter(account=account).order_by("-opened_at"))

        agg = (
            Position.objects.filter(account=account)
            .values("symbol")
            .annotate(
                long_qty=Sum("qty", filter=Q(side="BUY")),
                short_qty=Sum("qty", filter=Q(side="SELL")),
            )
            .order_by("symbol")
        )
        exposure = [
            {"symbol": r["symbol"],
             "long_qty":  float(r["long_qty"]  or 0),
             "short_qty": float(r["short_qty"] or 0),
             "net_qty":   float(r["long_qty"]  or 0) - float(r["short_qty"] or 0)}
            for r in agg
        ]

        try:
            risk_rule = account.risk_rule
        except Exception:
            risk_rule = None

        _violations_qs = TradingViolation.objects.filter(account=account).order_by("-created_at")[:15]
        violations = []
        for _v in _violations_qs:
            _v.excess = round(float(_v.value_at_violation) - float(_v.limit_value), 4)
            violations.append(_v)

        try:
            trader_score = account.trader_score
        except Exception:
            trader_score = None

        dd_snapshots = DrawdownSnapshot.objects.filter(account=account).order_by("-date")[:10]

        peak = float(account.peak_balance or account.balance or 1)
        balance = float(account.balance or 0)
        total_dd_pct = max(0.0, (peak - balance) / peak * 100) if peak > 0 else 0.0

        # Today's realized PnL from ledger
        from django.utils import timezone
        today = timezone.now().date()
        today_pnl = float(
            LedgerEntry.objects.filter(
                account=account,
                event_type=LedgerEntry.EV_REALIZED,
                created_at__date=today,
            ).aggregate(t=Sum("amount"))["t"] or 0
        )
        daily_dd_pct = abs(today_pnl) / peak * 100 if (peak > 0 and today_pnl < 0) else 0.0

        # Challenge progress
        initial_balance = float(
            account.initial_balance
            or _TIER_INITIAL.get(account.tier, 10000)
        )
        profit_gained = balance - initial_balance
        profit_target = float(account.profit_target or 1)
        profit_pct = max(0.0, min(100.0, profit_gained / profit_target * 100)) if profit_target else 0.0

        # Limits from risk rule or tier defaults
        daily_limit  = float(risk_rule.max_daily_loss_pct) if risk_rule else {"10K": 5, "50K": 4, "100K": 3}.get(account.tier, 5)
        max_dd_limit = float(risk_rule.max_drawdown_pct)   if risk_rule else {"10K": 10, "50K": 8, "100K": 6}.get(account.tier, 10)

        upnl = round(float(account.equity or 0) - float(account.balance or 0), 2)

        # Retail margin engine metrics
        retail_margin = None
        if account.account_type == "RETAIL":
            from .risk_engine import compute_margin_state, _MARGIN_THRESHOLDS
            total_mg = _retail_total_margin(account, open_positions)
            eq_f = float(account.equity or account.balance or 0)
            mcl = float(account.margin_call_level_snapshot or 100)
            sol = float(account.stopout_level_snapshot or 50)
            _mg = compute_margin_state(eq_f, total_mg, stopout_level=sol)
            used_pct = _mg["used_margin_pct"]
            if used_pct >= _MARGIN_THRESHOLDS["DANGER"]:
                _mg["status_label"], _mg["status_color"] = "DANGER", "#e74c3c"
            elif used_pct >= _MARGIN_THRESHOLDS["HIGH"]:
                _mg["status_label"], _mg["status_color"] = "HIGH RISK", "#e67e22"
            elif used_pct >= _MARGIN_THRESHOLDS["WARNING"]:
                _mg["status_label"], _mg["status_color"] = "WARNING", "#f1c40f"
            else:
                _mg["status_label"], _mg["status_color"] = "NORMAL", "#27ae60"
            # FIX-04: same boundary contract as margin_panel — < SOL critical,
            # <= MCL warning, else normal — real snapshot, no 100/150 literals.
            _mg["margin_level_color"] = (
                "#e74c3c" if (_mg["margin_level"] > 0 and _mg["margin_level"] < sol)
                else "#e67e22" if (_mg["margin_level"] > 0 and _mg["margin_level"] <= mcl)
                else "#27ae60"
            )
            _mg["margin_call_level"] = mcl
            _mg["stopout_level"] = sol
            retail_margin = _mg

        title = f"Dealing Desk — {account.user} / #{account.id}"
        account_label = account.tier or account.account_type
        if account_label and account_label.upper() != "DEMO":
            title = f"{title} / {account_label}"

        context = dict(
            self.admin_site.each_context(request),
            title=title,
            account=account,
            upnl=upnl,
            open_positions=open_positions,
            exposure=exposure,
            risk_rule=risk_rule,
            violations=violations,
            trader_score=trader_score,
            dd_snapshots=dd_snapshots,
            total_dd_pct=round(total_dd_pct, 2),
            daily_dd_pct=round(daily_dd_pct, 2),
            daily_limit=round(daily_limit, 2),
            max_dd_limit=round(max_dd_limit, 2),
            profit_pct=round(profit_pct, 1),
            profit_gained=round(profit_gained, 2),
            profit_target=round(profit_target, 2),
            today_pnl=round(today_pnl, 2),
            retail_margin=retail_margin,
        )
        return render(request, "admin/dealing_desk_inline.html", context)


# ─────────────────────────────────────────────
# Position
# ─────────────────────────────────────────────

@admin.register(Position)
class PositionAdmin(admin.ModelAdmin):
    list_display = ("id", "account", "symbol", "side", "qty", "avg_price", "sl", "tp", "external_id", "opened_at")
    list_filter = ("side", "symbol", "opened_at", "account")
    search_fields = ("symbol", "account__user__username", "account__user__email", "external_id")
    # ORDER-MANAGEMENT-V2B, design lock §14 — qty is readonly: a raw
    # changeform save must never be able to shrink/grow a Position's qty
    # without generating the Trade/LedgerEntry/BrokerLedger a real
    # partial/full close produces, nor under the select_for_update lock
    # _db_close_position_atomic requires. No admin partial-close workflow
    # is built in V2B (explicit follow-up) — this is hardening only.
    readonly_fields = ("opened_at", "qty")
    list_editable = ("sl", "tp")

    # O.6c-1o — MULTIPANEL-01 fix, writer #10 (Django Admin) from the
    # O.6c-1n writer map: Admin was the only Position writer with zero
    # WS propagation, not even a stub. Both changeform_view and
    # changelist_view (the list_editable sl/tp inline-save path) wrap
    # this call in their own transaction.atomic() (Django's own
    # ModelAdmin — verified, not assumed), so transaction.on_commit()
    # here is required, not just idiomatic: publishing directly would
    # fire even if a later step in that same admin transaction rolled
    # back the save.
    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        from django.db import transaction
        from . import ws_events
        account_id, position_id, symbol = obj.account_id, obj.pk, obj.symbol
        transaction.on_commit(lambda: ws_events.publish_position_changed(
            account_id, action=ws_events.ACTION_UPDATE,
            position_id=position_id, symbol=symbol,
        ))
        # O.6c-1v — OPEN POSITION FEED COVERAGE, writer #8 (Admin
        # create/edit). mark_position_symbol() is sync/thread-safe — safe
        # to call directly from this on_commit callback.
        from market_data.feeds import get_feed_manager
        transaction.on_commit(lambda: get_feed_manager().mark_position_symbol(symbol))

    # Same transaction.atomic() rationale as save_model above. Per O.6c-1o's
    # explicit instruction: account_id/position_id/symbol are captured
    # BEFORE delete_model() removes the row — obj.pk/obj.account_id are
    # None afterward, and the lambda would otherwise close over the
    # post-delete (empty) values.
    def delete_model(self, request, obj):
        from django.db import transaction
        from . import ws_events
        account_id, position_id, symbol = obj.account_id, obj.pk, obj.symbol
        super().delete_model(request, obj)
        transaction.on_commit(lambda: ws_events.publish_position_changed(
            account_id, action=ws_events.ACTION_CLOSE,
            position_id=position_id, symbol=symbol,
        ))
        # O.6c-1v — OPEN POSITION FEED COVERAGE, writer #8 (Admin delete).
        # sync_position_symbol_from_db() re-derives from DB — correctly
        # keeps the feed alive if another Position on the same symbol
        # still exists.
        from market_data.feeds import get_feed_manager
        transaction.on_commit(lambda: get_feed_manager().sync_position_symbol_from_db(symbol))


# ─────────────────────────────────────────────
# PendingOrder — ORDER-MANAGEMENT-V2A
# ─────────────────────────────────────────────

def _admin_cancel_pending_order(pending_order_id: int) -> dict:
    """Design lock section 10 — Admin must never bypass the same
    select_for_update/status-guard discipline every other cancel path
    uses (TradingConsumer._db_cancel_pending_order). A plain field edit
    to status='CANCELLED' via the change form would skip that guard
    entirely (no lock, no race protection against a trigger mid-flight)
    — status is therefore a readonly field on PendingOrderAdmin below,
    and this action is the ONLY way an admin can cancel a PENDING row."""
    from django.db import transaction as _tx
    from django.utils import timezone
    from . import ws_events
    with _tx.atomic():
        po = (
            PendingOrder.objects.select_for_update()
            .filter(pk=pending_order_id)
            .first()
        )
        if po is None:
            return {"ok": False, "code": "not_found"}
        if po.status != PendingOrder.PENDING:
            return {"ok": False, "code": "not_pending"}
        po.status = PendingOrder.CANCELLED
        po.cancelled_at = timezone.now()
        po.save(update_fields=["status", "cancelled_at", "updated_at"])
        _tx.on_commit(lambda: ws_events.publish_pending_order_changed(
            po.account_id, action=ws_events.ACTION_PENDING_CANCEL, pending_order_id=po.id,
        ))
        return {"ok": True}


@admin.register(PendingOrder)
class PendingOrderAdmin(admin.ModelAdmin):
    list_display = (
        "id", "account", "symbol", "order_type", "side", "qty", "trigger_price",
        "sl", "tp", "status", "expires_at", "created_at",
    )
    list_filter = ("status", "order_type", "side", "symbol", "account")
    search_fields = ("symbol", "account__user__username", "account__user__email")
    # status/triggered_*/cancelled_at are transition outcomes, never a
    # free-text admin edit — see _admin_cancel_pending_order's docstring.
    readonly_fields = ("status", "created_at", "updated_at", "triggered_at",
                        "triggered_position_id", "cancelled_at")
    actions = ["cancel_selected_pending_orders"]

    @admin.action(description="Cancel selected pending orders")
    def cancel_selected_pending_orders(self, request, queryset):
        cancelled, skipped = 0, 0
        for pending_order_id in queryset.values_list("id", flat=True):
            result = _admin_cancel_pending_order(pending_order_id)
            if result["ok"]:
                cancelled += 1
            else:
                skipped += 1
        if cancelled:
            self.message_user(request, f"{cancelled} pending order(s) cancelled.")
        if skipped:
            self.message_user(request, f"{skipped} skipped (already triggered/cancelled/expired).")

    # Same writer-map discipline as PositionAdmin above — any Position
    # writer must propagate; a PendingOrder writer must too. save_model
    # here only ever touches editable (non-status) fields — see
    # readonly_fields — so this is a plain field-edit notification, never
    # a state transition (those all funnel through _admin_cancel_pending_
    # order's own on_commit above).
    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        from django.db import transaction
        from . import ws_events
        account_id, pending_order_id = obj.account_id, obj.pk
        transaction.on_commit(lambda: ws_events.publish_pending_order_changed(
            account_id, action=ws_events.ACTION_PENDING_UPDATE, pending_order_id=pending_order_id,
        ))


# ─────────────────────────────────────────────
# Trade
# ─────────────────────────────────────────────

@admin.register(Trade)
class TradeAdmin(admin.ModelAdmin):
    @admin.display(description="P&L")
    def pnl_colored(self, obj):
        v = float(obj.profit_loss or 0)
        color = "#27ae60" if v > 0 else "#e74c3c" if v < 0 else "#888"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, f"{v:+.2f}")

    list_display = (
        "id", "account", "symbol", "trade_type", "lot_size",
        "entry_price", "exit_price", "pnl_colored",
        "opened_at", "closed_at",
    )
    list_filter = ("trade_type", "symbol", "opened_at", "closed_at", "account")
    search_fields = ("account__user__username", "account__user__email", "symbol")
    readonly_fields = ("opened_at", "closed_at")


# ─────────────────────────────────────────────
# LedgerEntry
# ─────────────────────────────────────────────

@admin.register(LedgerEntry)
class LedgerEntryAdmin(admin.ModelAdmin):
    def get_queryset(self, request):
        return super().get_queryset(request).select_related("account", "account__user")

    def get_urls(self):
        return [path("trace/", self.admin_site.admin_view(self.trace_view),
                     name="ledgerentry_trace")] + super().get_urls()

    def trace_view(self, request):
        from django.core.exceptions import PermissionDenied
        from .reporting_scope import normalize_scope, ACCOUNT_SCOPES
        from .book_b_reporting import ledger_trace
        if not self.has_view_permission(request):
            raise PermissionDenied
        scope = normalize_scope(request.GET.get("account_scope"))
        raw_id = request.GET.get("account_id", "")
        account_id = int(raw_id) if raw_id.isdecimal() else None
        context = dict(self.admin_site.each_context(request), title="Trazabilidad del libro",
            account_scope=scope, account_scopes=ACCOUNT_SCOPES.items(), scope_label=ACCOUNT_SCOPES[scope],
            **ledger_trace(scope, account_id, request.GET.get("page", 1)))
        return render(request, "admin/ledger_trace.html", context)

    @admin.display(description="Trazabilidad")
    def trace_link(self, obj):
        kind = obj.account.account_type
        scope = ("real" if kind in TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES else
                 "demo" if kind == "DEMO" else "prop" if kind in ("CHALLENGE", "FUNDED") else "other")
        return format_html('<a href="{}?account_scope={}&amp;account_id={}">Ver movimientos</a>',
            reverse("admin:ledgerentry_trace"), scope, obj.account_id)

    @admin.display(description="Amount")
    def amount_colored(self, obj):
        v = float(obj.amount or 0)
        color = "#27ae60" if v > 0 else "#e74c3c" if v < 0 else "#888"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, f"{v:+.2f}")

    list_display  = ("id", "account", "event_type", "amount_colored", "balance_after", "created_at", "trace_link")
    list_filter   = ("event_type", "created_at")
    search_fields = ("account__user__username", "account__user__email", "event_type")
    ordering      = ("-id",)
    date_hierarchy = "created_at"
    readonly_fields = ("account", "event_type", "amount", "balance_after", "meta", "created_at")
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# ─────────────────────────────────────────────
# RiskRule
# ─────────────────────────────────────────────

@admin.register(RiskRule)
class RiskRuleAdmin(admin.ModelAdmin):
    change_list_template = "admin/exposure_limit_link.html"

    def get_urls(self):
        from .exposure_admin import desk
        from .stress_admin import desk as stress_desk
        return [path("estres-demo/", self.admin_site.admin_view(
            lambda request: stress_desk(request, self)), name="simulator_stress_demo"),
                path("limites-demo/", self.admin_site.admin_view(
            lambda request: desk(self, request)), name="simulator_exposure_demo")] + super().get_urls()

    @admin.display(description="Límite de exposición DEMO")
    def demo_cap(self, obj):
        return format_html('<a href="{}?account={}">Simular y publicar límite de cuenta</a>',
                           reverse("admin:simulator_exposure_demo"), obj.account_id)

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.account.account_type == "DEMO":
            return (*self.readonly_fields, "max_exposure_usd", "account", "demo_cap")
        return super().get_readonly_fields(request, obj)

    def get_fieldsets(self, request, obj=None):
        fields = super().get_fieldsets(request, obj)
        if obj and obj.account.account_type == "DEMO":
            return (*fields, ("Exposición DEMO", {"fields": ("demo_cap",),
                "description": "Max Exposure es una referencia hasta publicar el límite desde la mesa."}))
        return fields

    def has_delete_permission(self, request, obj=None):
        if obj and obj.account.account_type == "DEMO":
            return False
        return super().has_delete_permission(request, obj)

    def delete_queryset(self, request, queryset):
        if queryset.filter(account__account_type="DEMO").exists():
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied
        return super().delete_queryset(request, queryset)

    list_display = (
        "id", "account_link", "max_daily_loss_pct", "max_drawdown_pct",
        "max_lot_size", "max_open_positions", "max_exposure_usd",
        "updated_at",
    )
    list_filter = ("account__account_type", "account__tier")
    search_fields = ("account__user__username", "account__user__email")
    readonly_fields = ("created_at", "updated_at")

    @admin.display(description="Account", ordering="account")
    def account_link(self, obj):
        url = reverse("admin:simulator_tradingaccount_change", args=[obj.account_id])
        return format_html('<a href="{}">{}</a>', url, str(obj.account))

    fieldsets = (
        ("Account", {"fields": ("account",)}),
        ("Daily / Drawdown Limits", {"fields": ("max_daily_loss_pct", "max_drawdown_pct")}),
        ("Position Limits", {"fields": ("max_lot_size", "max_open_positions", "max_exposure_usd")}),
        ("Consistency", {"fields": ("consistency_min_trades",)}),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )


# ─────────────────────────────────────────────
# TradingViolation
# ─────────────────────────────────────────────

@admin.register(TradingViolation)
class TradingViolationAdmin(admin.ModelAdmin):

    @admin.display(description="Type")
    def type_badge(self, obj):
        color = _VIOLATION_COLORS.get(obj.violation_type, "#888")
        return format_html(
            '<span style="color:{};font-weight:700;font-size:11px">{}</span>',
            color, obj.violation_type,
        )

    @admin.display(description="Breach")
    def breach_display(self, obj):
        v = float(obj.value_at_violation)
        lim = float(obj.limit_value)
        over = v - lim
        return format_html(
            '<span style="color:#e74c3c">{}</span> / {} '
            '<span style="color:#e67e22;font-size:10px">(+{})</span>',
            f"{v:.4f}", f"{lim:.4f}", f"{over:.4f}",
        )

    @admin.display(description="Trader")
    def trader_link(self, obj):
        url = reverse("admin:simulator_tradingaccount_change", args=[obj.account_id])
        user = getattr(obj.account, "user", None)
        label = getattr(user, "username", f"#{obj.account_id}")
        return format_html('<a href="{}">{}</a>', url, label)

    list_display = (
        "id", "trader_link", "type_badge", "breach_display",
        "created_at",
    )
    list_filter = ("violation_type", "created_at", "account__tier")
    search_fields = ("account__user__username", "account__user__email", "violation_type")
    readonly_fields = ("account", "violation_type", "value_at_violation", "limit_value", "meta", "created_at")
    ordering = ("-created_at",)
    date_hierarchy = "created_at"


# ─────────────────────────────────────────────
# DrawdownSnapshot
# ─────────────────────────────────────────────

@admin.register(DrawdownSnapshot)
class DrawdownSnapshotAdmin(admin.ModelAdmin):

    @admin.display(description="Daily P&L")
    def daily_pnl_colored(self, obj):
        v = float(obj.daily_pnl or 0)
        color = "#27ae60" if v > 0 else "#e74c3c" if v < 0 else "#888"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, f"{v:+.2f}")

    @admin.display(description="DD from Peak %")
    def dd_pct_colored(self, obj):
        v = float(obj.drawdown_from_peak or 0)
        color = "#e74c3c" if v >= 7 else "#e67e22" if v >= 3 else "#27ae60"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, f"{v:.2f}%")

    @admin.display(description="Trader")
    def trader_link(self, obj):
        url = reverse("admin:simulator_tradingaccount_change", args=[obj.account_id])
        user = getattr(obj.account, "user", None)
        label = getattr(user, "username", f"#{obj.account_id}")
        return format_html('<a href="{}">{}</a>', url, label)

    list_display = (
        "id", "trader_link", "date",
        "balance_start", "balance_end",
        "daily_pnl_colored", "daily_pnl_pct",
        "peak_balance", "dd_pct_colored",
    )
    list_filter = ("date", "account__tier")
    search_fields = ("account__user__username", "account__user__email")
    readonly_fields = (
        "account", "date", "balance_start", "balance_end",
        "daily_pnl", "daily_pnl_pct", "peak_balance", "drawdown_from_peak",
    )
    ordering = ("-date", "-id")
    date_hierarchy = "date"


# ─────────────────────────────────────────────
# TraderScore
# ─────────────────────────────────────────────

@admin.register(TraderScore)
class TraderScoreAdmin(admin.ModelAdmin):

    @admin.display(description="Classification")
    def class_badge(self, obj):
        bg, fg = _CLASS_COLORS.get(obj.trader_class, ("#1a1a2a", "#aaa"))
        icon = {
            "ELITE": "★", "CONSISTENT": "✓", "NORMAL": "·",
            "GAMBLER": "🎰", "MARTINGALE": "↑↑", "RISKY": "⚠",
            "SCALPER": "⚡", "TOXIC": "☠",
        }.get(obj.trader_class, "·")
        return format_html(
            '<span style="background:{};color:{};padding:4px 14px;border-radius:20px;'
            'font-size:12px;font-weight:800;letter-spacing:.06em;white-space:nowrap">{} {}</span>',
            bg, fg, icon, obj.trader_class,
        )

    @admin.display(description="Danger")
    def danger_indicator(self, obj):
        tox = float(obj.toxicity_score or 0)
        gam = float(obj.gambler_score  or 0)
        mart = float(obj.martingale_rate or 0) * 100
        danger = max(tox, gam, mart)
        if danger >= 70:
            color, label = "#ef5350", "HIGH"
        elif danger >= 40:
            color, label = "#e67e22", "MED"
        else:
            color, label = "#27ae60", "LOW"
        bar_w = min(int(danger), 100)
        return format_html(
            '<div style="display:flex;align-items:center;gap:6px;">'
            '<div style="background:rgba(255,255,255,.06);border-radius:3px;width:60px;height:6px;overflow:hidden;">'
            '<div style="width:{}%;height:6px;background:{};border-radius:3px;"></div></div>'
            '<span style="color:{};font-size:11px;font-weight:700;">{}</span>'
            '</div>',
            bar_w, color, color, label,
        )

    @admin.display(description="Win Rate")
    def win_rate_display(self, obj):
        v = float(obj.win_rate or 0)
        color = "#27ae60" if v >= 55 else "#e67e22" if v >= 40 else "#e74c3c"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, f"{v:.1f}%")

    @admin.display(description="Profit Factor")
    def pf_display(self, obj):
        v = float(obj.profit_factor or 0)
        color = "#27ae60" if v >= 1.5 else "#e67e22" if v >= 1.0 else "#e74c3c"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, f"{v:.2f}")

    @admin.display(description="Consistency")
    def consistency_display(self, obj):
        v = float(obj.consistency_score or 0)
        color = "#27ae60" if v >= 60 else "#e67e22" if v >= 40 else "#e74c3c"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, f"{v:.1f}")

    @admin.display(description="Martingale %")
    def martingale_display(self, obj):
        v = float(obj.martingale_rate or 0) * 100
        color = "#e74c3c" if v >= 25 else "#e67e22" if v >= 10 else "#27ae60"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, f"{v:.1f}%")

    @admin.display(description="Routing")
    def routing_badge(self, obj):
        colors = {
            "ELITE":           ("#0a2a1a", "#00e676"),
            "INTERNAL":        ("#1a1a2a", "#7986cb"),
            "REVIEW":          ("#2a1a00", "#ffa726"),
            "HEDGE_CANDIDATE": ("#2a0000", "#ef5350"),
        }
        bg, fg = colors.get(obj.routing_profile, ("#1a1a1a", "#aaa"))
        return _badge(obj.routing_profile, bg, fg)

    @admin.display(description="Hold Avg")
    def hold_time_display(self, obj):
        secs = float(obj.avg_hold_time_seconds or 0)
        if secs >= 3600:
            return f"{secs/3600:.1f}h"
        if secs >= 60:
            return f"{secs/60:.1f}m"
        return f"{secs:.0f}s"

    @admin.display(description="Toxicity")
    def toxicity_display(self, obj):
        v = float(obj.toxicity_score or 0)
        color = "#e74c3c" if v >= 70 else "#e67e22" if v >= 40 else "#27ae60"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, f"{v:.1f}")

    @admin.display(description="Gambler")
    def gambler_display(self, obj):
        v = float(obj.gambler_score or 0)
        color = "#f1c40f" if v >= 60 else "#e67e22" if v >= 30 else "#27ae60"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, f"{v:.1f}")

    @admin.display(description="Freq/day")
    def freq_display(self, obj):
        v = float(obj.trade_frequency or 0)
        color = "#e74c3c" if v >= 20 else "#e67e22" if v >= 10 else "#27ae60"
        return format_html('<span style="color:{};font-weight:700">{}</span>', color, f"{v:.1f}")

    @admin.display(description="Trader")
    def trader_link(self, obj):
        url = reverse("admin:simulator_tradingaccount_change", args=[obj.account_id])
        user = getattr(obj.account, "user", None)
        label = getattr(user, "username", f"#{obj.account_id}")
        return format_html('<a href="{}">{}</a>', url, label)

    list_display = (
        "id", "trader_link",
        "class_badge", "routing_badge", "danger_indicator",
        "toxicity_display", "gambler_display",
        "win_rate_display", "pf_display", "consistency_display",
        "martingale_display", "hold_time_display", "freq_display",
        "last_evaluated",
    )
    list_filter = ("trader_class", "routing_profile", "last_evaluated")
    search_fields = ("account__user__username", "account__user__email")
    readonly_fields = (
        "account", "trader_class", "routing_profile",
        "win_rate", "profit_factor", "avg_lot_size", "consistency_score",
        "avg_rr", "pnl_volatility",
        "martingale_rate", "lot_growth_rate", "scalping_ratio",
        "avg_hold_time_seconds", "toxicity_score", "gambler_score",
        "trade_frequency", "max_consecutive_losses", "max_consecutive_wins",
        "last_evaluated",
    )
    fieldsets = (
        ("Classification", {"fields": ("account", "trader_class", "routing_profile", "last_evaluated")}),
        ("Performance", {"fields": ("win_rate", "profit_factor", "avg_lot_size", "consistency_score", "avg_rr", "pnl_volatility")}),
        ("Behavioral Signals", {"fields": (
            "martingale_rate", "lot_growth_rate", "scalping_ratio",
            "avg_hold_time_seconds", "toxicity_score", "gambler_score",
            "trade_frequency", "max_consecutive_losses", "max_consecutive_wins",
        )}),
    )
    ordering = ("-last_evaluated",)

    actions = [recalc_trader_scores]


# ─────────────────────────────────────────────
# Purchase / Deposit
# ─────────────────────────────────────────────

@admin.register(Purchase)
class PurchaseAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "tier", "code", "used", "created_at")
    list_filter = ("tier", "used", "created_at")
    search_fields = ("user__username", "user__email", "code")
    readonly_fields = ("created_at",)


@admin.register(Deposit)
class DepositAdmin(UnifiedDepositAdminMixin, admin.ModelAdmin):
    @admin.display(description="Status")
    def status_badge(self, obj):
        colors = {
            "finished":  ("#0a2a1a", "#27ae60"),
            "confirmed": ("#0a2218", "#26a69a"),
            "failed":    ("#2a0000", "#e74c3c"),
            "expired":   ("#1a1a1a", "#888"),
            "pending":   ("#1a1a2a", "#7986cb"),
            "waiting":   ("#1a1a2a", "#3498db"),
        }
        bg, fg = colors.get(obj.status, ("#1a1a1a", "#aaa"))
        return _badge(obj.get_status_display(), bg, fg)

    @admin.display(description="Challenge?", boolean=True)
    def is_challenge(self, obj):
        return obj.challenge_product_id is not None

    list_display  = ("id", "user", "amount_usd", "crypto_currency", "status_badge", "is_challenge", "credited", "created_at", "confirmed_at")
    list_filter   = ("status", "crypto_currency", "credited", "created_at")
    search_fields = ("user__username", "user__email", "nowpayments_payment_id")
    ordering      = ("-created_at",)
    date_hierarchy = "created_at"
    readonly_fields = ("created_at", "confirmed_at", "nowpayments_payment_id", "nowpayments_invoice_url")


# ─────────────────────────────────────────────
# Exposure / Dealer Analytics
# ─────────────────────────────────────────────

@admin.action(description="📸 Guardar Snapshot de Exposición DEMO")
def take_exposure_snapshot(modeladmin, request, queryset):
    from .exposure_engine import save_snapshot
    try:
        snap = save_snapshot("demo")
    except ValueError as exc:
        return modeladmin.message_user(request, str(exc), level=messages.WARNING)
    modeladmin.message_user(
        request,
        f"Snapshot #{snap.pk} guardado — net=${float(snap.net_exposure_usd):,.2f}, "
        f"{snap.total_open_positions} posiciones.",
    )


class SymbolExposureInline(admin.TabularInline):
    model = SymbolExposure
    extra = 0
    can_delete = False
    readonly_fields = (
        "symbol", "long_usd", "short_usd", "net_usd",
        "trader_count", "concentration_pct", "unrealized_pnl", "is_high_risk",
    )
    fields = readonly_fields
    ordering = ("-concentration_pct",)

    def has_add_permission(self, request, obj=None):
        return False


class TraderClassExposureInline(admin.TabularInline):
    model = TraderClassExposure
    extra = 0
    can_delete = False
    readonly_fields = (
        "trader_class", "routing_profile", "account_count",
        "long_usd", "short_usd", "net_usd", "unrealized_pnl",
    )
    fields = readonly_fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(BrokerSnapshot)
class BrokerSnapshotAdmin(admin.ModelAdmin):

    # ── display helpers ──

    @admin.display(description="Net Exposure")
    def net_col(self, obj):
        v = float(obj.net_exposure_usd)
        color = "#ef5350" if abs(v) > 10000 else "#e67e22" if abs(v) > 5000 else "#27ae60"
        return format_html('<span style="color:{};font-weight:700">{}</span>',
                           color, f"${v:+,.2f}")

    @admin.display(description="UPnL")
    def upnl_col(self, obj):
        v = float(obj.total_unrealized_pnl)
        color = "#27ae60" if v >= 0 else "#ef5350"
        return format_html('<span style="color:{};font-weight:700">{}</span>',
                           color, f"${v:+,.2f}")

    @admin.display(description="Broker PnL (sim)")
    def broker_pnl_col(self, obj):
        v = float(obj.broker_pnl_unrealized)
        color = "#27ae60" if v >= 0 else "#ef5350"
        return format_html('<span style="color:{};font-weight:700">{}</span>',
                           color, f"${v:+,.2f}")

    @admin.display(description="Flags")
    def flags_col(self, obj):
        n = len(obj.risk_flags or [])
        if n == 0:
            return format_html('<span style="color:#27ae60">✓ 0</span>')
        color = "#ef5350" if any(f.get("severity") == "HIGH" for f in obj.risk_flags) else "#e67e22"
        return format_html('<span style="color:{};font-weight:700">⚠ {}</span>', color, n)

    @admin.display(description="Live Analytics")
    def live_link(self, obj):
        url = reverse("admin:broker_live_analytics")
        return format_html('<a href="{}">→ Live Desk</a>', url)

    list_display = (
        "id", "created_at", "risk_scope",
        "total_accounts", "total_open_positions",
        "net_col", "upnl_col", "broker_pnl_col",
        "internal_exposure_usd", "hedge_candidate_usd",
        "flags_col", "live_link",
    )
    list_filter  = ("risk_scope", "created_at")
    readonly_fields = (
        "created_at", "risk_scope", "total_accounts", "total_open_positions",
        "total_long_usd", "total_short_usd", "net_exposure_usd",
        "total_unrealized_pnl", "total_realized_pnl_today",
        "internal_exposure_usd", "review_exposure_usd", "hedge_candidate_usd",
        "broker_pnl_unrealized", "broker_pnl_today", "risk_flags",
    )
    inlines  = [SymbolExposureInline, TraderClassExposureInline]
    actions  = [take_exposure_snapshot]
    ordering = ("-created_at",)

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["live_url"]     = reverse("admin:broker_live_analytics")
        extra_context["snapshot_url"] = reverse("admin:broker_take_snapshot")
        return super().changelist_view(request, extra_context)

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "live/",
                self.admin_site.admin_view(self.live_analytics_view),
                name="broker_live_analytics",
            ),
            path(
                "snapshot/",
                self.admin_site.admin_view(self.take_snapshot_view),
                name="broker_take_snapshot",
            ),
            path(
                "shadow-exposure/",
                self.admin_site.admin_view(self.shadow_exposure_view),
                name="broker_shadow_exposure",
            ),
        ]
        return custom + urls

    def live_analytics_view(self, request):
        from .exposure_engine import compute_live_analytics
        from django.core.exceptions import PermissionDenied
        from .hedge_prices import SCOPES
        scope = request.GET.get("scope", "demo")
        if not self.has_view_permission(request) or scope not in SCOPES:
            raise PermissionDenied
        data = compute_live_analytics(scope)

        # Build risk-flag severity counts
        high_flags   = [f for f in data["risk_flags"] if f.get("severity") == "HIGH"]
        medium_flags = [f for f in data["risk_flags"] if f.get("severity") == "MEDIUM"]

        # Long/Short ratio
        total_gross = data["total_long_usd"] + data["total_short_usd"]
        long_pct    = round(data["total_long_usd"]  / total_gross * 100, 1) if total_gross else 50.0
        short_pct   = round(data["total_short_usd"] / total_gross * 100, 1) if total_gross else 50.0

        context = dict(
            self.admin_site.each_context(request),
            title      = "Broker Exposure Desk — Live Analytics",
            data       = data,
            high_flags = high_flags,
            medium_flags = medium_flags,
            long_pct   = long_pct,
            short_pct  = short_pct,
            snapshot_url = reverse("admin:broker_take_snapshot"),
        )
        return render(request, "admin/broker_analytics.html", context)

    def take_snapshot_view(self, request):
        from .exposure_engine import save_snapshot
        from django.core.exceptions import PermissionDenied
        from django.http import HttpResponseNotAllowed
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self.has_add_permission(request):
            raise PermissionDenied
        scope = request.POST.get("scope", "demo")
        try:
            snap = save_snapshot(scope)
        except ValueError as exc:
            messages.warning(request, str(exc))
            return redirect("admin:broker_live_analytics")
        messages.success(request, f"Captura {scope} #{snap.pk} guardada.")
        return redirect(reverse("admin:broker_live_analytics") + "?scope=" + scope)

    def shadow_exposure_view(self, request):
        """
        BOOK-06e — read-only observability surface for
        calculate_shadow_broker_exposure() (BOOK-06d). Restricted to
        is_superuser (approved 2026-07-27) — stricter than
        live_analytics_view's plain is_staff, because this screen still
        exposes an experimental calculation used only for architectural/
        business validation while the Dealing Desk stays in Shadow Mode.
        May be relaxed to is_staff once the calculation exits Shadow Mode
        — that is a future, separately-authorized decision, not made here.

        Computed strictly on demand, on every GET — no cache, no Celery,
        same discipline as live_analytics_view. Never writes anything:
        calculate_shadow_broker_exposure() itself is read-only by
        contract (BOOK-06d), and this view adds no write of its own.

        The outer try/except is a second, defensive layer — the same
        "belt and suspenders" already used throughout BOOK-04/05/06's own
        call sites — on top of calculate_shadow_broker_exposure()'s own
        internal fail-open contract (which already never raises): a
        failure anywhere in this view (bad filter value, unexpected
        error) must never produce a 500, only a visible warning with an
        all-zero comparison.
        """
        from django.core.exceptions import PermissionDenied

        if not request.user.is_superuser:
            raise PermissionDenied("Esta vista requiere permisos de superusuario.")

        from .broker_risk_shadow import ShadowExposureComparison, calculate_shadow_broker_exposure

        filters = {}
        calc_failed = False

        try:
            symbol = (request.GET.get("symbol") or "").strip()
            if symbol:
                filters["symbol"] = symbol

            account_id_raw = (request.GET.get("account_id") or "").strip()
            if account_id_raw:
                try:
                    filters["account_id"] = int(account_id_raw)
                except ValueError:
                    messages.warning(request, f"account_id inválido ignorado: {account_id_raw!r}")

            account_type = (request.GET.get("account_type") or "").strip()
            if account_type:
                filters["account_type"] = account_type

            status = (request.GET.get("status") or "").strip()
            if status:
                filters["status"] = status

            trader_class = (request.GET.get("trader_class") or "").strip()
            if trader_class:
                filters["trader_class"] = trader_class

            if not account_type:
                # Preserve a single existing class in an isolated environment.
                from .models import Position
                classes = list(Position.objects.order_by().values_list(
                    "account__account_type", flat=True).distinct()[:2])
                filters["account_type"] = classes[0] if len(classes) == 1 else "DEMO"
            comparison = calculate_shadow_broker_exposure(**filters)
            calc_failed = comparison.generated_at is None
        except Exception as exc:
            import logging
            logging.getLogger("simulator.admin").error(
                "[admin] shadow exposure view failed: %r", exc, exc_info=True,
            )
            comparison = ShadowExposureComparison()
            calc_failed = True

        # BOOK-06h.3 — read-only canary status indicator (closes RC-1
        # Finding F-05's UI half). Plain settings reads, same pattern
        # already used by broker_risk.py's own gate — no write, no
        # form, no action, nothing here can change the configuration.
        # Deliberately distinct from `comparison` above: this reflects
        # the REAL canary configuration consumed by
        # broker_risk.py::validate_new_order(); the shadow numbers
        # above are a separate, always-global preview (never scoped to
        # this allowlist) — see broker_risk_shadow.py's own docstring.
        from django.conf import settings as _dj_settings
        canary_enabled = bool(getattr(_dj_settings, "DEALING_DESK_EXPOSURE_ENABLED", False))
        canary_account_count = len(getattr(_dj_settings, "DEALING_DESK_EXPOSURE_ACCOUNT_IDS", frozenset()))

        context = dict(
            self.admin_site.each_context(request),
            title="Shadow Exposure Observability (BOOK-06e)",
            comparison=comparison,
            calc_failed=calc_failed,
            applied_filters=filters,
            live_url=reverse("admin:broker_live_analytics"),
            canary_enabled=canary_enabled,
            canary_account_count=canary_account_count,
        )
        return render(request, "admin/shadow_exposure_observability.html", context)


# ─────────────────────────────────────────────
# WithdrawalRequest
# ─────────────────────────────────────────────

import logging as _logging
_wlog = _logging.getLogger(__name__)


def _mask_wallet(addr: str) -> str:
    if not addr or len(addr) <= 10:
        return addr
    return f"{addr[:6]}...{addr[-4:]}"


def _apply_second_approval(wr, actor):
    """
    WITHDRAWAL-SECURITY-EXTENSION-01 — lock order WithdrawalRequest ONLY
    (same as submit_withdrawal_to_provider's own lock, payout_orchestrator.py:138
    — no Wallet, no network call inside this atomic block).

    For required_approvals==1 rows: no-op, returns (True, None) immediately
    — today's single-approval behavior, unchanged.

    For required_approvals==2 rows: requires first_approved_by already set
    by a DIFFERENT admin than *actor* (first_approve_withdrawals below);
    records second_approved_by/at. Idempotent — a second click by the same
    admin after already recording the approval just proceeds (does not
    error), since submit_withdrawal_to_provider()'s own claim-check
    (WithdrawalAlreadyClaimed / ActivePayoutAttemptExists) is the real
    guard against a duplicate payout submission.

    Returns (ok: bool, error_message: str | None).
    """
    with transaction.atomic():
        wr_locked = WithdrawalRequest.objects.select_for_update().get(pk=wr.pk)
        if wr_locked.status != WithdrawalRequest.STATUS_PENDING:
            return False, f"#{wr_locked.id}: ya no está pendiente (status={wr_locked.status})."
        if wr_locked.required_approvals <= 1:
            return True, None
        if wr_locked.first_approved_by_id is None:
            return False, f"#{wr_locked.id}: requiere primera aprobación (retiro > $1,000) antes de esta."
        if wr_locked.first_approved_by_id == actor.id:
            return False, f"#{wr_locked.id}: el mismo admin no puede dar ambas aprobaciones."
        if wr_locked.second_approved_by_id is None:
            wr_locked.second_approved_by = actor
            wr_locked.second_approved_at = now()
            wr_locked.save(update_fields=["second_approved_by", "second_approved_at"])
    return True, None


@admin.action(description="1️⃣ Primera aprobación (retiros > $1,000)")
def first_approve_withdrawals(modeladmin, request, queryset):
    """
    WITHDRAWAL-SECURITY-EXTENSION-01 — records the FIRST of two required
    approvals for a WithdrawalRequest with required_approvals==2. Does NOT
    call submit_withdrawal_to_provider() and does NOT touch payout_orchestrator
    at all — that only happens from the existing approve_withdrawals action
    below, once a DIFFERENT admin approves a second time. No-op
    (informational skip) for required_approvals==1 rows — use the normal
    "Aprobar" action for those, exactly as before this block.
    """
    pending = queryset.filter(status=WithdrawalRequest.STATUS_PENDING)
    if not pending.exists():
        modeladmin.message_user(request, "No hay retiros pendientes seleccionados.", messages.WARNING)
        return

    done, skipped, errs = 0, 0, []
    for wr in pending:
        with transaction.atomic():
            wr_locked = WithdrawalRequest.objects.select_for_update().get(pk=wr.pk)
            if wr_locked.status != WithdrawalRequest.STATUS_PENDING:
                errs.append(f"#{wr_locked.id}: ya no está pendiente.")
                continue
            if wr_locked.required_approvals <= 1:
                skipped += 1
                continue
            if wr_locked.first_approved_by_id is not None:
                skipped += 1
                continue
            wr_locked.first_approved_by = request.user
            wr_locked.first_approved_at = now()
            wr_locked.save(update_fields=["first_approved_by", "first_approved_at"])
            done += 1
        if wr_locked.first_approved_by_id == request.user.id and wr_locked.first_approved_at:
            try:
                from .audit import log_audit, EV_WITHDRAW_FIRST_APPROVED
                log_audit(
                    request, EV_WITHDRAW_FIRST_APPROVED,
                    f"Withdrawal #{wr.id} first-approved by {request.user.username}",
                    detail={"withdrawal_id": wr.id},
                )
            except Exception:
                pass

    if done:
        modeladmin.message_user(
            request,
            f"{done} retiro(s) con primera aprobación registrada. "
            "Falta un admin DISTINTO para la segunda aprobación y envío.",
            messages.SUCCESS,
        )
    if skipped:
        modeladmin.message_user(
            request,
            f"{skipped} retiro(s) omitidos (ya tenían 1ª aprobación, o requieren solo 1 — usa 'Aprobar').",
            messages.WARNING,
        )
    for e in errs:
        modeladmin.message_user(request, f"Error — {e}", messages.ERROR)


from . import staff_access as _staff
first_approve_withdrawals = _staff.signature(_staff.FIRST)(first_approve_withdrawals)


@admin.action(description="Aprobación final · procesar por el proveedor habilitado")
def approve_withdrawals(modeladmin, request, queryset):
    """
    FIX-02A.2 — reduced to: minimal pre-check, call the orchestrator,
    present the outcome. No NowPayments payload construction, no
    requests-exception interpretation, no direct write of provider
    refs, and — the regression this block exists to close — NO rollback
    to 'pending' after the payout attempt has been created. See
    simulator/payout_orchestrator.py::submit_withdrawal_to_provider()
    for the actual sequence (estimate -> TXN1 -> create_payout -> TXN2).

    WITHDRAWAL-SECURITY-EXTENSION-01 — the ONLY change in this function is
    the _apply_second_approval() gate right below, inserted before the call
    to submit_withdrawal_to_provider(). For required_approvals==1 rows it's
    a no-op (identical to before this block). For required_approvals==2
    rows, this action now doubles as the "second approval" step — a
    different admin than first_approve_withdrawals' actor must be the one
    clicking this. submit_withdrawal_to_provider() itself is completely
    unmodified.
    """
    from django.urls import reverse as _rev

    from .payout_orchestrator import EstimateFailed, WithdrawalAlreadyClaimed, submit_withdrawal_to_provider
    from .payout_routing import new_withdrawal_adapter
    from .payout_state_machine import ActivePayoutAttemptExists

    pending = queryset.filter(status=WithdrawalRequest.STATUS_PENDING)
    if not pending.exists():
        modeladmin.message_user(request, "No hay retiros pendientes seleccionados.", messages.WARNING)
        return

    cb_url = request.build_absolute_uri(_rev("simulator:withdraw_payout_callback"))

    ok, unknown, errs = 0, 0, []
    for wr in pending:
        # ── WITHDRAWAL-SECURITY-EXTENSION-01 gate — the ONLY insertion point.
        # Everything from here down is the pre-existing FIX-02A.2 code, untouched. ──
        approval_ok, approval_err = _apply_second_approval(wr, request.user)
        if not approval_ok:
            errs.append(approval_err)
            continue

        try:
            result = submit_withdrawal_to_provider(
                wr, adapter=new_withdrawal_adapter(wr), actor=request.user, callback_url=cb_url, request=request,
            )
        except (WithdrawalAlreadyClaimed, ActivePayoutAttemptExists) as exc:
            _wlog.warning("[admin] approve wr #%d skipped — %s", wr.pk, exc)
            continue
        except EstimateFailed as exc:
            _wlog.error("[admin] approve wr #%d estimate failed: %s", wr.pk, exc)
            errs.append(f"#{wr.id}: no se pudo estimar el monto — reintenta. Detalle: {exc}")
            continue
        except Exception as exc:
            _wlog.error("[admin] approve withdrawal #%d failed unexpectedly: %s", wr.id, exc, exc_info=True)
            errs.append(f"#{wr.id}: error inesperado — {exc}")
            continue

        if result["outcome"] == "processing":
            ok += 1
        elif result["outcome"] == "unknown":
            unknown += 1
        else:  # "failed" — rejected pre-send, already refunded by the orchestrator
            errs.append(f"#{wr.id}: rechazado por el provider antes de enviarse — reembolsado automáticamente.")

    if ok:
        modeladmin.message_user(request, f"{ok} retiro(s) aprobados y enviados.", messages.SUCCESS)
    if unknown:
        modeladmin.message_user(
            request,
            f"{unknown} retiro(s) quedaron en estado ambiguo (sin confirmación del provider) — "
            "requieren reconciliación. NO reintentar manualmente.",
            messages.WARNING,
        )
    for e in errs:
        modeladmin.message_user(request, f"Error — {e}", messages.ERROR)


approve_withdrawals = _staff.signature(_staff.FINAL)(approve_withdrawals)


@admin.action(description="🔁 Reintentar envío (retiros auto-autorizados ≤ $1,000)")
def retry_auto_authorized_payout(modeladmin, request, queryset):
    """
    WITHDRAWAL-POLICY-CORRECTION-01 — operational retry, NOT an approval.

    Withdrawals <=$1,000 are AUTO-AUTHORIZED at creation (KYC + TOTP +
    email OTP + verified/ACTIVE wallet + cooldown + balance already
    verified — see withdraw_otp_verify_view._finalize()) and submitted to
    the provider immediately, with NO staff review. If that automatic
    submission fails BEFORE the provider accepts it (EstimateFailed, or
    any exception raised before submit_withdrawal_to_provider()'s TXN1
    durably creates a PayoutAttempt), the WithdrawalRequest is left
    exactly as it was: status=PENDING, reviewed_by=None. This action lets
    staff nudge that submission again — it does NOT re-authorize anything
    (the authorization already happened and is not staff's to grant), so
    it calls submit_withdrawal_to_provider() with actor=None, exactly like
    the original auto-path — reviewed_by stays None and the orchestrator's
    own EV_WITHDRAW_APPROVED audit line still reads "system
    (auto-authorized)", never the retrying admin's username. The admin who
    triggered the retry is recorded separately, via
    EV_WITHDRAW_PAYOUT_RETRY_TRIGGERED, as an operational action, not an
    approval.

    Eligibility is deliberately narrow and self-verifying:
      status=PENDING + required_approvals=1
    derive_withdrawal_status() (payout_state_machine.py) maps every
    PayoutAttempt status (SUBMITTED/PROCESSING/UNKNOWN/COMPLETED/FAILED)
    to something other than "pending" — so a row still PENDING here is
    structural proof that NO PayoutAttempt was ever durably created for
    it, making a fresh submit_withdrawal_to_provider() call safe (no
    duplicate PayoutAttempt, no duplicate Wallet debit — the debit already
    happened once, at WithdrawalRequest creation, and is never repeated by
    this function). required_approvals=2 rows are excluded unconditionally
    — they follow the unmodified dual-approval flow only. Rows already in
    PROCESSING/UNKNOWN (an attempt exists) are excluded by the same
    status!=PENDING fact and remain exclusively under the existing
    reconciliation service — this action never touches them.
    """
    from django.urls import reverse as _rev

    from .payout_orchestrator import EstimateFailed, WithdrawalAlreadyClaimed, submit_withdrawal_to_provider
    from .payout_routing import new_withdrawal_adapter
    from .payout_state_machine import ActivePayoutAttemptExists
    from .audit import log_audit, EV_WITHDRAW_PAYOUT_RETRY_TRIGGERED

    eligible = queryset.filter(
        status=WithdrawalRequest.STATUS_PENDING, required_approvals=1,
    )
    if not eligible.exists():
        modeladmin.message_user(
            request,
            "Ningún retiro elegible seleccionado (solo aplica a retiros "
            "auto-autorizados ≤ $1,000 que quedaron pendientes de envío).",
            messages.WARNING,
        )
        return

    cb_url = request.build_absolute_uri(_rev("simulator:withdraw_payout_callback"))

    ok, unknown, errs = 0, 0, []
    for wr in eligible:
        log_audit(
            request, EV_WITHDRAW_PAYOUT_RETRY_TRIGGERED,
            f"Withdrawal #{wr.id} payout retry triggered by {request.user.username}",
            detail={
                "withdrawal_id": wr.id,
                "triggered_by": request.user.username,
                "reason": "operational_retry_after_submission_failure",
            },
        )
        try:
            # actor=None — same as the original auto-path. This is a retry
            # of an already-authorized withdrawal, never a new approval.
            result = submit_withdrawal_to_provider(
                wr, adapter=new_withdrawal_adapter(wr), actor=None, callback_url=cb_url, request=request,
            )
        except (WithdrawalAlreadyClaimed, ActivePayoutAttemptExists) as exc:
            _wlog.warning("[admin] retry wr #%d skipped — %s", wr.pk, exc)
            continue
        except EstimateFailed as exc:
            _wlog.error("[admin] retry wr #%d estimate failed: %s", wr.pk, exc)
            errs.append(f"#{wr.id}: no se pudo estimar el monto — reintenta más tarde. Detalle: {exc}")
            continue
        except Exception as exc:
            _wlog.error("[admin] retry withdrawal #%d failed unexpectedly: %s", wr.id, exc, exc_info=True)
            errs.append(f"#{wr.id}: error inesperado — {exc}")
            continue

        if result["outcome"] == "processing":
            ok += 1
        elif result["outcome"] == "unknown":
            unknown += 1
        else:  # "failed" — rejected pre-send, already refunded by the orchestrator
            errs.append(f"#{wr.id}: rechazado por el provider antes de enviarse — reembolsado automáticamente.")

    if ok:
        modeladmin.message_user(request, f"{ok} retiro(s) reenviados exitosamente.", messages.SUCCESS)
    if unknown:
        modeladmin.message_user(
            request,
            f"{unknown} retiro(s) quedaron en estado ambiguo (sin confirmación del provider) — "
            "requieren reconciliación. NO reintentar manualmente.",
            messages.WARNING,
        )
    for e in errs:
        modeladmin.message_user(request, f"Error — {e}", messages.ERROR)


retry_auto_authorized_payout = superuser_required_action(retry_auto_authorized_payout)


_WITHDRAW_REASONS = {
    "destination": "Revisa los datos de la cartera de destino.",
    "verification": "Se requiere completar la verificación con soporte.",
    "customer": "Cancelación solicitada por el titular.",
    "review": "Contacta con soporte para revisar la solicitud.",
}


@admin.action(description="❌ Rechazar — devolver fondos al wallet")
def reject_withdrawals(modeladmin, request, queryset):
    """
    FIX-02A.3 — lock order corrected to match the global invariant
    (Design Lock Correction #2, FIX-02A.2): Wallet -> WithdrawalRequest
    whenever Wallet participates (no PayoutAttempt exists for a PENDING
    WithdrawalRequest, so it never enters this chain). Previously this
    locked WithdrawalRequest first and only reached Wallet's own lock
    indirectly inside credit_wallet() — the exact inverse order used by
    _apply_confirmed_failure_with_refund() in payout_orchestrator.py.
    No live deadlock was ever provable (reject only ever touches PENDING
    rows, which never have a PayoutAttempt, so it never contended with
    that function) — but the whole point of a single global lock order
    is to not have to re-derive that argument every time new code is
    added. wallet_id is resolved via an UNLOCKED preview read first
    (get_or_create_wallet) and never trusted for anything but which row
    to lock next — the real decision is re-derived after both locks are
    held, exactly like _apply_confirmed_failure_with_refund does.
    """
    from .wallet_ledger import credit_wallet, get_or_create_wallet
    from .models import WalletTransaction
    from django.db import transaction as _tx

    pending = queryset.filter(status=WithdrawalRequest.STATUS_PENDING)
    if not pending.exists():
        modeladmin.message_user(request, "No hay retiros pendientes seleccionados.", messages.WARNING)
        return

    # Freeze the selected IDs for confirmation. Never expand "all" on the second POST.
    if request.method != "POST":
        return
    reason_code = request.POST.get("withdraw_reason", "")
    reason = _WITHDRAW_REASONS.get(reason_code)
    if request.POST.get("select_across") == "1":
        modeladmin.message_user(request, "Selecciona los retiros que quieras revisar en esta página.", messages.WARNING)
        return
    if not reason:
        from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
        selected = list(pending.values_list("pk", flat=True))
        return render(request, "admin/simulator/withdrawal_reject.html", {
            **modeladmin.admin_site.each_context(request),
            "title": "Revisar el rechazo de retiros",
            "selected": selected, "checkbox": ACTION_CHECKBOX_NAME,
            "reasons": _WITHDRAW_REASONS.items(),
        })

    count = 0
    for wr in pending:
        try:
            # Preview — NO lock. Only resolves which Wallet row to lock
            # next; never trusted for any decision below.
            wallet_preview, _ = get_or_create_wallet(wr.user)
            wallet_id = wallet_preview.id

            with _tx.atomic():
                # 1. Wallet first — global lock order.
                Wallet.objects.select_for_update().get(pk=wallet_id)

                # 2. WithdrawalRequest second — re-check status under
                #    the row lock, prevents double-rejection race AND
                #    an approve-vs-reject race (see module docstring
                #    above and FIX-02A.3 design lock).
                wr_locked = WithdrawalRequest.objects.select_for_update().filter(
                    pk=wr.pk,
                    status=WithdrawalRequest.STATUS_PENDING,
                ).first()
                if wr_locked is None:
                    _wlog.warning("[admin] reject wr #%d skipped — status changed concurrently", wr.pk)
                    continue

                debit_matches = WalletTransaction.objects.filter(
                    pk=wr_locked.debit_tx_id, wallet_id=wallet_id, tx_type=WalletTransaction.TX_WITHDRAW,
                    amount=-wr_locked.amount_usd,
                ).exists()
                if (not debit_matches or wr_locked.user_id != wr.user_id or wr_locked.user_id == request.user.pk
                        or wr_locked.np_payout_id or wr_locked.np_batch_id
                        or PayoutAttempt.objects.filter(withdrawal_request=wr_locked).exists()):
                    modeladmin.message_user(request, f"Retiro #{wr.pk} excluido. Requiere revisión.", messages.WARNING)
                    continue

                # Transition before the money movement — same ordering
                # convention _apply_confirmed_failure_with_refund uses.
                WithdrawalRequest.objects.filter(pk=wr_locked.pk).update(
                    admin_note  = (wr_locked.admin_note + "\n" + reason).strip(),
                    status      = WithdrawalRequest.STATUS_REJECTED,
                    reviewed_by = request.user,
                    reviewed_at = now(),
                )

                # Re-locks the SAME Wallet row already held above —
                # re-entrant select_for_update() on a row this same
                # transaction already locked is a no-op (documented in
                # wallet_ledger.py, already relied on by
                # _apply_confirmed_failure_with_refund). If this raises,
                # the whole atomic() block rolls back — the WR update
                # above is undone too, so a WR can never end up
                # REJECTED without its refund landing in the same commit.
                credit_wallet(
                    wallet_id,
                    wr_locked.amount_usd,
                    WalletTransaction.TX_CORRECTION,
                    note=f"Refund — retiro #{wr_locked.id} rechazado por admin",
                    initiated_by=request.user,
                )

            from .audit import log_audit, EV_WITHDRAW_REJECTED
            log_audit(
                request, EV_WITHDRAW_REJECTED,
                f"Withdrawal #{wr.id} rejected by {request.user.username} — ${wr.amount_usd} refunded",
                detail={
                    "withdrawal_id": wr.id,
                    "amount_usd": str(wr.amount_usd),
                    "currency": wr.crypto_currency,
                    "rejection_reason": reason_code,
                    "reviewed_by": request.user.username,
                },
            )
            try:
                from .withdrawal_emails import send_withdrawal_status_email, EVENT_REJECTED
                # Never pass staff notes to the customer's message.
                wr.admin_note = reason
                send_withdrawal_status_email(wr, EVENT_REJECTED)
            except Exception as mail_exc:
                _wlog.warning("[admin] reject email queuing failed wr=%d: %s", wr.id, mail_exc)
            count += 1
        except Exception as exc:
            _wlog.error("[admin] reject withdrawal #%d failed: %s", wr.id, exc, exc_info=True)
            modeladmin.message_user(request, f"Error #{wr.id}: {exc}", messages.ERROR)

    if count:
        modeladmin.message_user(request, f"{count} retiro(s) rechazados y fondos devueltos.", messages.SUCCESS)


reject_withdrawals = superuser_required_action(reject_withdrawals)


@admin.register(WithdrawalRequest)
class WithdrawalRequestAdmin(admin.ModelAdmin):
    def has_module_permission(self, request):
        return super().has_module_permission(request) or self._signer(request)

    def _signer(self, request):
        return _staff.enforced() and any(_staff.can_sign(request, code) for code in _staff.SIGNATURES)

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) or self._signer(request)

    def get_actions(self, request):
        actions = super().get_actions(request)
        if _staff.enforced() and not request.user.is_superuser:
            allowed = {first_approve_withdrawals.__name__: _staff.FIRST,
                       approve_withdrawals.__name__: _staff.FINAL}
            return {name: act for name, act in actions.items()
                    if name in allowed and _staff.can_sign(request, allowed[name])}
        return actions


    @admin.display(description="Status")
    def status_badge(self, obj):
        colors = {
            "pending":    ("#1a1a2a", "#7986cb"),
            "approved":   ("#0a2a1a", "#27ae60"),
            "rejected":   ("#2a0000", "#e74c3c"),
            "processing": ("#2a1a00", "#f1c40f"),
            "completed":  ("#0a2a1a", "#00e676"),
            "failed":     ("#2a0000", "#ef5350"),
        }
        bg, fg = colors.get(obj.status, ("#1a1a1a", "#aaa"))
        return _badge(obj.get_status_display(), bg, fg)

    @admin.display(description="User")
    def user_col(self, obj):
        return format_html(
            '<strong>{}</strong><br><small style="color:#888">{}</small>',
            obj.user.username, obj.user.email,
        )

    @admin.display(description="Amount")
    def amount_col(self, obj):
        return format_html('<span style="color:#FFD700;font-weight:700">${}</span>', obj.amount_usd)

    @admin.display(description="Address")
    def address_short(self, obj):
        a = obj.wallet_address
        return f"{a[:10]}…{a[-6:]}" if len(a) > 18 else a

    @admin.display(description="Monto Solicitado (est.)")
    def crypto_col(self, obj):
        """
        WITHDRAWAL-E2E-02B — renamed from "Crypto Amount"/"Cripto
        Enviado". obj.crypto_amount is written the moment NowPayments
        accepts the POST (payout_orchestrator.py::_apply_submission_
        success, from the pre-send /v1/estimate figure) — it has never
        meant "confirmed sent" (WR17 proved this: crypto_amount was
        populated, the provider later rejected the payout, and no
        blockchain transaction ever existed). Showing the provider's
        own raw status alongside it — populated once Bug B's JSON-level
        fix (create_payout()) lands — gives the real, current picture
        instead of a number that looks like a receipt.
        """
        if not obj.crypto_amount:
            return "—"
        base = f"{obj.crypto_amount} {obj.crypto_currency.upper()}"
        if obj.np_payout_status:
            return format_html(
                '{}<br><small style="color:#888">proveedor: {}</small>', base, obj.np_payout_status,
            )
        return base

    list_display  = (
        "id", "user_col", "amount_col", "crypto_currency", "address_short",
        "status_badge", "crypto_col", "np_payout_id", "created_at",
        "required_approvals", "first_approved_by", "reviewed_by",
    )
    list_filter   = ("status", "crypto_currency", "created_at")
    search_fields = ("user__username", "user__email", "wallet_address", "np_payout_id", "np_batch_id")
    ordering      = ("-created_at",)
    date_hierarchy = "created_at"
    actions       = [
        first_approve_withdrawals, approve_withdrawals,
        retry_auto_authorized_payout, reject_withdrawals,
    ]

    # FIX-02A.3 — read-only total. Derivado de _meta.fields (no una lista
    # manual) para que status/admin_note y cualquier campo futuro del
    # modelo queden readonly automáticamente, sin depender de que alguien
    # recuerde actualizar esta lista. Ni superuser edita ningún campo
    # desde este form — la única vía de transición son las actions
    # approve_withdrawals/reject_withdrawals de abajo, ambas ya
    # autorizadas por payout_orchestrator.py (approve) o por el
    # servicio interno auditado (reject). Mismo patrón que WalletAdmin
    # (admin.py, más abajo).
    readonly_fields = [f.name for f in WithdrawalRequest._meta.fields]

    def has_add_permission(self, request):
        # FIX-02A.3 — un WithdrawalRequest solo se crea vía withdraw_view()
        # (débito de wallet + creación atómica); no existe un flujo válido
        # de creación manual desde admin.
        return False

    def has_delete_permission(self, request, obj=None):
        # FIX-02A.3 — no confiar solo en el PROTECT de PayoutAttempt.
        # withdrawal_request: un WR sin PayoutAttempt (recién creado,
        # o legacy pre-FIX-02A.2) sí sería borrable por ese mecanismo,
        # destruyendo evidencia del debit_tx ya aplicado. Bloqueado
        # explícitamente para todos, incluyendo superuser.
        return False

    fieldsets = (
        ("Request", {
            "fields": ("user", "amount_usd", "crypto_currency", "wallet_address"),
        }),
        ("Review", {
            "fields": ("status", "admin_note", "reviewed_by", "reviewed_at"),
        }),
        ("Dual Approval (WITHDRAWAL-SECURITY-EXTENSION-01)", {
            "fields": (
                "required_approvals",
                "first_approved_by", "first_approved_at",
                "second_approved_by", "second_approved_at",
            ),
        }),
        ("NowPayments Payout", {
            "fields": ("np_batch_id", "np_payout_id", "np_payout_status", "crypto_amount"),
        }),
        ("Ledger", {
            "fields": ("debit_tx", "otp_challenge"),
        }),
        ("Timestamps", {
            "classes": ("collapse",),
            "fields":  ("created_at", "updated_at"),
        }),
    )


class LumaReviewFilter(admin.SimpleListFilter):
    title = "Conciliación de retiros Luma"
    parameter_name = "luma_review"

    def lookups(self, request, model_admin):
        return (("missing", "En proceso sin referencia"),
                ("unknown", "Resultado incierto"), ("stale", "Sin consulta reciente"))

    def queryset(self, request, queryset):
        from datetime import timedelta
        rows = queryset.filter(provider="luma_manual")
        if self.value() == "unknown":
            return rows.filter(status=PayoutAttempt.STATUS_UNKNOWN)
        processing = rows.filter(status=PayoutAttempt.STATUS_PROCESSING)
        if self.value() == "missing":
            return processing.filter(provider_reference="")
        if self.value() == "stale":
            cutoff = now() - timedelta(hours=1)
            return processing.filter(updated_at__lte=cutoff).filter(
                Q(reconciliation_checked_at__isnull=True) | Q(reconciliation_checked_at__lte=cutoff)
            )
        return queryset


@admin.register(PayoutAttempt)
class PayoutAttemptAdmin(admin.ModelAdmin):
    """
    FIX-02A.3 — strictly view-only. PayoutAttempt is the source of truth
    for provider correlation (resolve_payout_target(), payout_orchestrator.py),
    idempotency (idempotency_key) and the state machine
    (payout_state_machine.py). Editing any field manually here could
    corrupt webhook correlation, idempotency, reconciliation or the
    financial state derived from it — so every mutation path is closed,
    including for superuser. Operations/support gets visibility without
    shell/DB access; nothing else. Same has_add/change/delete_permission
    pattern already proven in TreasuryOperationRequestAdmin (admin.py,
    further below) — has_view_permission is intentionally NOT overridden:
    that class's own override only ADDS custom-permission grants on top
    of Django's default (its last line falls back to
    super().has_view_permission()) — PayoutAttempt has no custom
    permission set, so the default (view_payoutattempt OR
    change_payoutattempt grants view; superuser always passes) is
    correct as-is, and combines with has_change_permission=False to
    render Django's native read-only detail view (disabled widgets, no
    Save button) rather than a 403.
    """
    readonly_fields = [f.name for f in PayoutAttempt._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    # FIX-02A.4 — added provider_request_id and the two reconciliation
    # timestamps to list_display so UNKNOWN attempts and their
    # reconciliation history are visible to operations without shell/DB
    # access. Still 100% view-only — no action added.
    list_display = (
        "id", "withdrawal_request", "attempt_number", "provider", "status",
        "provider_reference", "provider_batch_id", "provider_request_id",
        "requested_amount_usd", "created_at", "submitted_at",
        "reconciliation_checked_at", "reconciled_at", "verified_at",
        "confirmed_amount", "tx_hash",
    )
    list_filter = ("status", "provider", LumaReviewFilter, "created_at")
    search_fields = (
        "withdrawal_request__id", "provider_reference", "provider_batch_id",
        "provider_request_id", "idempotency_key", "withdrawal_request__user__username",
    )
    ordering = ("-created_at",)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        """
        WITHDRAWAL-E2E-02C — same shape as TreasuryOperationRequestAdmin.
        change_view() above: this ModelAdmin stays 100% read-only for
        direct field editing (has_change_permission=False, unchanged) —
        the "Verify payout" button injected here links to a SEPARATE
        view (verify_payout_view) that calls
        payout_orchestrator.submit_payout_verification(), never a
        change-form field save. Eligibility is recomputed fresh on every
        page load, straight from the DB — never trusted from a stale
        page.
        """
        extra_context = extra_context or {}
        obj = self.get_object(request, object_id)
        if obj is not None:
            eligible = (
                obj.status not in PayoutAttempt.TERMINAL_STATUSES
                and obj.verified_at is None
                and bool(obj.provider_batch_id)
            )
            if eligible:
                extra_context["show_verify_payout_button"] = True
                extra_context["verify_payout_url"] = reverse(
                    "admin:payoutattempt_verify", args=[obj.pk],
                )
        return super().change_view(request, object_id, form_url, extra_context)

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "<int:pk>/verify/",
                self.admin_site.admin_view(self.verify_payout_view),
                name="payoutattempt_verify",
            ),
        ]
        return custom + urls

    def verify_payout_view(self, request, pk):
        """
        WITHDRAWAL-E2E-02C — staff-only screen to submit NowPayments'
        own provider-side 2FA code (Verify Payout). GET renders the
        form with a fresh eligibility recheck; POST calls
        payout_orchestrator.submit_payout_verification() and redirects
        back to the (still 100% read-only) PayoutAttempt change page.

        Two-layer defense, same discipline as
        TreasuryOperationRequestAdmin's views: self.admin_site.admin_view()
        already enforces is_staff; is_superuser is checked again here,
        matching every other money-moving admin action in this file
        (approve_withdrawals/reject_withdrawals use the equivalent
        superuser_required_action decorator — this is a custom view, not
        a bulk action, so the same check is inlined instead of
        decorated).

        CRITICAL: the submitted code is read from request.POST, passed
        straight into submit_payout_verification(), and never assigned
        to any local variable that outlives this request, never logged,
        never included in any messages.* call, and never re-rendered
        into the response — on a failed submission the form is shown
        again EMPTY, never pre-filled with the rejected code.
        """
        from django.core.exceptions import PermissionDenied
        from django.http import Http404

        from .payout_orchestrator import PayoutVerificationError, submit_payout_verification
        from .payout_providers import ProviderError

        if not request.user.is_superuser:
            raise PermissionDenied("Verify Payout requires superuser.")

        attempt = PayoutAttempt.objects.filter(pk=pk).select_related("withdrawal_request").first()
        if attempt is None:
            raise Http404("PayoutAttempt not found.")

        change_url = reverse("admin:simulator_payoutattempt_change", args=[attempt.pk])
        eligible = (
            attempt.status not in PayoutAttempt.TERMINAL_STATUSES
            and attempt.verified_at is None
            and bool(attempt.provider_batch_id)
        )
        if not eligible:
            messages.warning(
                request,
                f"⚠ PayoutAttempt #{attempt.pk} ya no es elegible para verificación "
                f"(status={attempt.status}, verified_at={attempt.verified_at or '—'}).",
            )
            return redirect(change_url)

        if request.method == "POST":
            code = request.POST.get("verification_code", "")
            try:
                submit_payout_verification(attempt.pk, code, actor=request.user, request=request)
            except PayoutVerificationError as exc:
                messages.error(request, f"⚠ {exc}")
            except ProviderError:
                messages.error(
                    request,
                    "⚠ La verificación falló. Revisa el código recibido de NowPayments "
                    "(puede haber expirado) e inténtalo de nuevo.",
                )
            else:
                messages.success(request, f"✓ PayoutAttempt #{attempt.pk} verificado correctamente.")
            return redirect(change_url)

        context = dict(
            self.admin_site.each_context(request),
            title=f"Verify Payout — PayoutAttempt #{attempt.pk}",
            attempt=attempt,
            cancel_url=change_url,
        )
        return render(request, "admin/verify_payout_confirmation.html", context)


@admin.register(PayoutWebhookEvent)
class PayoutWebhookEventAdmin(admin.ModelAdmin):
    """
    FIX-02A.4 — strictly view-only durable webhook inbox. Same
    has_add/change/delete_permission=False pattern as PayoutAttemptAdmin
    (FIX-02A.3) — no action mutates correlation_status/PayoutAttempt/
    Wallet from here. No "reconcile now" action in this block (Design
    Lock — not needed to close FIX-02A.4; if ever added, it must call
    payout_orchestrator.process_webhook_event(), never mutate fields
    directly).
    """
    readonly_fields = [f.name for f in PayoutWebhookEvent._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    list_display = (
        "id", "provider", "provider_reference", "provider_batch_id", "raw_status",
        "correlation_status", "retry_count", "received_at", "next_retry_at", "resolved_at",
        "correlated_attempt",
    )
    list_filter = ("correlation_status", "provider", "received_at")
    search_fields = (
        "provider_reference", "provider_batch_id", "provider_request_id",
        "event_fingerprint", "correlated_attempt__id",
    )
    ordering = ("-received_at",)


@admin.register(ProviderCostRecord)
class ProviderCostRecordAdmin(admin.ModelAdmin):
    """
    BROKER-ECONOMICS-04C.4 — strictly view-only normalized provider cost
    evidence. Same has_add/change/delete_permission=False pattern as
    PayoutWebhookEventAdmin — no action here may create/alter an economic
    fact; only provider_cost_economics.py::record_provider_cost_revenue()
    may ever write BrokerLedger.
    """
    readonly_fields = [f.name for f in ProviderCostRecord._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    list_display = (
        "id", "provider", "operation_type", "cost_type", "provider_reference",
        "amount", "currency", "usd_value", "quality", "is_final", "received_at",
    )
    list_filter = ("provider", "operation_type", "cost_type", "quality", "is_final")
    search_fields = ("provider_reference", "cost_fingerprint")
    ordering = ("-received_at",)


@admin.register(WithdrawalEmailOTPChallenge)
class WithdrawalEmailOTPChallengeAdmin(admin.ModelAdmin):
    """
    WITHDRAWAL-SECURITY-EXTENSION-01 — strictly view-only. Never
    add/change/delete from here — the only writers are withdrawal_otp.py's
    create_challenge()/verify_challenge()/resend_challenge()/
    mark_challenge_used(). code_hash is a sha256 digest, not the plaintext
    code — nothing sensitive is exposed by making this readonly-visible.
    """
    readonly_fields = [f.name for f in WithdrawalEmailOTPChallenge._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    list_display = (
        "id", "user", "purpose", "status", "amount_usd", "withdraw_all",
        "asset", "network", "attempts", "max_attempts", "created_at", "expires_at",
    )
    list_filter = ("purpose", "status", "asset", "network")
    search_fields = ("user__username", "user__email", "wallet_address")
    ordering = ("-created_at",)


@admin.register(VerifiedWithdrawalWallet)
class VerifiedWithdrawalWalletAdmin(admin.ModelAdmin):
    """
    WITHDRAWAL-SECURITY-EXTENSION-01 — strictly view-only. Never
    add/change/delete from here — the only writers are
    verified_wallets.create_pending_wallet() / _try_activate().
    """
    readonly_fields = [f.name for f in VerifiedWithdrawalWallet._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    list_display = (
        "id", "user", "asset", "network", "address_short", "status",
        "created_at", "cooldown_until", "activated_at", "deactivated_at",
    )
    list_filter = ("status", "asset", "network")
    search_fields = ("user__username", "user__email", "address")
    ordering = ("-created_at",)

    @admin.display(description="Address")
    def address_short(self, obj):
        a = obj.address
        return f"{a[:10]}…{a[-6:]}" if len(a) > 18 else a


# ─────────────────────────────────────────────
# Treasury Audit & Reconciliation — O.2e-1
#
# Read-only observation surface only. No path here creates, edits or
# deletes a Wallet / WalletTransaction / InternalTransfer, and none of
# it calls credit_wallet() / debit_wallet() / transfer_to_account() /
# transfer_to_wallet() — those remain the exclusive write path
# (wallet_ledger.py, untouched by this block). The one action below
# (Verify Wallet Consistency) calls the already-existing, already-tested
# reconcile_wallet() — itself read-only by contract — and only ever
# reports what it finds via messages.
#
# Treasury Private Operations (moving money, corrections, reversals,
# payouts) is explicitly out of scope and is not started here.
# ─────────────────────────────────────────────

class WalletTransactionInline(admin.TabularInline):
    model = WalletTransaction
    extra = 0
    can_delete = False
    fk_name = "wallet"
    readonly_fields = (
        "tx_type", "amount", "balance_after", "initiated_by", "created_at",
    )
    fields = readonly_fields
    ordering = ("-created_at",)

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Wallet)
class WalletAdmin(admin.ModelAdmin):
    list_display   = ("user", "currency", "available_balance", "pending_balance", "updated_at")
    list_filter    = ("currency",)
    search_fields  = ("user__username", "user__email")
    readonly_fields = [f.name for f in Wallet._meta.fields]
    inlines = [WalletTransactionInline]
    actions = ["verify_wallet_consistency"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description="Verify Wallet Consistency")
    def verify_wallet_consistency(self, request, queryset):
        """
        Read-only audit action. Calls reconcile_wallet() (wallet_ledger.py,
        untouched) once per selected wallet and only reports the result —
        never writes anything.
        """
        from .wallet_ledger import reconcile_wallet

        from .reconciliation import unmatched_credits
        results = [reconcile_wallet(w.pk) for w in queryset]
        exceptions = [(w.pk, n) for w in queryset if (n := unmatched_credits(w))]
        if exceptions:
            self.message_user(request, "Revisar vínculos de abono por cartera " +
                              ", ".join(f"#{pk} ({n})" for pk, n in exceptions), level=messages.WARNING)
        clean = [r for r in results if r["ok"]]
        drifted = [r for r in results if not r["ok"]]

        if drifted:
            detail = "; ".join(
                f"wallet #{r['wallet_id']} stored={r['stored']} computed={r['computed']} drift={r['drift']} first_mismatch={r['first_mismatch']}"
                for r in drifted
            )
            self.message_user(
                request,
                f"{len(clean)} wallet(s) consistent — {len(drifted)} with drift: {detail}",
                level=messages.WARNING,
            )
        elif not exceptions:
            self.message_user(
                request,
                f"Verified {len(clean)} wallet(s) — all consistent (drift = 0).",
                level=messages.SUCCESS,
            )


@admin.register(WalletTransaction)
class WalletTransactionAdmin(admin.ModelAdmin):
    list_display   = ("wallet", "tx_type", "amount", "balance_after", "initiated_by", "created_at")
    list_filter    = ("tx_type", "created_at")
    search_fields  = ("wallet__user__username", "note")
    readonly_fields = [f.name for f in WalletTransaction._meta.fields]
    ordering = ("-created_at", "-id")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(InternalTransfer)
class InternalTransferAdmin(admin.ModelAdmin):
    list_display   = ("wallet", "trading_account", "direction", "amount", "status", "initiated_by", "created_at")
    list_filter    = ("direction", "status", "created_at")
    search_fields  = ("wallet__user__username", "trading_account__id")
    readonly_fields = [f.name for f in InternalTransfer._meta.fields]
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# ─────────────────────────────────────────────
# Treasury Private Operations — O.2g-1 (infrastructure only)
#
# Read-only observation surface only, same discipline as the Treasury
# Audit & Reconciliation block above. No add/change/delete, no action,
# no request/approve/reject/execute path — none of that exists in the
# codebase yet. This registration exists purely so the schema created
# by this block is visible, exactly like Wallet/WalletTransaction were
# registered read-only (O.2e-1) before any action was added.
# ─────────────────────────────────────────────

def _treasury_wallet_confirmation_data():
    """
    O.3a-5 — one row of confirmation-panel data per Wallet, embedded in the
    "New Treasury Request" page as a JSON blob and looked up client-side
    by WalletChoiceField's <select> value on change. Display-only: this
    never writes anything, and the values shown (balances, KYC status) are
    read straight from the DB at page-render time, same discipline as
    every other read-only observability view in this file.

    KYC status is looked up via a single extra query (not one per wallet)
    to avoid N+1 — a user with no KYCProfile row shows "Not Started",
    matching KYCProfile.STATUS_NOT_STARTED's own default semantics even
    though no row exists yet for that user.
    """
    kyc_status_by_user_id = dict(
        KYCProfile.objects.values_list("user_id", "status")
    )
    kyc_labels = dict(KYCProfile.STATUS_CHOICES)

    data = {}
    for wallet in Wallet.objects.select_related("user").order_by("user__username"):
        kyc_code = kyc_status_by_user_id.get(wallet.user_id, KYCProfile.STATUS_NOT_STARTED)
        data[str(wallet.pk)] = {
            "username": wallet.user.username,
            "email": wallet.user.email or "—",
            "wallet": str(wallet),
            "available_balance": f"{wallet.available_balance:,.2f}",
            "pending_balance": f"{wallet.pending_balance:,.2f}",
            "currency": wallet.currency,
            "kyc_status": kyc_labels.get(kyc_code, kyc_code),
        }
    return data


# O.3c-5b — pure display formatting for the read-only recovery banner
# and confirmation screen. Neither function decides eligibility, case,
# or block_reason — those come untouched from inspect_stuck_treasury_
# execution() (treasury_execution_recovery.py, unmodified). This is
# presentation only: turning a case code / raw seconds count into
# operator-facing text, same discipline as _treasury_wallet_
# confirmation_data() above already applies to wallet balances.
_TREASURY_RECOVERY_CASE_LABELS = {
    "CASE_A": "Clean, past age threshold — eligible candidate",
    "CASE_B": "⚠ wallet_transaction already linked — structurally anomalous, never eligible",
    "CASE_C": "Age confirmed but below threshold — possibly still in flight",
    "CASE_D": "Age unknown — no EXECUTION_STARTED event found",
    "CASE_E": "⚠ EXECUTED/FAILED audit event already exists — audit inconsistency",
    "CASE_F": "executed_by missing or inactive (informational, does not block eligibility by itself)",
}


def _treasury_recovery_case_label(case):
    return _TREASURY_RECOVERY_CASE_LABELS.get(case, case)


def _treasury_recovery_age_display(age_seconds):
    if age_seconds is None:
        return "unknown"
    total = int(age_seconds)
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


# O.3d-4 — Treasury Operational Dashboard. Read-only by construction:
# "current state" comes straight from inspect_stuck_treasury_execution()
# (O.3c-4b, unmodified — no eligibility/case logic is re-derived here),
# "history" comes straight from BrokerAuditEvent rows already persisted
# by observe_stuck_treasury_executions() (O.3d-2/3, unmodified). This
# function never calls mark_treasury_execution_failed(), never imports
# wallet_ledger.py, and never assigns to any TreasuryOperationRequest,
# Wallet or WalletTransaction field — it only reads and serializes.
#
# Deliberately does NOT bake per-viewer authorization (the Recovery
# link) into this payload — this dict is what gets cached in Redis and
# shared across every viewer for up to 30s (same pattern as Control
# Center's _compute_control_data()), and "can THIS user recover THIS
# row" depends on request.user (self-conflict with requested_by/
# approved_by), which must never be memoized across different viewers.
# treasury_operational_dashboard_data() below adds recover_url per
# request, AFTER the cache lookup, from the cheap requested_by_id/
# approved_by_id/eligible fields already present in each candidate dict.
TREASURY_DASHBOARD_HISTORY_LIMIT = 25  # same magnitude as Control Center's recent_events(25)

_TREASURY_CASE_ORDER = ("CASE_A", "CASE_B", "CASE_C", "CASE_D", "CASE_E", "CASE_F")


def _compute_treasury_operational_dashboard_data():
    from django.contrib.auth import get_user_model
    from django.utils import timezone

    from . import broker_audit as _broker_audit_module
    from .models import BrokerAuditEvent
    from .treasury_execution_recovery import inspect_stuck_treasury_execution

    User = get_user_model()

    candidates = inspect_stuck_treasury_execution()

    case_counts = {case: 0 for case in _TREASURY_CASE_ORDER}
    total_eligible = 0
    candidate_rows = []
    for c in candidates:
        case_counts[c.case] = case_counts.get(c.case, 0) + 1
        if c.eligible:
            total_eligible += 1

        instance = c.instance
        candidate_rows.append({
            "treasury_operation_request_id": instance.pk,
            "operation_type": instance.operation_type,
            "operation_type_display": instance.get_operation_type_display(),
            "amount": str(instance.amount),
            "wallet_id": instance.wallet_id,
            "wallet_display": str(instance.wallet),
            "wallet_user_username": instance.wallet.user.username,
            "requested_by_id": instance.requested_by_id,
            "approved_by_id": instance.approved_by_id,
            "executed_by_id": instance.executed_by_id,
            "executed_by_username": instance.executed_by.username if instance.executed_by_id else None,
            "executed_by_is_active": c.executed_by_is_active,
            "age_seconds": c.age_seconds,
            "age_display": _treasury_recovery_age_display(c.age_seconds),
            "age_confidence": c.age_confidence,
            "case": c.case,
            "case_label": _treasury_recovery_case_label(c.case),
            "eligible": c.eligible,
            "block_reason": c.block_reason,
            "has_wallet_transaction": c.has_wallet_transaction,
            "has_started_event": c.has_started_event,
            "has_executed_event": c.has_executed_event,
            "has_failed_event": c.has_failed_event,
            "detail_url": reverse(
                "admin:simulator_treasuryoperationrequest_change", args=[instance.pk],
            ),
        })

    history_events = list(
        BrokerAuditEvent.objects
        .filter(event_type=_broker_audit_module.EV_TREASURY_STUCK_EXECUTION_OBSERVED)
        .order_by("-timestamp", "-id")[:TREASURY_DASHBOARD_HISTORY_LIMIT]
    )
    executed_by_ids = {
        e.metadata.get("executed_by_id")
        for e in history_events
        if e.metadata.get("executed_by_id") is not None
    }
    executed_by_usernames = dict(
        User.objects.filter(pk__in=executed_by_ids).values_list("pk", "username")
    )

    history_rows = [
        {
            "timestamp": e.timestamp.isoformat(),
            "treasury_operation_request_id": e.metadata.get("treasury_operation_request_id"),
            "case": e.metadata.get("case"),
            "case_label": _treasury_recovery_case_label(e.metadata.get("case")),
            "severity": e.severity,
            "eligible": e.metadata.get("eligible"),
            "age_seconds": e.metadata.get("age_seconds"),
            "age_display": _treasury_recovery_age_display(e.metadata.get("age_seconds")),
            "block_reason": e.metadata.get("block_reason"),
            "executed_by_id": e.metadata.get("executed_by_id"),
            "executed_by_username": executed_by_usernames.get(e.metadata.get("executed_by_id")),
            "metadata": e.metadata,
        }
        for e in history_events
    ]

    return {
        "ts": timezone.now().isoformat(),
        "summary": {
            "total_executing": len(candidate_rows),
            "total_eligible": total_eligible,
            "case_counts": case_counts,
        },
        "candidates": candidate_rows,
        "history": history_rows,
        "history_limit": TREASURY_DASHBOARD_HISTORY_LIMIT,
    }


@admin.register(TreasuryOperationRequest)
class TreasuryOperationRequestAdmin(admin.ModelAdmin):
    list_display   = (
        "id", "operation_type", "wallet", "amount", "status",
        "requested_by", "requested_at",
    )
    list_filter    = ("operation_type", "status", "category", "requested_at")
    search_fields  = ("wallet__user__username", "reference", "reason")
    # O.5e-1 — "evidence" is swapped for the evidence_display() method
    # below so this readonly field renders our secure-media link instead
    # of Django's default readonly FileField rendering (display_for_field,
    # django/contrib/admin/utils.py), which builds `<a href="{value.url}">`
    # straight from FileSystemStorage.url() — unauthenticated/unauthorized
    # under any config that actually serves MEDIA_URL.
    readonly_fields = [
        "evidence_display" if f.name == "evidence" else f.name
        for f in TreasuryOperationRequest._meta.fields
    ]
    # Without this, Django's own get_fields()/get_fieldsets() default
    # machinery re-adds the real "evidence" field alongside
    # "evidence_display" above (it's no longer in readonly_fields, so
    # Django treats it as a candidate real form field again) — and, since
    # has_change_permission() is hard-False, still renders it read-only
    # via its own default display_for_field(), i.e. the exact raw
    # `<a href="{MEDIA_URL}...">` link this change was meant to remove.
    exclude = ("evidence",)
    ordering       = ("-requested_at", "-id")

    @admin.display(description="Evidence")
    def evidence_display(self, obj):
        if not obj.evidence:
            return "—"
        url = reverse("simulator:secure_treasury_evidence", args=[obj.pk])
        return format_html('<a href="{}">{}</a>', url, obj.evidence.name)

    def has_add_permission(self, request):
        # O.3a-5 — Django's own add form stays blocked forever (Fase 0
        # Decision 1, ADMIN_UI.1 pattern): the only entry point is the
        # custom "New Treasury Request" view registered in get_urls()
        # below, which uses TreasuryOperationRequestForm + submit_
        # treasury_request(), not this ModelAdmin's default add machinery.
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        # O.3a-5 — anyone who can submit/review/execute a treasury request
        # can also VIEW the (100% read-only, see readonly_fields above)
        # request ledger — needed so the post-submit redirect to this
        # object's own change/detail page (O.3a-5 UX design §6) actually
        # resolves for an operator who only holds can_submit_treasury_
        # request, instead of dead-ending in a 403 right after a
        # successful submission. has_change_permission stays hard-False
        # above regardless, so this never grants edit access — only
        # read-only visibility, the same discipline as every field in
        # readonly_fields already enforces.
        if request.user.has_perm("simulator.can_submit_treasury_request"):
            return True
        if request.user.has_perm("simulator.can_review_treasury_request"):
            return True
        if request.user.has_perm("simulator.can_execute_treasury_request"):
            return True
        # O.3c-5b — a recovery-only operator (holding can_recover_
        # treasury_execution but none of the other three Treasury
        # permissions) must also be able to view this read-only detail
        # page — otherwise the EXECUTING recovery banner and "Mark as
        # FAILED" button built below would be structurally unreachable
        # for the exact role they exist for.
        if request.user.has_perm("simulator.can_recover_treasury_execution"):
            return True
        return super().has_view_permission(request, obj)

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        if request.user.has_perm("simulator.can_submit_treasury_request"):
            extra_context["new_treasury_request_url"] = reverse("admin:treasury_request_new")
        # O.3d-4 — dashboard link visible only to the same role that can
        # act on what it shows (Mark as FAILED lives entirely in
        # treasury_request_recover_view(), O.3c-5b, unmodified — this
        # link never grants more than that view already grants).
        if request.user.has_perm("simulator.can_recover_treasury_execution"):
            extra_context["treasury_operational_dashboard_url"] = reverse(
                "admin:treasury_operational_dashboard",
            )
        return super().changelist_view(request, extra_context)

    def change_view(self, request, object_id, form_url='', extra_context=None):
        """
        O.3b-3 — injects the Approve/Reject header buttons into the
        detail page, exactly the visibility rule frozen in the O.3b
        design: status == PENDING, request.user holds
        can_review_treasury_request, and request.user is not the
        request's own requested_by. Read-only lookup only — no state
        changes happen in this method; approve/reject themselves live
        entirely in treasury_request_approve_view()/
        treasury_request_reject_view() below, which call
        approve_treasury_request()/reject_treasury_request() (O.3b-2)
        unmodified.

        O.3c-5a — same discipline extended to the Execute header
        button: status == APPROVED, request.user holds
        can_execute_treasury_request, request.user is neither
        requested_by nor approved_by, and wallet_transaction is still
        NULL (the exact 5-condition visibility rule frozen in the
        O.3c-5 Fase 0 design). Execution itself lives entirely in
        treasury_request_execute_view() below, which calls
        execute_treasury_request() (O.3c-3) unmodified. The
        EXECUTED/FAILED state panel (also O.3c-5a) needs no extra
        context here — it reads directly off `original` in the
        template, since every field it displays is already a plain
        readonly model field.

        O.3c-5b — same discipline extended once more, this time to the
        EXECUTING recovery banner and its "Mark as FAILED" button.
        inspect_stuck_treasury_execution() (treasury_execution_
        recovery.py, unmodified) is called here strictly to build
        DISPLAY context (case/age/eligible/block_reason) — it is a
        read-only diagnostic by construction (see its own module
        docstring: no .save(), no .update(), never imports
        wallet_ledger.py), so calling it from this read-only view does
        not duplicate or bypass any authorization the mutation itself
        (mark_treasury_execution_failed(), called only from
        treasury_request_recover_view() below) independently
        re-enforces under its own lock. Button visibility mirrors the
        4-condition rule frozen in the O.3c-5 Fase 0 design: permission,
        eligible=True, not requested_by, not approved_by.

        O.3e-3 — Cancel button added with the same discipline, this time
        mirroring cancel_treasury_request()'s (O.3e-2) two-branch
        permission dispatch (self-withdrawal vs. administrative
        cancellation) instead of a single fixed permission. See the
        can_cancel block below for the exact rule.
        """
        extra_context = extra_context or {}
        instance = TreasuryOperationRequest.objects.filter(pk=object_id).first()
        if instance is not None and request.user.is_authenticated:
            can_review = (
                instance.status == TreasuryOperationRequest.ST_PENDING
                and request.user.has_perm("simulator.can_review_treasury_request")
                and instance.requested_by_id != request.user.pk
            )
            if can_review:
                extra_context["show_treasury_review_buttons"] = True
                extra_context["treasury_approve_url"] = reverse(
                    "admin:treasury_request_approve", args=[instance.pk],
                )
                extra_context["treasury_reject_url"] = reverse(
                    "admin:treasury_request_reject", args=[instance.pk],
                )

            # O.3e-3 — Cancel button. Unlike can_review/can_execute above,
            # the permission required is not fixed: it mirrors the
            # self-withdrawal vs. administrative-cancellation dispatch
            # frozen inside cancel_treasury_request() (O.3e-2 Fase 0
            # Decisions 3/4), so this button appears for the request's
            # own requested_by (holding can_submit_treasury_request) as
            # well as for any other holder of can_review_treasury_request
            # — the exact opposite of can_review's "not requested_by"
            # exclusion, since self-cancellation is the intended
            # "self-withdrawal" path here, not a conflict of interest.
            is_own_request = instance.requested_by_id == request.user.pk
            can_cancel = instance.status == TreasuryOperationRequest.ST_PENDING and (
                (is_own_request and request.user.has_perm("simulator.can_submit_treasury_request"))
                or (not is_own_request and request.user.has_perm("simulator.can_review_treasury_request"))
            )
            if can_cancel:
                extra_context["show_treasury_cancel_button"] = True
                extra_context["treasury_cancel_url"] = reverse(
                    "admin:treasury_request_cancel", args=[instance.pk],
                )

            can_execute = (
                instance.status == TreasuryOperationRequest.ST_APPROVED
                and request.user.has_perm("simulator.can_execute_treasury_request")
                and instance.requested_by_id != request.user.pk
                and instance.approved_by_id != request.user.pk
                and instance.wallet_transaction_id is None
            )
            if can_execute:
                extra_context["show_treasury_execute_button"] = True
                extra_context["treasury_execute_url"] = reverse(
                    "admin:treasury_request_execute", args=[instance.pk],
                )

            if instance.status == TreasuryOperationRequest.ST_EXECUTING:
                from .treasury_execution_recovery import inspect_stuck_treasury_execution

                candidate = next(
                    (c for c in inspect_stuck_treasury_execution() if c.instance.pk == instance.pk),
                    None,
                )
                if candidate is not None:
                    extra_context["treasury_recovery_candidate"] = candidate
                    extra_context["treasury_recovery_case_label"] = _treasury_recovery_case_label(
                        candidate.case,
                    )
                    extra_context["treasury_recovery_age_display"] = _treasury_recovery_age_display(
                        candidate.age_seconds,
                    )

                    can_recover = (
                        request.user.has_perm("simulator.can_recover_treasury_execution")
                        and candidate.eligible
                        and instance.requested_by_id != request.user.pk
                        and instance.approved_by_id != request.user.pk
                    )
                    if can_recover:
                        extra_context["show_treasury_recover_button"] = True
                        extra_context["treasury_recover_url"] = reverse(
                            "admin:treasury_request_recover", args=[instance.pk],
                        )
        return super().change_view(request, object_id, form_url, extra_context)

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "new/",
                self.admin_site.admin_view(self.treasury_request_new_view),
                name="treasury_request_new",
            ),
            path(
                "<int:pk>/approve/",
                self.admin_site.admin_view(self.treasury_request_approve_view),
                name="treasury_request_approve",
            ),
            path(
                "<int:pk>/reject/",
                self.admin_site.admin_view(self.treasury_request_reject_view),
                name="treasury_request_reject",
            ),
            path(
                "<int:pk>/execute/",
                self.admin_site.admin_view(self.treasury_request_execute_view),
                name="treasury_request_execute",
            ),
            path(
                "<int:pk>/recover/",
                self.admin_site.admin_view(self.treasury_request_recover_view),
                name="treasury_request_recover",
            ),
            path(
                "<int:pk>/cancel/",
                self.admin_site.admin_view(self.treasury_request_cancel_view),
                name="treasury_request_cancel",
            ),
            path(
                "operational-dashboard/",
                self.admin_site.admin_view(self.treasury_operational_dashboard_view),
                name="treasury_operational_dashboard",
            ),
            path(
                "operational-dashboard/data/",
                self.admin_site.admin_view(self.treasury_operational_dashboard_data),
                name="treasury_operational_dashboard_data",
            ),
        ]
        return custom + urls

    def treasury_request_new_view(self, request):
        """
        O.3a-5 — the only entry point that can create a
        TreasuryOperationRequest. Follows the same shape as every other
        custom admin view in this file (Control Center, Shadow Exposure,
        Dealing Desk): get_urls() + self.admin_site.admin_view(...) +
        a plain method rendering a template in simulator/templates/admin/.

        Permission is checked HERE (view layer) and, independently,
        again inside submit_treasury_request() (service layer,
        O.3a-4) — the two-layer defense explicitly required when O.3a-4
        was approved: this view does not assume the service will catch
        a caller that forgot to check.

        POST validation and creation are delegated entirely to
        TreasuryOperationRequestForm (O.3a-3) and submit_treasury_
        request() (O.3a-4) — no validation or persistence logic is
        duplicated here.
        """
        import json

        from django.core.exceptions import PermissionDenied

        from .forms import TreasuryOperationRequestForm
        from .treasury_requests import TREASURY_SUBMIT_PERMISSION, submit_treasury_request

        if not request.user.has_perm(TREASURY_SUBMIT_PERMISSION):
            raise PermissionDenied(f"Missing permission: {TREASURY_SUBMIT_PERMISSION}")

        if request.method == "POST":
            form = TreasuryOperationRequestForm(request.POST, request.FILES)
            if form.is_valid():
                instance = submit_treasury_request(form, request=request)
                messages.success(
                    request,
                    f"✓ Treasury Request #{instance.pk} creada — estado: "
                    f"{instance.status}. Pendiente de revisión.",
                )
                return redirect("admin:simulator_treasuryoperationrequest_change", instance.pk)
            messages.error(request, "⚠ Revisa los campos marcados antes de continuar.")
        else:
            form = TreasuryOperationRequestForm()

        context = dict(
            self.admin_site.each_context(request),
            title="New Treasury Request",
            form=form,
            wallet_data_json=json.dumps(_treasury_wallet_confirmation_data()),
            cancel_url=reverse("admin:simulator_treasuryoperationrequest_changelist"),
        )
        return render(request, "admin/treasury_request_new.html", context)

    def treasury_request_approve_view(self, request, pk):
        """
        O.3b-3 — confirmation screen for approve_treasury_request()
        (O.3b-2). This method does not reimplement any review logic —
        it only renders a read-only summary on GET, and on POST calls
        approve_treasury_request() exactly as built there, unmodified.

        Visibility/permission is checked here (view layer) AND,
        independently, again inside approve_treasury_request() (service
        layer) — same two-layer defense already used by
        treasury_request_new_view()/submit_treasury_request() (O.3a-5).
        A status recheck also happens here on GET (so a stale
        confirmation screen is never shown for an already-processed
        request), on top of the service's own recheck under lock.
        """
        from django.core.exceptions import PermissionDenied
        from django.http import Http404

        from .treasury_requests import (
            TREASURY_REVIEW_PERMISSION,
            TreasuryRequestNotPending,
            approve_treasury_request,
        )

        if not request.user.has_perm(TREASURY_REVIEW_PERMISSION):
            raise PermissionDenied(f"Missing permission: {TREASURY_REVIEW_PERMISSION}")

        instance = TreasuryOperationRequest.objects.filter(pk=pk).first()
        if instance is None:
            raise Http404("Treasury request not found.")

        if instance.requested_by_id == request.user.pk:
            raise PermissionDenied("No puedes aprobar tu propia solicitud.")

        change_url = reverse("admin:simulator_treasuryoperationrequest_change", args=[instance.pk])

        if instance.status != TreasuryOperationRequest.ST_PENDING:
            messages.warning(
                request,
                f"⚠ Esta solicitud ya no está pendiente (estado actual: "
                f"{instance.status}) — no se puede revisar.",
            )
            return redirect(change_url)

        if request.method == "POST":
            review_notes = request.POST.get("review_notes", "")
            try:
                approve_treasury_request(instance, request=request, review_notes=review_notes)
            except IBPaymentBlocked as exc:
                messages.warning(request, exc.messages[0])
            except TreasuryRequestNotPending:
                messages.warning(
                    request,
                    f"⚠ Esta solicitud ya no está pendiente (estado actual: "
                    f"{instance.status}) — no se puede revisar.",
                )
            except TreasuryOperationRequest.DoesNotExist:
                raise Http404("Treasury request not found.")
            else:
                messages.success(request, f"✓ Treasury Request #{instance.pk} aprobada.")
            return redirect(change_url)

        context = dict(
            self.admin_site.each_context(request),
            title=f"Approve Treasury Request #{instance.pk}",
            instance=instance,
            reviewing_as=request.user,
            cancel_url=change_url,
        )
        return render(request, "admin/treasury_request_approve.html", context)

    def treasury_request_reject_view(self, request, pk):
        """
        O.3b-3 — confirmation screen for reject_treasury_request()
        (O.3b-2). Same discipline as treasury_request_approve_view()
        above: no review logic is reimplemented here.

        rejection_reason is validated for non-emptiness HERE, before
        the service is ever called — this makes reject_treasury_
        request()'s own ValueError branch structurally unreachable
        from this call site (same pattern already used by
        treasury_request_new_view() making submit_treasury_request()'s
        ValueError/ValidationError branches unreachable), so the
        operator sees a normal re-rendered form with an inline error
        instead of a raw exception.
        """
        from django.core.exceptions import PermissionDenied
        from django.http import Http404

        from .treasury_requests import (
            TREASURY_REVIEW_PERMISSION,
            TreasuryRequestNotPending,
            reject_treasury_request,
        )

        if not request.user.has_perm(TREASURY_REVIEW_PERMISSION):
            raise PermissionDenied(f"Missing permission: {TREASURY_REVIEW_PERMISSION}")

        instance = TreasuryOperationRequest.objects.filter(pk=pk).first()
        if instance is None:
            raise Http404("Treasury request not found.")

        if instance.requested_by_id == request.user.pk:
            raise PermissionDenied("No puedes rechazar tu propia solicitud.")

        change_url = reverse("admin:simulator_treasuryoperationrequest_change", args=[instance.pk])

        if instance.status != TreasuryOperationRequest.ST_PENDING:
            messages.warning(
                request,
                f"⚠ Esta solicitud ya no está pendiente (estado actual: "
                f"{instance.status}) — no se puede revisar.",
            )
            return redirect(change_url)

        if request.method == "POST":
            rejection_reason = request.POST.get("rejection_reason", "")
            review_notes = request.POST.get("review_notes", "")

            if not rejection_reason.strip():
                messages.error(request, "⚠ Rejection Reason es obligatorio.")
                context = dict(
                    self.admin_site.each_context(request),
                    title=f"Reject Treasury Request #{instance.pk}",
                    instance=instance,
                    reviewing_as=request.user,
                    cancel_url=change_url,
                    rejection_reason=rejection_reason,
                    review_notes=review_notes,
                )
                return render(request, "admin/treasury_request_reject.html", context)

            try:
                reject_treasury_request(
                    instance, rejection_reason, request=request, review_notes=review_notes,
                )
            except TreasuryRequestNotPending:
                messages.warning(
                    request,
                    f"⚠ Esta solicitud ya no está pendiente (estado actual: "
                    f"{instance.status}) — no se puede revisar.",
                )
            except TreasuryOperationRequest.DoesNotExist:
                raise Http404("Treasury request not found.")
            else:
                messages.success(request, f"✓ Treasury Request #{instance.pk} rechazada.")
            return redirect(change_url)

        context = dict(
            self.admin_site.each_context(request),
            title=f"Reject Treasury Request #{instance.pk}",
            instance=instance,
            reviewing_as=request.user,
            cancel_url=change_url,
        )
        return render(request, "admin/treasury_request_reject.html", context)

    def treasury_request_execute_view(self, request, pk):
        """
        O.3c-5a — confirmation screen for execute_treasury_request()
        (O.3c-3). This method does not reimplement any financial or
        state-machine logic — it only renders a read-only summary on
        GET, and on POST calls execute_treasury_request() exactly as
        built there, unmodified. InsufficientFunds is imported only
        to translate it into an operator-facing message — this view
        never imports or calls credit_wallet()/debit_wallet()
        directly, and never moves money itself.

        Visibility/permission is checked here (view layer) AND,
        independently, again inside execute_treasury_request() (service
        layer) — same two-layer defense already used by
        treasury_request_approve_view()/treasury_request_reject_view()
        (O.3b-3). A status recheck also happens here on GET (so a stale
        confirmation screen is never shown for an already-processed
        request), on top of the service's own recheck under lock.
        """
        from django.core.exceptions import PermissionDenied
        from django.http import Http404

        from .treasury_requests import (
            TREASURY_EXECUTE_PERMISSION,
            TreasuryRequestExecutionInconsistent,
            TreasuryRequestNotApproved,
            TreasuryRequestSelfExecutionDenied,
            execute_treasury_request,
        )
        from .wallet_ledger import InsufficientFunds

        if not request.user.has_perm(TREASURY_EXECUTE_PERMISSION):
            raise PermissionDenied(f"Missing permission: {TREASURY_EXECUTE_PERMISSION}")

        instance = TreasuryOperationRequest.objects.filter(pk=pk).first()
        if instance is None:
            raise Http404("Treasury request not found.")

        if instance.requested_by_id == request.user.pk or instance.approved_by_id == request.user.pk:
            raise PermissionDenied(
                "No puedes ejecutar una solicitud que tú mismo solicitaste o aprobaste."
            )

        change_url = reverse("admin:simulator_treasuryoperationrequest_change", args=[instance.pk])

        if instance.status != TreasuryOperationRequest.ST_APPROVED:
            messages.warning(
                request,
                f"⚠ Esta solicitud ya no está aprobada (estado actual: "
                f"{instance.status}) — no se puede ejecutar.",
            )
            return redirect(change_url)

        if request.method == "POST":
            execution_notes = request.POST.get("execution_notes", "")
            try:
                executed = execute_treasury_request(
                    instance, request=request, execution_notes=execution_notes,
                )
            except IBPaymentBlocked as exc:
                messages.warning(request, exc.messages[0])
            except TreasuryRequestNotApproved:
                messages.warning(
                    request,
                    f"⚠ Esta solicitud ya no está aprobada (estado actual: "
                    f"{instance.status}) — no se puede ejecutar.",
                )
            except TreasuryRequestSelfExecutionDenied:
                raise PermissionDenied(
                    "No puedes ejecutar una solicitud que tú mismo solicitaste o aprobaste."
                )
            except (InsufficientFunds, ValueError):
                messages.error(
                    request,
                    f"⚠ La ejecución falló — fondos insuficientes o monto inválido. "
                    f"La solicitud #{instance.pk} fue marcada como FAILED. "
                    "Ver failure_reason en el detalle.",
                )
            except TreasuryRequestExecutionInconsistent:
                messages.error(
                    request,
                    "⚠ La ejecución no pudo completarse — el estado de la solicitud "
                    "cambió de forma inesperada durante el procesamiento. Requiere "
                    "investigación operativa (ver AuditLog). No se movieron fondos "
                    "en este intento.",
                )
            except TreasuryOperationRequest.DoesNotExist:
                raise Http404("Treasury request not found.")
            else:
                wtx = executed.wallet_transaction
                messages.success(
                    request,
                    f"✓ Treasury Request #{executed.pk} ejecutada — WalletTransaction "
                    f"#{wtx.pk} creada ({wtx.get_tx_type_display()}). Nuevo balance: "
                    f"{wtx.balance_after}.",
                )
            return redirect(change_url)

        context = dict(
            self.admin_site.each_context(request),
            title=f"Execute Treasury Request #{instance.pk}",
            instance=instance,
            executing_as=request.user,
            cancel_url=change_url,
        )
        return render(request, "admin/treasury_request_execute.html", context)

    def treasury_request_recover_view(self, request, pk):
        """
        O.3c-5b — confirmation screen for mark_treasury_execution_failed()
        (O.3c-4c). This method does not reimplement any classification
        or state-machine logic — inspect_stuck_treasury_execution() is
        called only to render the read-only summary (case/age/eligible/
        block_reason) on GET, and on POST mark_treasury_execution_
        failed() is called exactly as built there, unmodified. Neither
        call ever touches wallet_ledger.py, credit_wallet(), or
        debit_wallet() — recovery is incident response for a row that
        never moved money, never a financial operation itself (same
        invariant treasury_execution_recovery.py's own module docstring
        states).

        Visibility/permission is checked here (view layer) AND,
        independently, again inside mark_treasury_execution_failed()
        (service layer) — same two-layer defense already used by every
        other Treasury admin view in this file. A status/eligibility
        recheck also happens here on GET (so a stale confirmation
        screen is never shown for a request that changed state or is
        no longer eligible), on top of the service's own pre-lock and
        post-lock rechecks.

        recovery_reason is validated for non-emptiness HERE, before the
        service is ever called — makes mark_treasury_execution_failed()'s
        own ValueError branch structurally unreachable from this call
        site, same pattern already used by treasury_request_reject_view()
        making reject_treasury_request()'s ValueError branch unreachable.
        """
        from django.core.exceptions import PermissionDenied
        from django.db import Error as DjangoDBError
        from django.http import Http404

        from .treasury_execution_recovery import (
            TREASURY_RECOVER_PERMISSION,
            TreasuryRequestSelfRecoveryDenied,
            inspect_stuck_treasury_execution,
            mark_treasury_execution_failed,
        )
        from .treasury_requests import TreasuryRequestExecutionInconsistent

        if not request.user.has_perm(TREASURY_RECOVER_PERMISSION):
            raise PermissionDenied(f"Missing permission: {TREASURY_RECOVER_PERMISSION}")

        instance = TreasuryOperationRequest.objects.filter(pk=pk).first()
        if instance is None:
            raise Http404("Treasury request not found.")

        if instance.requested_by_id == request.user.pk or instance.approved_by_id == request.user.pk:
            raise PermissionDenied(
                "No puedes recuperar una solicitud que tú mismo solicitaste o aprobaste."
            )

        change_url = reverse("admin:simulator_treasuryoperationrequest_change", args=[instance.pk])

        if instance.status != TreasuryOperationRequest.ST_EXECUTING:
            messages.warning(
                request,
                f"⚠ Esta solicitud ya no está en EXECUTING (estado actual: "
                f"{instance.status}) — no requiere recuperación.",
            )
            return redirect(change_url)

        candidate = next(
            (c for c in inspect_stuck_treasury_execution() if c.instance.pk == instance.pk), None,
        )
        if candidate is None:
            messages.warning(
                request,
                "⚠ Esta solicitud ya no está en EXECUTING — no requiere recuperación.",
            )
            return redirect(change_url)

        if not candidate.eligible:
            messages.warning(
                request,
                f"⚠ Esta solicitud no es elegible para recuperación: {candidate.block_reason}",
            )
            return redirect(change_url)

        if request.method == "POST":
            recovery_reason = request.POST.get("recovery_reason", "")
            if not recovery_reason.strip():
                messages.error(request, "⚠ Recovery Reason es obligatorio.")
                context = dict(
                    self.admin_site.each_context(request),
                    title=f"Recover Stuck Execution #{instance.pk}",
                    instance=instance,
                    candidate=candidate,
                    case_label=_treasury_recovery_case_label(candidate.case),
                    age_display=_treasury_recovery_age_display(candidate.age_seconds),
                    recovering_as=request.user,
                    cancel_url=change_url,
                    recovery_reason=recovery_reason,
                )
                return render(request, "admin/treasury_request_recover.html", context)

            try:
                mark_treasury_execution_failed(
                    instance, request=request, recovery_reason=recovery_reason,
                )
            except TreasuryRequestSelfRecoveryDenied:
                raise PermissionDenied(
                    "No puedes recuperar una solicitud que tú mismo solicitaste o aprobaste."
                )
            except TreasuryRequestExecutionInconsistent:
                messages.error(
                    request,
                    "⚠ La recuperación no pudo completarse — el estado de la solicitud "
                    "cambió de forma inesperada durante el procesamiento (o ya no es "
                    "elegible). Requiere investigación operativa (ver AuditLog).",
                )
            except DjangoDBError:
                messages.error(
                    request,
                    "⚠ La solicitud está siendo procesada activamente por otra "
                    "operación — intenta nuevamente en unos segundos.",
                )
            except TreasuryOperationRequest.DoesNotExist:
                raise Http404("Treasury request not found.")
            else:
                messages.success(
                    request,
                    f"✓ Treasury Request #{instance.pk} marcada como FAILED por "
                    "recuperación manual. No se movieron fondos.",
                )
            return redirect(change_url)

        context = dict(
            self.admin_site.each_context(request),
            title=f"Recover Stuck Execution #{instance.pk}",
            instance=instance,
            candidate=candidate,
            case_label=_treasury_recovery_case_label(candidate.case),
            age_display=_treasury_recovery_age_display(candidate.age_seconds),
            recovering_as=request.user,
            cancel_url=change_url,
        )
        return render(request, "admin/treasury_request_recover.html", context)

    def treasury_request_cancel_view(self, request, pk):
        """
        O.3e-3 — confirmation screen for cancel_treasury_request()
        (O.3e-2). This method does not reimplement any state-machine
        logic — it only renders a read-only summary on GET, and on POST
        calls cancel_treasury_request() exactly as built there,
        unmodified.

        Unlike approve/reject/execute/recover, the required permission
        here is NOT fixed — it depends on whether request.user is the
        request's own requested_by (self-withdrawal, needs
        TREASURY_SUBMIT_PERMISSION) or someone else (administrative
        cancellation, needs TREASURY_REVIEW_PERMISSION), mirroring the
        dispatch frozen inside cancel_treasury_request() itself (O.3e-2
        Fase 0 Decisions 3/4). Both the button visibility below (in
        change_view()) and the permission check here re-derive the same
        two-branch rule independently of the service's own re-check
        under lock — same two-layer defense already used by every other
        Treasury admin view in this file.

        cancellation_reason is optional (O.3e-2 Fase 0 decision — never
        required for either actor), so there is no inline "field
        required" re-render branch here, unlike
        treasury_request_reject_view()'s mandatory rejection_reason.
        """
        from django.core.exceptions import PermissionDenied
        from django.http import Http404

        from .treasury_requests import (
            TREASURY_REVIEW_PERMISSION,
            TREASURY_SUBMIT_PERMISSION,
            TreasuryRequestNotPending,
            cancel_treasury_request,
        )

        instance = TreasuryOperationRequest.objects.filter(pk=pk).first()
        if instance is None:
            raise Http404("Treasury request not found.")

        is_self_withdrawal = instance.requested_by_id == request.user.pk
        if is_self_withdrawal:
            if not request.user.has_perm(TREASURY_SUBMIT_PERMISSION):
                raise PermissionDenied(f"Missing permission: {TREASURY_SUBMIT_PERMISSION}")
        else:
            if not request.user.has_perm(TREASURY_REVIEW_PERMISSION):
                raise PermissionDenied(f"Missing permission: {TREASURY_REVIEW_PERMISSION}")

        change_url = reverse("admin:simulator_treasuryoperationrequest_change", args=[instance.pk])

        if instance.status != TreasuryOperationRequest.ST_PENDING:
            messages.warning(
                request,
                f"⚠ Esta solicitud ya no está pendiente (estado actual: "
                f"{instance.status}) — no se puede cancelar.",
            )
            return redirect(change_url)

        if request.method == "POST":
            cancellation_reason = request.POST.get("cancellation_reason", "")
            try:
                cancel_treasury_request(
                    instance, request=request, cancellation_reason=cancellation_reason,
                )
            except TreasuryRequestNotPending:
                messages.warning(
                    request,
                    f"⚠ Esta solicitud ya no está pendiente (estado actual: "
                    f"{instance.status}) — no se puede cancelar.",
                )
            except TreasuryOperationRequest.DoesNotExist:
                raise Http404("Treasury request not found.")
            else:
                messages.success(request, f"✓ Treasury Request #{instance.pk} cancelada.")
            return redirect(change_url)

        context = dict(
            self.admin_site.each_context(request),
            title=f"Cancel Treasury Request #{instance.pk}",
            instance=instance,
            cancelling_as=request.user,
            is_self_withdrawal=is_self_withdrawal,
            cancel_url=change_url,
        )
        return render(request, "admin/treasury_request_cancel.html", context)

    # ── O.3d-4 — Treasury Operational Dashboard ───────────────────────

    def treasury_operational_dashboard_data(self, request):
        """
        JSON live-data endpoint. Redis-cached for 30 s (same pattern as
        BrokerRevenueSnapshotAdmin.broker_control_data() — raw redis-py,
        try/except non-fatal on both get and set, DB is the only source
        of truth); falls back to a direct DB read if Redis is
        unavailable either way.

        Access restricted to simulator.can_recover_treasury_execution —
        narrower than this ModelAdmin's own has_view_permission(), by
        design: this dashboard exists for the role that can act on a
        stuck execution, not every Treasury role that can merely view
        the changelist. Superusers pass via Django's own has_perm()
        contract, no special-casing here.

        recover_url is computed HERE, per request, AFTER the
        (potentially cached, potentially shared-across-viewers) payload
        is obtained — never baked into the cached JSON itself. See
        _compute_treasury_operational_dashboard_data()'s own docstring
        for why: self-conflict with requested_by/approved_by depends on
        request.user, which must never be memoized across different
        viewers sharing one 30s cache entry.
        """
        import json

        from django.conf import settings as _s
        from django.core.exceptions import PermissionDenied
        from django.http import JsonResponse

        if not request.user.has_perm("simulator.can_recover_treasury_execution"):
            raise PermissionDenied(
                "Missing permission: simulator.can_recover_treasury_execution"
            )

        _KEY = "trx:treasury:operational_dashboard:v1"
        _TTL = 30

        def _redis():
            import redis as _r
            url = (getattr(_s, "REDIS_URL", "") or "").strip() or "redis://127.0.0.1:6379/0"
            return _r.from_url(url, socket_connect_timeout=1, socket_timeout=1)

        payload = None
        try:
            cached = _redis().get(_KEY)
            if cached:
                payload = json.loads(cached)
        except Exception:
            payload = None

        if payload is None:
            payload = _compute_treasury_operational_dashboard_data()
            try:
                _redis().setex(_KEY, _TTL, json.dumps(payload))
            except Exception:
                pass

        for c in payload["candidates"]:
            c["recover_url"] = None
            if (
                c["eligible"]
                and c["requested_by_id"] != request.user.pk
                and c["approved_by_id"] != request.user.pk
            ):
                c["recover_url"] = reverse(
                    "admin:treasury_request_recover", args=[c["treasury_operation_request_id"]],
                )

        return JsonResponse(payload)

    def treasury_operational_dashboard_view(self, request):
        """HTML shell for the Treasury Operational Dashboard. JS polls
        /data/ every 10 s. Same permission gate as the data endpoint
        above — checked again here independently, since this is a
        separate URL a browser could hit directly."""
        from django.core.exceptions import PermissionDenied

        if not request.user.has_perm("simulator.can_recover_treasury_execution"):
            raise PermissionDenied(
                "Missing permission: simulator.can_recover_treasury_execution"
            )

        context = dict(
            self.admin_site.each_context(request),
            title="Treasury Operational Dashboard",
            data_url=reverse("admin:treasury_operational_dashboard_data"),
            changelist_url=reverse("admin:simulator_treasuryoperationrequest_changelist"),
            history_limit=TREASURY_DASHBOARD_HISTORY_LIMIT,
        )
        return render(request, "admin/treasury_operational_dashboard.html", context)


# ─────────────────────────────────────────────
# Audit Log — read-only
# ─────────────────────────────────────────────

from .retention_admin import AuditReadMixin


@admin.register(AuditLog)
class AuditLogAdmin(AuditReadMixin, admin.ModelAdmin):
    def get_urls(self):
        from .retention_admin import center
        from . import privacy_admin
        return [
            path("proteccion/", self.admin_site.admin_view(privacy_admin.center), name="simulator_privacy_center"),
            path("proteccion/numero/", self.admin_site.admin_view(privacy_admin.reveal), name="simulator_privacy_reveal"),
            path("centro/", self.admin_site.admin_view(center), name="simulator_audit_center"),
        ] + super().get_urls()

    list_display  = ("created_at", "event_type", "action", "user", "account", "ip", "request_id")
    list_filter   = ("event_type",)
    search_fields = ("event_type", "action", "ip", "request_id", "user__username")
    readonly_fields = (
        "event_type", "action", "user", "account",
        "ip", "endpoint", "method", "request_id", "detail", "created_at",
    )
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BrokerAuditEvent)
class BrokerAuditEventAdmin(AuditReadMixin, admin.ModelAdmin):
    """
    AUDIT-01 (post-review correction) — real append-only protection.
    BrokerAuditEvent rows are written exclusively by
    simulator/broker_audit.py; nothing may add, change, or delete a row
    through this admin, individually or in bulk. account/trade are
    already SET_NULL on delete (see the model) — deleting the
    underlying TradingAccount/Trade nulls the FK here, it never removes
    the historical event.
    """
    list_display  = (
        "timestamp", "severity", "category", "event_type",
        "actor_type", "account", "symbol", "description",
    )
    list_filter   = ("category", "severity", "actor_type")
    search_fields = (
        "event_type", "description", "symbol", "request_id",
        # AUDIT-02 — Payments domain search surface
        "funded_payout_request__id", "deposit__id", "correlation_id",
        # AUDIT-03 — Compliance domain search surface
        "user__username",
    )
    date_hierarchy = "timestamp"
    ordering = ("-timestamp",)
    readonly_fields = (
        "event_id", "event_type", "category", "severity", "timestamp",
        "actor_type", "actor_id", "account", "trade", "symbol",
        # AUDIT-02
        "funded_payout_request", "deposit", "correlation_id", "event_version",
        # AUDIT-03
        "user",
        "description", "metadata", "source_module", "request_id",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        # Belt-and-suspenders: has_delete_permission=False already hides
        # delete_selected, but strip it from the actions dict explicitly
        # so its absence is a structural guarantee, not an inference.
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


from . import liquidity_admin


@admin.register(LiquidityProvider)
class LiquidityProviderAdmin(admin.ModelAdmin):
    form = liquidity_admin.ProviderForm
    inlines = (liquidity_admin.InstrumentInline,)
    change_list_template = "admin/liquidity_providers.html"
    list_display = ("name", "enabled", "simulated_spread_markup_pips", "max_capacity_usd", "updated_at")
    list_filter = ("enabled",)
    search_fields = ("name",)
    readonly_fields = ("created_at", "updated_at")
    list_editable = ("enabled", "simulated_spread_markup_pips", "max_capacity_usd")

    def get_changelist_form(self, request, **kwargs):
        return super().get_changelist_form(request, form=self.form, **kwargs)

    def get_urls(self):
        from . import fix_admin, hybrid_admin, hedge_admin
        return [path("cobertura-demo/", self.admin_site.admin_view(
            lambda request: hedge_admin.panel(request, self)), name="simulator_hedge_demo"),
            path("hibrido-demo/", self.admin_site.admin_view(
            lambda request: hybrid_admin.panel(request, self)), name="simulator_hybrid_demo"),
            path("ensayo-fix/", self.admin_site.admin_view(
            lambda request: fix_admin.preview(request, self)),
            name="simulator_fix_rehearsal"),
            path("ensayo/", self.admin_site.admin_view(
            lambda request: liquidity_admin.preview(request, self)),
            name="simulator_liquidity_preview")] + super().get_urls()


@admin.register(LiquidityDecision)
class LiquidityDecisionAdmin(admin.ModelAdmin):
    """
    BOOK-05a — read-only visibility surface, same append-only protection
    pattern as RoutingDecisionAdmin. LiquidityDecision rows are written
    exclusively by simulator/liquidity_engine.py (BOOK-05c, not yet
    implemented — this table is empty until then); nothing may add,
    change, or delete a row through this admin, individually or in bulk.
    routing_decision/provider/position are already SET_NULL on delete
    (see the model) — deleting the underlying RoutingDecision/
    LiquidityProvider/Position nulls the FK here, it never removes the
    historical simulation.
    """
    list_display = (
        "decision_id", "symbol", "provider", "exposure_usd", "simulated_cost", "decided_at",
    )
    list_filter = ("provider", "symbol")
    search_fields = (
        "decision_id", "routing_decision__decision_id", "position__id",
    )
    ordering = ("-decided_at", "-id")
    readonly_fields = [f.name for f in LiquidityDecision._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


@admin.register(LiquidityLedger)
class LiquidityLedgerAdmin(admin.ModelAdmin):
    """
    BOOK-05d.1 — read-only visibility surface, same append-only
    protection pattern as LiquidityDecisionAdmin/RoutingDecisionAdmin.
    LiquidityLedger rows will be written exclusively by
    simulator/liquidity_ledger.py (BOOK-05d.2, not yet implemented —
    this table is empty until then); nothing may add, change, or delete
    a row through this admin, individually or in bulk. source_trade/
    liquidity_decision are already SET_NULL on delete (see the model) —
    deleting the underlying Trade/LiquidityDecision nulls the FK here,
    it never removes the historical simulated ledger entry.
    """
    list_display = (
        "id", "symbol", "simulated_pnl", "source_trade", "liquidity_decision", "created_at",
    )
    list_filter = ("symbol",)
    search_fields = (
        "source_trade__id", "liquidity_decision__decision_id",
    )
    ordering = ("-created_at", "-id")
    readonly_fields = [f.name for f in LiquidityLedger._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


@admin.register(DealingDeskDecision)
class DealingDeskDecisionAdmin(admin.ModelAdmin):
    """
    BOOK-06a — read-only visibility surface, same append-only protection
    pattern as LiquidityDecisionAdmin/LiquidityLedgerAdmin. DealingDeskDecision
    rows will be written exclusively by a future BOOK-06 writer (not yet
    implemented — this table is empty until then); nothing may add,
    change, or delete a row through this admin, individually or in bulk.
    routing_decision/position/liquidity_decision are already SET_NULL on
    delete (see the model) — deleting the underlying row nulls the FK
    here, it never removes the historical classification.
    """
    list_display = (
        "decision_id", "symbol", "is_simulated_hedge", "routing_profile_snapshot", "decided_at",
    )
    list_filter = ("is_simulated_hedge", "routing_profile_snapshot", "symbol")
    search_fields = (
        "decision_id", "routing_decision__decision_id", "position__id",
    )
    ordering = ("-decided_at", "-id")
    readonly_fields = [f.name for f in DealingDeskDecision._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


@admin.register(RoutingDecision)
class RoutingDecisionAdmin(admin.ModelAdmin):
    """
    BOOK-04e — read-only visibility surface, same append-only protection
    pattern as BrokerAuditEventAdmin. RoutingDecision rows are written
    exclusively by simulator/routing_engine.py; nothing may add, change,
    or delete a row through this admin, individually or in bulk.
    account/position are already SET_NULL on delete (see the model) —
    deleting the underlying TradingAccount/Position nulls the FK here,
    it never removes the historical decision.
    """
    list_display = (
        "decision_id", "book", "reason_code", "account", "position", "decided_at",
    )
    list_filter = ("book", "reason_code")
    search_fields = (
        "decision_id", "account__user__username", "position__id",
    )
    date_hierarchy = "decided_at"
    ordering = ("-decided_at", "-id")
    readonly_fields = [f.name for f in RoutingDecision._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


# ─────────────────────────────────────────────
# Broker Ecosystem Modules
# ─────────────────────────────────────────────

@admin.register(CalendarEvent)
class CalendarEventAdmin(admin.ModelAdmin):
    list_display  = ('title', 'currency', 'country', 'event_date', 'impact_badge', 'actual', 'forecast', 'published')
    list_filter   = ('impact', 'currency', 'published')
    search_fields = ('title', 'currency', 'country')
    ordering      = ('event_date',)
    list_editable = ('published',)
    date_hierarchy = 'event_date'
    fieldsets = (
        (None, {'fields': ('title', 'currency', 'country', 'event_date', 'impact', 'published')}),
        ('Datos', {'fields': ('actual', 'forecast', 'previous')}),
    )

    @admin.display(description='Impact')
    def impact_badge(self, obj):
        colors = {'HIGH': ('#4a0000', '#ef5350'), 'MEDIUM': ('#2a1a00', '#ff9800'), 'LOW': ('#0a2a1a', '#26a69a')}
        bg, fg = colors.get(obj.impact, ('#222', '#aaa'))
        return _badge(obj.impact, bg, fg)


@admin.register(Referral)
class ReferralAdmin(admin.ModelAdmin):
    # IB-ATTRIBUTION-FOUNDATION-01 — 'registrations' (the stored field) is
    # no longer written/read anywhere; real_registrations below reads the
    # live ReferralAttribution count instead. The field itself is kept
    # unused rather than dropped (see Referral.registrations' own comment
    # in models.py) — not shown here to avoid displaying a frozen/stale
    # number next to the real one.
    list_display  = ('user', 'code', 'clicks', 'real_registrations', 'estimated_commission', 'created_at')
    search_fields = ('user__username', 'code')
    # IB-PORTAL-08B — risk_status/frozen_*/estimated_commission were
    # previously editable here, letting staff bypass freeze_referral()/
    # unfreeze_referral() (simulator/ib_risk_holds.py) entirely: no
    # TREASURY_REVIEW_PERMISSION check, no required reason, no
    # IBRiskEvent, no AuditLog/BrokerAuditEvent entry — silently
    # defeating IB-RISK-HOLDS-07B's append-only audit guarantee.
    # risk_status/frozen_at/frozen_by/frozen_reason must only ever
    # change via Risk Desk's Freeze/Unfreeze actions (simulator/
    # ib_admin_ops.py). estimated_commission is separately locked here
    # because IB-PORTAL-08A found it dead/unused by the real commission
    # engine — the portal no longer reads it (see associates_view); a
    # freely staff-editable field never wired to real settlement is
    # exactly the kind of number that must not be hand-typed.
    readonly_fields = (
        'code', 'clicks', 'created_at',
        'risk_status', 'frozen_at', 'frozen_by', 'frozen_reason', 'estimated_commission',
    )
    ordering      = ('-created_at',)

    @admin.display(description='Registros (real)')
    def real_registrations(self, obj):
        return obj.attributions.count()

    def has_add_permission(self, request):
        return False


@admin.register(ReferralAttribution)
class ReferralAttributionAdmin(admin.ModelAdmin):
    """
    IB-ATTRIBUTION-FOUNDATION-01 — read-only audit log. Attribution rows
    are created exactly once, programmatically, by
    referral_attribution.py::attribute_user() at registration — never
    editable, addable, or deletable via admin, so this trail can never be
    silently mutated (Design Lock requirement 5).
    """
    list_display    = ('referred_user', 'referral', 'source', 'attributed_at')
    list_filter     = ('source',)
    search_fields   = ('referred_user__username', 'referral__code')
    readonly_fields = ('referred_user', 'referral', 'source', 'attributed_at')
    ordering        = ('-attributed_at',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Bonus)
class BonusAdmin(admin.ModelAdmin):
    list_display  = ('title', 'bonus_type', 'value', 'active', 'expires_at', 'created_at')
    list_filter   = ('active', 'bonus_type')
    list_editable = ('active',)
    search_fields = ('title', 'description')
    ordering      = ('-created_at',)
    fieldsets = (
        (None, {'fields': ('title', 'description', 'bonus_type', 'value', 'active')}),
        ('Expiración (opcional)', {'fields': ('expires_at',)}),
    )


@admin.register(BrokerDocument)
class BrokerDocumentAdmin(admin.ModelAdmin):
    list_display  = ('title', 'category', 'public', 'created_at')
    list_filter   = ('category', 'public')
    list_editable = ('public',)
    search_fields = ('title', 'description')
    ordering      = ('category', 'title')

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        # O.5e-1 — the stock ClearableFileInput widget links straight to
        # `.file.url` (raw MEDIA_URL); this swaps in a widget that links to
        # secure_broker_document_view instead, which re-checks `public`/
        # staff permissions on every request regardless of this link.
        if db_field.name == 'file':
            kwargs['widget'] = broker_document_secure_widget()
        return super().formfield_for_dbfield(db_field, request, **kwargs)


@admin.register(ExpertAdvisor)
class ExpertAdvisorAdmin(admin.ModelAdmin):
    list_display  = ('name', 'category', 'version', 'active', 'coming_soon', 'download_url', 'created_at')
    list_filter   = ('category', 'active', 'coming_soon')
    list_editable = ('active', 'coming_soon')
    search_fields = ('name', 'description')
    ordering      = ('category', 'name')


# ─────────────────────────────────────────────
# Broker Revenue Ledger
# ─────────────────────────────────────────────

@admin.register(BrokerSpreadConfig)
class BrokerSpreadConfigAdmin(admin.ModelAdmin):
    list_display   = (
        'symbol', 'spread_pips', 'enabled', 'is_dynamic',
        'manual_multiplier', 'manual_expires_at',
        'spread_bounds_enabled', 'min_spread', 'max_spread', 'created_at',
    )
    list_filter    = ('enabled', 'is_dynamic', 'spread_bounds_enabled')
    search_fields  = ('symbol',)
    list_editable  = ('spread_pips', 'enabled', 'is_dynamic', 'spread_bounds_enabled')
    readonly_fields = ('created_at', 'spread_units_explanation')
    fields = (
        'symbol', 'spread_pips', 'spread_units_explanation', 'enabled', 'is_dynamic',
        'manual_multiplier', 'manual_reason', 'manual_expires_at',
        'spread_bounds_enabled', 'min_spread', 'max_spread', 'created_at',
    )
    ordering       = ('symbol',)


    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == 'spread_pips':
            kwargs['label'] = 'Recargo total del broker (pips del instrumento)'
            kwargs['help_text'] = (
                'Se añade al spread del proveedor y se reparte entre bid y ask. '
                'No es un recargo completo por cada lado ni el spread final. '
                'El perfil de cuenta, límites y modo dinámico también pueden modificarlo.'
            )
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    @admin.display(description='Unidades y alcance del recargo')
    def spread_units_explanation(self, obj):
        from .spread_admin_preview import spread_units
        info = spread_units(obj)
        if info is None:
            return 'Selecciona un símbolo con especificación en el motor.'
        return format_html(
            '<p>1 pip = {} unidades de precio. Recargo base total: {}; '
            'mitad teórica por lado: {}.</p><p>{}</p><p>{}</p>'
            '<p>Vista del valor guardado; guarda para recalcular. No es una cotización. '
            'Activar esta configuración no habilita el instrumento.</p>',
            info['pip'], info['extra'], info['per_side'],
            ('Atención: el redondeo del instrumento puede alterar este recargo.'
             if info['rounding_required'] else 'El recargo cabe en la precisión del instrumento.'),
            ('Instrumento habilitado en el registro.' if info['instrument_enabled']
             else 'Instrumento deshabilitado: esta ficha no autoriza operaciones.'),
        )


class WithdrawalFeeConfigForm(forms.ModelForm):
    """A reason is required on every save — enforced at the form level
    (not the model level) so the lazily-created default row from
    get_current() never needs one, but every human-driven admin change
    does."""

    class Meta:
        model = WithdrawalFeeConfig
        fields = ("percent", "enabled", "reason")

    def clean_reason(self):
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError(
                "A reason is required for every change to the withdrawal fee policy."
            )
        return reason


@admin.register(WithdrawalFeeConfig)
class WithdrawalFeeConfigAdmin(admin.ModelAdmin):
    """
    WITHDRAWAL-ECONOMICS-01 — the minimum control certified in FASE A:
    superuser-only, mandatory reason on every change, audit-logged.
    NOT the full Owner Control Plane (TOTP re-authentication,
    idempotency-key-once-at-preview, BROKER-ECONOMICS-02C's pattern) —
    that remains an explicitly deferred future block, per FASE A §P.
    A normal staff account cannot view, add, change, or delete this
    row: has_module_permission alone hides it from a non-superuser's
    admin index entirely.
    """
    form = WithdrawalFeeConfigForm
    list_display = ("percent", "enabled", "updated_by", "updated_at")
    readonly_fields = ("updated_by", "updated_at")
    fields = ("percent", "enabled", "reason", "updated_by", "updated_at")

    def has_module_permission(self, request):
        return bool(request.user.is_active and request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        return bool(request.user.is_active and request.user.is_superuser)

    def has_add_permission(self, request):
        if not (request.user.is_active and request.user.is_superuser):
            return False
        return not WithdrawalFeeConfig.objects.exists()

    def has_change_permission(self, request, obj=None):
        return bool(request.user.is_active and request.user.is_superuser)

    def has_delete_permission(self, request, obj=None):
        return False  # singleton — WithdrawalFeeConfig.delete() also refuses at the model level

    def save_model(self, request, obj, form, change):
        old_percent, old_enabled = None, None
        if change:
            previous = WithdrawalFeeConfig.objects.filter(pk=obj.pk).first()
            if previous is not None:
                old_percent, old_enabled = previous.percent, previous.enabled

        obj.updated_by = request.user
        super().save_model(request, obj, form, change)

        from .audit import log_audit
        log_audit(
            request, "withdrawal.fee_config_changed",
            f"Withdrawal fee config changed by {request.user.username}: "
            f"percent {old_percent}→{obj.percent}, enabled {old_enabled}→{obj.enabled}",
            detail={
                "old_percent": str(old_percent) if old_percent is not None else None,
                "new_percent": str(obj.percent),
                "old_enabled": old_enabled,
                "new_enabled": obj.enabled,
                "reason": obj.reason,
            },
        )


@admin.register(Instrument)
class InstrumentAdmin(admin.ModelAdmin):
    """
    MD-5 FASE 1 (approved 2026-07-28) — this catalog is administrative
    reference only. `market_data.symbol_specs.SymbolSpec` remains the
    sole runtime authority for every field edited here (pricing,
    contract, margin, market-data routing, trading gate) — see
    docs/MARKET_DATA_ARCHITECTURE.md §5-6 and the MD-5 FASE 0 RFC
    (2026-07-28). Editing a row here has ZERO effect on live trading,
    pricing, risk, or order execution — this was a real, silent
    operator-error vector (no warning existed anywhere in this admin
    before this block), now made explicit via the warning banner below
    on every list/add/change view. Kept editable (not made readonly):
    `Instrument` remains a legitimate reference/staging catalog per the
    FASE 0 recommendation (Option B — code-first stays authoritative,
    no migration to DB-first) — the fix for the risk was visibility,
    not restricting a use case (drift comparison, future planning)
    that genuinely needs edits to keep working.
    """
    _RUNTIME_WARNING = (
        "⚠ Este catálogo es de referencia administrativa únicamente. "
        "NINGÚN campo editado aquí afecta el trading real, el pricing, el "
        "margen ni el riesgo — la fuente de verdad del runtime sigue "
        "siendo market_data.symbol_specs.SymbolSpec (código), no esta "
        "tabla. Ver docs/MARKET_DATA_ARCHITECTURE.md."
    )

    @admin.display(description="Reglas del motor (solo consulta)")
    def runtime_specification(self, obj):
        from .instrument_runtime_preview import runtime_comparison

        if obj is None or not obj.symbol:
            return "Guarda un símbolo para consultar su especificación."
        preview = runtime_comparison(obj)
        if preview is None:
            return "Sin especificación en el motor. Esta ficha no habilita operaciones."
        rows = format_html_join(
            "", "<tr><th>{}</th><td>{}</td><td>{}</td><td>{}</td></tr>",
            ((label, live, reference, "Coincide" if same else "Diferente")
             for label, live, reference, same in preview["rows"]),
        )
        return format_html(
            '<p>Símbolo: <strong>{}</strong>. Registro: <strong>{}</strong>.</p>'
            '<table><thead><tr><th>Regla</th><th>Motor</th>'
            '<th>Referencia guardada</th><th>Comparación</th></tr></thead>'
            '<tbody>{}</tbody></table>'
            '<p>El límite efectivo de apalancamiento también depende de la cuenta. '
            'La comisión y el recargo de spread dependen de sus reglas comerciales; '
            'esta tabla no es una cotización. Un registro habilitado no certifica '
            'la disponibilidad de precios ni la autorización de una orden.</p>',
            preview["symbol"], "Habilitado" if preview["enabled"] else "Desactivado", rows,
        )

    list_display = (
        'symbol', 'display_name', 'asset_class', 'trading_enabled',
        'market_data_provider', 'max_leverage', 'default_spread', 'spread_unit',
    )
    list_filter    = ('asset_class', 'trading_enabled', 'market_data_provider')
    search_fields  = ('symbol', 'display_name')
    ordering       = ('asset_class', 'symbol')
    readonly_fields = ('runtime_specification', 'created_at', 'updated_at')
    change_list_template = 'admin/demo_instruments_link.html'

    def get_urls(self):
        from .demo_instrument_admin import admin_view
        return [path('demo/', self.admin_site.admin_view(
            lambda request: admin_view(self, request)), name='simulator_instrument_demo')] + super().get_urls()


    def changelist_view(self, request, extra_context=None):
        messages.warning(request, self._RUNTIME_WARNING)
        return super().changelist_view(request, extra_context=extra_context)

    def add_view(self, request, form_url='', extra_context=None):
        messages.warning(request, self._RUNTIME_WARNING)
        return super().add_view(request, form_url, extra_context=extra_context)

    def change_view(self, request, object_id, form_url='', extra_context=None):
        messages.warning(request, self._RUNTIME_WARNING)
        return super().change_view(request, object_id, form_url, extra_context=extra_context)

    fieldsets = (
        ('Especificación efectiva del motor', {'fields': ('runtime_specification',)}),
        ('Identity', {
            'fields': ('symbol', 'display_name', 'asset_class', 'base_currency', 'quote_currency'),
        }),
        ('Pricing', {
            'fields': ('pip_size', 'tick_size', 'price_decimals'),
        }),
        ('Contract', {
            'fields': ('lot_step', 'min_lot', 'max_lot', 'contract_size'),
        }),
        ('Execution Costs', {
            'fields': ('default_spread', 'spread_unit', 'commission_per_lot', 'commission_pct'),
        }),
        ('Margin & PnL', {
            'fields': ('max_leverage', 'margin_mode', 'pnl_mode'),
        }),
        ('Market Data Routing', {
            'fields': ('market_data_provider', 'provider_symbol'),
        }),
        ('Trading Gate', {
            'fields': ('trading_enabled', 'session'),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )


@admin.register(BrokerLedger)
class BrokerLedgerAdmin(admin.ModelAdmin):
    # BOOK-02 — source_trade added: the field existed before but was never
    # populated by anything; COUNTERPARTY_PNL is the first entry type that
    # sets it, so it's now worth surfacing in the list view. revenue_type
    # already auto-lists COUNTERPARTY_PNL as a filter option (Django
    # populates list_filter choices from the field's `choices`, not from
    # distinct DB values) and `amount` already renders negative values
    # correctly with no code change (plain Decimal field).
    @admin.display(description="Dashboard")
    def revenue_dashboard_link(self, obj):
        url = reverse("admin:brokerledger_revenue_dashboard")
        return format_html('<a href="{}">→ Revenue Dashboard</a>', url)

    list_display   = ('id', 'revenue_type', 'amount', 'source_account', 'source_trade', 'symbol', 'created_at',
                       'economic_date', 'revenue_dashboard_link')
    list_filter    = ('revenue_type', 'created_at')
    search_fields  = ('symbol', 'source_account__id')
    readonly_fields = (
        'id', 'revenue_type', 'amount', 'source_account', 'source_trade',
        'source_ledger', 'symbol', 'meta', 'created_at',
        # BROKER-ECONOMICS-05 — read-only information only, per design:
        # no manual control to set/change economic_date is provided here.
        'economic_date',
    )
    ordering       = ('-created_at',)
    date_hierarchy = 'created_at'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["dashboard_url"] = reverse("admin:brokerledger_revenue_dashboard")
        return super().changelist_view(request, extra_context)

    def get_urls(self):
        urls = super().get_urls()
        return [
            path(
                "dashboard/",
                self.admin_site.admin_view(self.revenue_dashboard_view),
                name="brokerledger_revenue_dashboard",
            ),
        ] + urls

    def revenue_dashboard_view(self, request):
        import datetime
        from django.db.models.functions import TruncDay
        from django.utils import timezone

        from .reporting_scope import scope_ledger, ACCOUNT_SCOPES
        from django.core.exceptions import PermissionDenied
        if not self.has_view_permission(request):
            raise PermissionDenied
        f_scope = request.GET.get("account_scope", "real")
        if f_scope not in ACCOUNT_SCOPES:
            f_scope = "real"
        scoped = scope_ledger(BrokerLedger.objects.all(), f_scope)

        # ── GET filters ───────────────────────────────────────────────
        f_type   = request.GET.get("revenue_type", "").strip()
        f_symbol = request.GET.get("symbol", "").strip()
        f_from   = request.GET.get("date_from", "").strip()
        f_to     = request.GET.get("date_to", "").strip()

        # BOOK-02 — this dashboard predates COUNTERPARTY_PNL and is titled
        # "Revenue": COUNTERPARTY_PNL is B-Book directional PnL (can be
        # negative), not revenue, so it's excluded here to keep existing
        # totals unchanged (it is NOT selectable via f_type on this view
        # either — a dedicated counterparty PnL view is BOOK-03's job).
        qs = scoped
        if f_symbol:
            qs = qs.filter(symbol=f_symbol)
        if f_from:
            try:
                f_from = datetime.date.fromisoformat(f_from).isoformat()
                qs = qs.filter(created_at__date__gte=f_from)
            except Exception:
                f_from = ""
        if f_to:
            try:
                f_to = datetime.date.fromisoformat(f_to).isoformat()
                qs = qs.filter(created_at__date__lte=f_to)
            except Exception:
                f_to = ""

        counterparty_total = qs.filter(revenue_type=BrokerLedger.REV_COUNTERPARTY_PNL).aggregate(t=Sum("amount"))["t"] or 0
        qs = qs.exclude(revenue_type=BrokerLedger.REV_COUNTERPARTY_PNL)
        if f_type:
            qs = qs.filter(revenue_type=f_type)

        def _f(v):
            return float(v or 0)

        # ── Aggregate summary (filtered) ───────────────────────────────
        totals = qs.aggregate(
            grand_total   = Sum("amount"),
            commission    = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_COMMISSION)),
            spread        = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_SPREAD)),
            challenge_fee = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_CHALLENGE_FEE)),
            withdraw_fee  = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_WITHDRAW_FEE)),
            adjustment    = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_ADJUSTMENT)),
            row_count     = Count("id"),
        )

        # Period snapshots follow account scope, independently of other filters.
        now_dt    = timezone.now()
        today_s   = now_dt.date().isoformat()
        week_ago  = (now_dt - datetime.timedelta(days=7)).date().isoformat()
        month_ago = (now_dt - datetime.timedelta(days=30)).date().isoformat()
        _base     = scoped.exclude(revenue_type=BrokerLedger.REV_COUNTERPARTY_PNL)
        period    = {
            "today": _f(_base.filter(created_at__date=today_s).aggregate(t=Sum("amount"))["t"]),
            "week":  _f(_base.filter(created_at__date__gte=week_ago).aggregate(t=Sum("amount"))["t"]),
            "month": _f(_base.filter(created_at__date__gte=month_ago).aggregate(t=Sum("amount"))["t"]),
        }

        # ── By revenue type ────────────────────────────────────────────
        _label_map = dict(BrokerLedger.REVENUE_CHOICES)
        by_type = [
            {
                "key":   r["revenue_type"],
                "label": _label_map.get(r["revenue_type"], r["revenue_type"]),
                "total": _f(r["total"]),
                "count": r["count"],
            }
            for r in qs.values("revenue_type")
                       .annotate(total=Sum("amount"), count=Count("id"))
                       .order_by("-total")
        ]

        # ── By symbol (top 15) ─────────────────────────────────────────
        by_symbol = [
            {"symbol": r["symbol"], "total": _f(r["total"]), "count": r["count"]}
            for r in qs.exclude(symbol__isnull=True).exclude(symbol="")
                       .values("symbol")
                       .annotate(total=Sum("amount"), count=Count("id"))
                       .order_by("-total")[:15]
        ]

        # ── By account (top 15) ────────────────────────────────────────
        by_account = [
            {
                "account_id": r["source_account_id"],
                "username":   r["source_account__user__username"] or f"#{r['source_account_id']}",
                "total":      _f(r["total"]),
                "count":      r["count"],
            }
            for r in qs.exclude(source_account__isnull=True)
                       .values("source_account_id", "source_account__user__username")
                       .annotate(total=Sum("amount"), count=Count("id"))
                       .order_by("-total")[:15]
        ]

        # ── Daily trend (last 30 days, filtered) ───────────────────────
        daily = [
            {
                "day":   r["day"].strftime("%Y-%m-%d"),
                "total": _f(r["total"]),
                "count": r["count"],
            }
            for r in qs.filter(created_at__date__gte=month_ago)
                       .annotate(day=TruncDay("created_at"))
                       .values("day")
                       .annotate(total=Sum("amount"), count=Count("id"))
                       .order_by("day")
        ]

        # ── Dropdown helpers ────────────────────────────────────────────
        all_symbols = list(
            BrokerLedger.objects.exclude(symbol__isnull=True).exclude(symbol="")
                                .values_list("symbol", flat=True)
                                .distinct().order_by("symbol")
        )

        context = dict(
            self.admin_site.each_context(request),
            title           = "Broker Revenue Dashboard",
            f_scope         = f_scope,
            account_scopes  = ACCOUNT_SCOPES.items(),
            scope_label     = ACCOUNT_SCOPES[f_scope],
            counterparty_total = counterparty_total,
            grand_total     = _f(totals["grand_total"]),
            t_commission    = _f(totals["commission"]),
            t_spread        = _f(totals["spread"]),
            t_challenge     = _f(totals["challenge_fee"]),
            t_withdraw      = _f(totals["withdraw_fee"]),
            t_adjustment    = _f(totals["adjustment"]),
            row_count       = totals["row_count"] or 0,
            period          = period,
            by_type         = by_type,
            by_symbol       = by_symbol,
            by_account      = by_account,
            daily           = daily,
            all_symbols     = all_symbols,
            # BOOK-02 — COUNTERPARTY_PNL is excluded from this dashboard's
            # queryset (see above); omit it from the filter dropdown too so
            # there's no selectable option that always yields zero rows.
            revenue_choices = [c for c in BrokerLedger.REVENUE_CHOICES if c[0] != BrokerLedger.REV_COUNTERPARTY_PNL],
            f_type          = f_type,
            f_symbol        = f_symbol,
            f_from          = f_from,
            f_to            = f_to,
            changelist_url  = reverse("admin:simulator_brokerledger_changelist"),
        )
        return render(request, "admin/broker_revenue_dashboard.html", context)


# ─────────────────────────────────────────────
# Broker Analytics Engine
# ─────────────────────────────────────────────

def _build_equity_svg(snapshots: list, width: int = 800, height: int = 120) -> str:
    """
    Generate an inline SVG polyline from a list of BrokerRevenueSnapshot objects.
    x-axis = time-proportional, y-axis = total_revenue normalized to [10, 110] px.
    Returns empty string if fewer than 2 points.
    """
    if len(snapshots) < 2:
        return ""
    values = [float(s.total_revenue) for s in snapshots]
    min_v, max_v = min(values), max(values)
    v_range = max_v - min_v
    pad_top, pad_bot = 10, 10
    draw_h = height - pad_top - pad_bot
    n = len(snapshots)

    pts = []
    for i, v in enumerate(values):
        x = round(i / (n - 1) * width, 2)
        y = round(
            pad_top + (1.0 - (v - min_v) / v_range) * draw_h
            if v_range > 0 else height / 2,
            2,
        )
        pts.append((x, y))

    poly   = " ".join(f"{x},{y}" for x, y in pts)
    fill_p = f"0,{height} {poly} {width},{height}"

    return (
        f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" '
        f'preserveAspectRatio="none" style="width:100%;height:{height}px;display:block;">'
        f'<defs>'
        f'<linearGradient id="rg" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0%" stop-color="#e8c84a" stop-opacity="0.22"/>'
        f'<stop offset="100%" stop-color="#e8c84a" stop-opacity="0.02"/>'
        f'</linearGradient>'
        f'</defs>'
        f'<polygon points="{fill_p}" fill="url(#rg)"/>'
        f'<polyline points="{poly}" fill="none" stroke="#e8c84a" stroke-width="1.8" '
        f'stroke-linejoin="round" stroke-linecap="round"/>'
        f'</svg>'
    )


def _downsample(rows: list, max_pts: int = 300) -> list:
    """Thin a list to at most max_pts evenly-spaced entries."""
    if len(rows) <= max_pts:
        return rows
    step = len(rows) / max_pts
    return [rows[int(i * step)] for i in range(max_pts)]


def _compute_control_data(account_scope="real") -> dict:
    """
    Build the live broker control center JSON payload.
    Pure read — no writes to any financial table.
    Called by broker_control_data() which wraps it with Redis caching.
    """
    import datetime
    from .reporting_scope import normalize_scope, scope_ledger, scope_accounts, reporting_exposure, ACCOUNT_SCOPES
    account_scope = normalize_scope(account_scope)
    from .risk_panel import scope_alerts, valuation_ready
    from django.utils import timezone
    snapshot_start = timezone.now()
    live_exposure = reporting_exposure(account_scope)
    from django.db.models import Sum, Q

    def _f(v): return float(v or 0)

    # BOOK-03 — today_start now comes from the single shared UTC period
    # builder (simulator/broker_pnl.py) instead of a locally-rolled
    # .replace(hour=0,...). Mathematically identical (UTC midnight of the
    # current day) — not a semantic change, just deduplication (FASE 4).
    # week_start/month_start/day_24h stay as local ROLLING windows
    # (now-7d/now-30d/now-24h) for this trend view — deliberately NOT
    # redirected to the engine's calendar week/month periods, which are a
    # different concept (Monday-anchored / 1st-of-month-anchored) and
    # would silently change these numbers; see BOOK-03 ENTREGA FASE 4.
    from .broker_pnl import utc_period_window, PERIOD_TODAY
    now          = timezone.now()
    today_start, _ = utc_period_window(PERIOD_TODAY, now=now)
    yest_start   = today_start - datetime.timedelta(days=1)
    week_start   = now - datetime.timedelta(days=7)
    month_start  = now - datetime.timedelta(days=30)
    day_24h      = now - datetime.timedelta(hours=24)

    # Historical global snapshots mix account classes; scoped reports read
    # the source ledgers and the existing exposure calculator instead.
    bl = scope_ledger(BrokerLedger.objects.all(), account_scope).exclude(
        revenue_type=BrokerLedger.REV_COUNTERPARTY_PNL)
    dangerous = [{"symbol": e.symbol, "net_usd": float(e.net_notional),
                  "is_high_risk": e.concentration_pct > 25,
                  "unrealized_pnl": float(e.trader_unrealized_pnl),
                  "concentration_pct": float(e.concentration_pct)}
                 for e in sorted(live_exposure.by_symbol.values(),
                                 key=lambda e: abs(e.net_notional), reverse=True)[:5]]
    today_agg = bl.filter(created_at__gte=today_start).aggregate(
        total     = Sum("amount"),
        spread    = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_SPREAD)),
        comm      = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_COMMISSION)),
        challenge = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_CHALLENGE_FEE)),
        withdraw  = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_WITHDRAW_FEE)),
    )
    t_yesterday = _f(bl.filter(created_at__gte=yest_start, created_at__lt=today_start)
                       .aggregate(t=Sum("amount"))["t"])
    t_week  = _f(bl.filter(created_at__gte=week_start).aggregate(t=Sum("amount"))["t"])
    t_month = _f(bl.filter(created_at__gte=month_start).aggregate(t=Sum("amount"))["t"])

    # Q5 — bounded by 24h range: top 5 symbols
    top_symbols = list(
        bl.filter(created_at__gte=day_24h, symbol__isnull=False)
        .exclude(symbol="")
        .values("symbol")
        .annotate(rev=Sum("amount"))
        .order_by("-rev")[:5]
    )

    # Q6 — bounded by 24h range: top 5 accounts
    top_accounts = list(
        bl.filter(created_at__gte=day_24h, source_account__isnull=False)
        .values("source_account_id", "source_account__user__username")
        .annotate(rev=Sum("amount"))
        .order_by("-rev")[:5]
    )

    # Derived scalars
    t_today     = _f(today_agg["total"])
    totals = bl.aggregate(total=Sum("amount"),
        spread=Sum("amount", filter=Q(revenue_type="SPREAD")),
        commission=Sum("amount", filter=Q(revenue_type="COMMISSION")))
    t_lifetime, t_spread_all, t_comm_all = (_f(totals[k]) for k in ("total", "spread", "commission"))

    growth_pct = round((t_today - t_yesterday) / t_yesterday * 100, 1) if t_yesterday > 0 else 0.0

    sc_sum     = t_spread_all + t_comm_all
    spread_pct = round(t_spread_all / sc_sum * 100, 1) if sc_sum > 0 else 0.0
    comm_pct   = round(t_comm_all   / sc_sum * 100, 1) if sc_sum > 0 else 0.0

    # BOOK-03 — Broker PnL decomposition (B-book counter-party model).
    # Single source of truth: simulator/broker_pnl.py, reading BrokerLedger
    # directly (never re-deriving from BrokerRevenueSnapshot, which only
    # ever tracked fee revenue — see that model's docstring). Replaces the
    # old net_broker_pnl = t_lifetime(fee revenue only) + unrealized_risk,
    # which silently omitted the realized counterparty result entirely
    # (BOOK-01 finding) and mislabeled fee revenue as "realized broker PnL".
    from .broker_pnl import calculate_broker_pnl, PERIOD_LIFETIME
    lifetime_pnl = calculate_broker_pnl(period=PERIOD_LIFETIME, now=now, account_scope=account_scope)
    realized_fee_revenue     = float(lifetime_pnl.fee_revenue)
    realized_counterparty_pnl = float(lifetime_pnl.counterparty_pnl)
    realized_adjustments     = float(lifetime_pnl.adjustments)
    realized_net_pnl         = float(lifetime_pnl.broker_net_pnl)
    coverage_pct             = lifetime_pnl.coverage_pct
    historical_incomplete    = lifetime_pnl.historical_incomplete

    # Unrealized: broker's simulated counter-party risk on currently OPEN
    # positions (exposure_engine, routing-filtered — a separate, documented
    # BOOK-01 finding, not something BOOK-03 changes). Kept strictly apart
    # from the realized figures above — never summed into realized_net_pnl.
    unrealized_counterparty_risk = float(live_exposure.broker_unrealized_counterparty_pnl)
    projected_net_including_open_positions = realized_net_pnl + unrealized_counterparty_risk

    # Back-compat aliases (old field names some earlier iteration of this
    # view/template referenced) — now correctly sourced instead of being
    # fee-revenue-only. Prefer the explicit realized_*/unrealized_*/
    # projected_* names above for anything new.
    unrealized_risk = unrealized_counterparty_risk
    net_broker_pnl  = projected_net_including_open_positions

    # Daily pace — extrapolate today's revenue to EOD
    elapsed_s = max(1, (now - today_start).total_seconds())
    pace_eod  = round(t_today * (86400 / elapsed_s), 2) if t_today > 0 else 0.0

    snap_age_s = max(0, int((timezone.now() - snapshot_start).total_seconds()))

    # RISK-01 — live open-position exposure, single source of truth
    # (simulator/broker_exposure.py). Kept in its OWN block, separate from
    # "ops" above (which stays sourced from BrokerEquitySnapshot/
    # snapshots.py — untouched, including that path's known contract_size
    # bug, see broker_exposure.py's module docstring) and from "broker_pnl"
    # (BOOK-03, realized-only). projected_broker_result combines BOOK-03's
    # realized_net_pnl with RISK-01's live unrealized counterparty PnL —
    # the two numbers are never merged under an ambiguous name.
    projected_broker_result = realized_net_pnl + float(live_exposure.broker_unrealized_counterparty_pnl)

    # RISK-03 — Broker Health, single source of truth
    # (simulator/broker_alerts.py). Pure observation — never blocks
    # anything, just surfaces what collect_risk_alerts() already found.
    from .broker_alerts import broker_health_summary
    broker_health = broker_health_summary()

    # AUDIT-01 (post-review correction) — this dashboard computation is
    # READ-ONLY with respect to the audit trail. It used to also call
    # broker_audit.record_active_alerts() here, which meant an alert was
    # only ever persisted if a staff member happened to have this
    # dashboard open — a GET/poll should never be what decides whether
    # broker history exists. Alert observations are now persisted
    # exclusively by tasks.py's observe_broker_risk_alerts_task (a
    # periodic Celery task calling broker_audit.observe_broker_alerts()),
    # entirely outside this request path. _compute_control_data() only
    # ever READS BrokerAuditEvent below (recent_audit_events), never
    # writes one.
    from . import broker_audit as _audit

    return {
        "ts": snapshot_start.isoformat(),
        "scope_alerts": scope_alerts(account_scope, live_exposure),
        "valuation_complete": valuation_ready(live_exposure),
        "account_scope": account_scope, "scope_label": ACCOUNT_SCOPES[account_scope],
        "broker_health_scope": "global",
        "snap_age_s": snap_age_s,
        "revenue": {
            "today":      t_today,
            "yesterday":  t_yesterday,
            "week":       t_week,
            "month":      t_month,
            "lifetime":   t_lifetime,
            "spread":     t_spread_all,
            "commission": t_comm_all,
            "challenge":  _f(today_agg["challenge"]),
            "withdraw":   _f(today_agg["withdraw"]),
            "growth_pct": growth_pct,
        },
        "ops": {
            "active_accounts":  scope_accounts(TradingAccount.objects.filter(status="Activo"), account_scope).count(),
            "open_positions":   live_exposure.open_position_count,
            "net_exposure_usd": float(live_exposure.net_notional) if valuation_ready(live_exposure) else None,
            "gross_long":       float(live_exposure.long_notional),
            "gross_short":      float(live_exposure.short_notional),
        },
        "broker_pnl": {
            # BOOK-03 — full breakdown, correctly labeled. "realized"/
            # "unrealized_risk"/"net" are kept for any old consumer but now
            # point at the CORRECT (net, not fee-only) figures.
            "realized_fee_revenue":     realized_fee_revenue,
            "realized_counterparty_pnl": realized_counterparty_pnl,
            "realized_adjustments":     realized_adjustments,
            "realized_net_pnl":         realized_net_pnl,
            "unrealized_counterparty_risk": unrealized_counterparty_risk,
            "projected_net_including_open_positions": projected_net_including_open_positions,
            "coverage_pct":             coverage_pct,
            "historical_incomplete":    historical_incomplete,
            # Back-compat aliases — "realized" now means the real net
            # realized figure, NOT fee revenue (BOOK-01/BOOK-03 fix).
            "realized":        realized_net_pnl,
            "unrealized_risk": unrealized_counterparty_risk,
            "net":             projected_net_including_open_positions,
        },
        "top_symbols": [
            {"symbol": r["symbol"], "rev_24h": float(r["rev"])}
            for r in top_symbols
        ],
        "top_accounts": [
            {
                "account_id":     r["source_account_id"],
                "account_number": r["source_account__user__username"] or f"#{r['source_account_id']}",
                "rev_24h":        float(r["rev"]),
            }
            for r in top_accounts
        ],
        "dangerous_exposure": dangerous,
        "spread_commission_ratio": {
            "spread_pct":     spread_pct,
            "commission_pct": comm_pct,
        },
        "daily_rev_today": {
            "amount":   t_today,
            "pace_eod": pace_eod,
        },
        "risk_exposure": {
            # RISK-01 — live, correctly-computed (qty * price * contract_size,
            # fresh-price-only) open-position exposure. Separate from "ops"
            # and "broker_pnl" above by design (FASE 8 — never one ambiguous
            # number for realized + unrealized + notional).
            "open_position_count": live_exposure.open_position_count,
            "account_count":       live_exposure.account_count,
            "symbol_count":        live_exposure.symbol_count,
            "long_quantity":       float(live_exposure.long_quantity),
            "short_quantity":      float(live_exposure.short_quantity),
            "gross_quantity":      float(live_exposure.gross_quantity),
            "net_quantity":        float(live_exposure.net_quantity),
            "long_notional":       float(live_exposure.long_notional),
            "short_notional":      float(live_exposure.short_notional),
            "gross_notional":      float(live_exposure.gross_notional),
            "net_notional":        float(live_exposure.net_notional),
            "trader_unrealized_pnl": float(live_exposure.trader_unrealized_pnl),
            "broker_unrealized_counterparty_pnl": float(live_exposure.broker_unrealized_counterparty_pnl),
            "margin_used":         float(live_exposure.margin_used),
            "largest_symbol":      live_exposure.largest_symbol,
            "largest_symbol_gross_notional": float(live_exposure.largest_symbol_gross_notional),
            "pricing_coverage_pct": float(live_exposure.pricing_coverage_pct),
            "unpriced_position_count": live_exposure.unpriced_position_count,
            "missing_symbols": sorted(live_exposure.stale_or_missing_symbols),
            "frozen_symbols": sorted(live_exposure.market_closed_frozen_symbols),
            # BOOK-03 realized_net_pnl + RISK-01 unrealized counterparty PnL.
            "projected_broker_result": projected_broker_result,
        },
        "broker_health": broker_health,
        # AUDIT-01 — FASE 8: simple recent-events view, no dashboard
        # redesign. Read-only; broker_audit.recent_events() is a plain
        # ordered query, nothing computed or cached here.
        "recent_audit_events": [
            {
                "timestamp":   e.timestamp.isoformat(),
                "severity":    e.severity,
                "category":    e.category,
                "event_type":  e.event_type,
                "account_id":  e.account_id,
                "symbol":      e.symbol,
                "description": e.description,
            }
            for e in _audit.recent_events(25)
        ],
    }


@admin.register(BrokerRevenueSnapshot)
class BrokerRevenueSnapshotAdmin(admin.ModelAdmin):

    @admin.display(description="Total Revenue")
    def total_col(self, obj):
        return format_html(
            '<span style="color:#e8c84a;font-weight:700">${}</span>',
            f"{float(obj.total_revenue):,.2f}",
        )

    @admin.display(description="Period Revenue")
    def period_col(self, obj):
        v = float(obj.period_revenue)
        color = "#27ae60" if v > 0 else "#888"
        return format_html(
            '<span style="color:{};font-weight:700">{}</span>',
            color, f"+${v:,.4f}",
        )

    @admin.display(description="Net Exposure")
    def exposure_col(self, obj):
        v = float(obj.net_exposure_usd)
        color = "#ef5350" if abs(v) > 10000 else "#e67e22" if abs(v) > 5000 else "#27ae60"
        return format_html(
            '<span style="color:{};font-weight:700">{}</span>',
            color, f"${v:+,.2f}",
        )

    @admin.display(description="Analytics")
    def analytics_link(self, obj):
        url = reverse("admin:brokerrevsnap_analytics")
        return format_html('<a href="{}">→ Broker Analytics</a>', url)

    @admin.display(description="Control Center")
    def control_center_link(self, obj):
        url = reverse("admin:brokerrevsnap_control")
        return format_html('<a href="{}">→ Broker Control Center</a>', url)

    list_display    = ("taken_at", "total_col", "period_col",
                       "active_accounts", "open_positions", "exposure_col",
                       "analytics_link", "control_center_link")
    list_filter     = ("taken_at",)
    date_hierarchy  = "taken_at"
    ordering        = ("-taken_at",)
    readonly_fields = (
        "taken_at",
        "total_revenue", "total_commission", "total_spread",
        "total_challenge", "total_withdraw", "total_adjustment",
        "period_revenue", "period_commission", "period_spread",
        "active_accounts", "open_positions",
        "net_exposure_usd", "gross_long_usd", "gross_short_usd",
    )

    def has_add_permission(self, request):        return False
    def has_change_permission(self, request, obj=None): return False
    def has_delete_permission(self, request, obj=None): return False

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["analytics_url"]      = reverse("admin:brokerrevsnap_analytics")
        extra_context["control_center_url"] = reverse("admin:brokerrevsnap_control")
        return super().changelist_view(request, extra_context)

    def get_urls(self):
        return [
            path(
                "analytics/",
                self.admin_site.admin_view(self.analytics_view),
                name="brokerrevsnap_analytics",
            ),
            path(
                "broker-control/",
                self.admin_site.admin_view(self.broker_control_view),
                name="brokerrevsnap_control",
            ),
            path(
                "broker-control/review/<int:event_id>/",
                self.admin_site.admin_view(self.review_observation),
                name="brokerrevsnap_review",
            ),
            path(
                "broker-control/data/",
                self.admin_site.admin_view(self.broker_control_data),
                name="brokerrevsnap_control_data",
            ),
        ] + super().get_urls()

    # ── Broker Control Center ─────────────────────────────────────────────────

    def review_observation(self, request, event_id):
        from .risk_panel import review
        return review(request, event_id)

    def broker_control_data(self, request):
        """Short per-scope cache. Recompute if unavailable, stale or from an older build."""
        import json
        from django.http import JsonResponse
        from django.conf import settings as _s

        from .reporting_scope import normalize_scope
        from django.core.exceptions import PermissionDenied
        if not request.user.has_perm("simulator.view_brokerledger"):
            raise PermissionDenied
        scope = normalize_scope(request.GET.get("account_scope"))
        from .risk_panel import CACHE_SECONDS, MAX_AGE_SECONDS, observations, snapshot_age
        before = request.GET.get("risk_before", "")
        if before and (not before.isascii() or not before.isdigit() or len(before) > 19
                       or not 0 < int(before) < 2**63):
            return JsonResponse({"ok": False}, status=400)
        _KEY = "trx:broker:control:scoped-v1:" + scope

        def respond(payload):
            data = dict(payload, snap_age_s=snapshot_age(payload), stale_after_s=MAX_AGE_SECONDS)
            # Per-viewer permissions and acknowledgements must stay outside Redis.
            data["reviews"] = observations(request.user, int(before) if before else None)
            response = JsonResponse(data)
            response["Cache-Control"] = "private, no-store"
            return response

        def _redis():
            import redis as _r
            url = (getattr(_s, "REDIS_URL", "") or "").strip() or "redis://127.0.0.1:6379/0"
            return _r.from_url(url, socket_connect_timeout=1, socket_timeout=1)

        # 1. Cache hit?
        try:
            cached = _redis().get(_KEY)
            if cached:
                data = json.loads(cached)
                age = snapshot_age(data)
                if (age is not None and age < CACHE_SECONDS and data.get("account_scope") == scope
                        and "scope_alerts" in data and "valuation_complete" in data):
                    return respond(data)
        except Exception:
            pass

        # 2. Compute from DB
        payload = _compute_control_data(account_scope=scope)

        # 3. Write cache (non-fatal if Redis is unavailable)
        try:
            _redis().setex(_KEY, CACHE_SECONDS, json.dumps(payload))
        except Exception:
            pass

        return respond(payload)

    def broker_control_view(self, request):
        """HTML shell for the Broker Control Center. JS polls /data/ every 10 s."""
        from .reporting_scope import normalize_scope, ACCOUNT_SCOPES
        from django.core.exceptions import PermissionDenied
        if not request.user.has_perm("simulator.view_brokerledger"):
            raise PermissionDenied
        scope = normalize_scope(request.GET.get("account_scope"))
        context = dict(
            self.admin_site.each_context(request),
            account_scope=scope, account_scopes=ACCOUNT_SCOPES.items(), scope_label=ACCOUNT_SCOPES[scope],
            title             = "Broker Control Center",
            data_url          = reverse("admin:brokerrevsnap_control_data") + "?account_scope=" + scope,
            analytics_url     = reverse("admin:brokerrevsnap_analytics") + "?account_scope=" + scope,
            changelist_url    = reverse("admin:simulator_brokerrevenuesnapshot_changelist"),
            revenue_url       = reverse("admin:brokerledger_revenue_dashboard"),
            exposure_url      = reverse("admin:broker_live_analytics"),
            is_superuser      = request.user.is_superuser,
            shadow_exposure_url = reverse("admin:broker_shadow_exposure"),
        )
        return render(request, "admin/broker_control_center.html", context)

    def analytics_view(self, request):
        from .reporting_scope import normalize_scope, scope_ledger, scope_accounts, reporting_exposure, ACCOUNT_SCOPES
        from .book_b_reporting import revenue_curve
        from django.core.exceptions import PermissionDenied
        if not request.user.has_perm("simulator.view_brokerledger"):
            raise PermissionDenied
        scope = normalize_scope(request.GET.get("account_scope"))
        scoped = scope_ledger(BrokerLedger.objects.all(), scope)
        exposure = reporting_exposure(scope)
        import datetime
        from django.db.models import Sum, Count, Q
        from django.db.models.functions import TruncDay
        from django.utils import timezone
        from django.utils.html import mark_safe

        now_dt    = timezone.now()
        today     = now_dt.date()
        yesterday = today - datetime.timedelta(days=1)
        week_ago  = today - datetime.timedelta(days=7)
        month_ago = today - datetime.timedelta(days=30)

        def _f(v): return float(v or 0)

        # ── Window toggle ─────────────────────────────────────────────
        window = request.GET.get("window", "24h")
        if window not in ("24h", "7d", "30d"):
            window = "24h"
        _window_delta = {"24h": datetime.timedelta(hours=24),
                          "7d": datetime.timedelta(days=7),
                          "30d": datetime.timedelta(days=30)}
        curve_since = now_dt - _window_delta[window]
        curve_qs = revenue_curve(scoped, curve_since, now_dt)
        curve_pts    = _downsample(curve_qs)
        equity_svg   = mark_safe(_build_equity_svg(curve_pts))
        curve_first  = curve_pts[0].taken_at.strftime("%Y-%m-%d %H:%M") if curve_pts else "—"
        curve_last   = curve_pts[-1].taken_at.strftime("%Y-%m-%d %H:%M") if curve_pts else "—"
        curve_start_val = float(curve_pts[0].total_revenue)  if curve_pts else 0.0
        curve_end_val   = float(curve_pts[-1].total_revenue) if curve_pts else 0.0
        curve_delta     = curve_end_val - curve_start_val

        # ── KPI cards ─────────────────────────────────────────────────
        # BOOK-02 — excludes COUNTERPARTY_PNL (B-Book directional PnL, can
        # be negative) so this "revenue" view keeps its pre-BOOK-02 meaning.
        bl = scoped.exclude(revenue_type=BrokerLedger.REV_COUNTERPARTY_PNL)
        t_today     = _f(bl.filter(created_at__date=today).aggregate(t=Sum("amount"))["t"])
        t_yesterday = _f(bl.filter(created_at__date=yesterday).aggregate(t=Sum("amount"))["t"])
        t_week      = _f(bl.filter(created_at__date__gte=week_ago).aggregate(t=Sum("amount"))["t"])
        t_month     = _f(bl.filter(created_at__date__gte=month_ago).aggregate(t=Sum("amount"))["t"])
        t_lifetime = _f(bl.aggregate(t=Sum("amount"))["t"])
        growth_pct  = (
            round((t_today - t_yesterday) / t_yesterday * 100, 1)
            if t_yesterday > 0 else None
        )

        # ── Revenue by type (all time) ────────────────────────────────
        _label = dict(BrokerLedger.REVENUE_CHOICES)
        by_type = [
            {
                "key":   r["revenue_type"],
                "label": _label.get(r["revenue_type"], r["revenue_type"]),
                "total": _f(r["total"]),
                "count": r["count"],
            }
            for r in bl.values("revenue_type")
                       .annotate(total=Sum("amount"), count=Count("id"))
                       .order_by("-total")
        ]
        t_spread_all     = next((r["total"] for r in by_type if r["key"] == "SPREAD"),     0.0)
        t_commission_all = next((r["total"] for r in by_type if r["key"] == "COMMISSION"), 0.0)
        sc_sum           = t_spread_all + t_commission_all
        spread_pct       = round(t_spread_all     / sc_sum * 100, 1) if sc_sum > 0 else 0.0
        commission_pct   = round(t_commission_all / sc_sum * 100, 1) if sc_sum > 0 else 0.0

        # ── Top 10 symbols (30d) ──────────────────────────────────────
        top_symbols = [
            {"symbol": r["symbol"], "total": _f(r["total"]), "count": r["count"]}
            for r in bl.filter(created_at__date__gte=month_ago)
                       .exclude(symbol__isnull=True).exclude(symbol="")
                       .values("symbol")
                       .annotate(total=Sum("amount"), count=Count("id"))
                       .order_by("-total")[:10]
        ]

        # ── Top 10 accounts (30d) ─────────────────────────────────────
        top_accounts = [
            {
                "account_id": r["source_account_id"],
                "username":   r["source_account__user__username"] or f"#{r['source_account_id']}",
                "total":      _f(r["total"]),
                "count":      r["count"],
            }
            for r in bl.exclude(source_account__isnull=True)
                       .filter(created_at__date__gte=month_ago)
                       .values("source_account_id", "source_account__user__username")
                       .annotate(total=Sum("amount"), count=Count("id"))
                       .order_by("-total")[:10]
        ]

        # ── Daily revenue bars (last 30 days) ─────────────────────────
        daily = [
            {"day": r["day"].strftime("%Y-%m-%d"), "total": _f(r["total"]), "count": r["count"]}
            for r in bl.filter(created_at__date__gte=month_ago)
                       .annotate(day=TruncDay("created_at"))
                       .values("day")
                       .annotate(total=Sum("amount"), count=Count("id"))
                       .order_by("day")
        ]
        daily_max = max((d["total"] for d in daily), default=1.0) or 1.0

        # ── Exposure × Revenue merge ───────────────────────────────────
        rev_by_sym = {
            r["symbol"]: _f(r["total"])
            for r in bl.filter(created_at__date__gte=month_ago)
                       .exclude(symbol__isnull=True).exclude(symbol="")
                       .values("symbol")
                       .annotate(total=Sum("amount"))
        }
        exp_by_sym = exposure.by_symbol

        exp_rev = []
        for sym in sorted(set(rev_by_sym) | set(exp_by_sym)):
            e = exp_by_sym.get(sym)
            exp_rev.append({
                "symbol":           sym,
                "revenue_30d":      rev_by_sym.get(sym, 0.0),
                "net_usd":          float(e.net_notional)           if e else 0.0,
                "concentration_pct": float(e.concentration_pct) if e else 0.0,
                "unrealized_pnl":   float(e.trader_unrealized_pnl)    if e else 0.0,
                "is_high_risk":     e.concentration_pct > 25 if e else False,
            })
        exp_rev.sort(key=lambda r: (-r["revenue_30d"], -abs(r["net_usd"])))

        from .risk_panel import risk_color, valuation_ready
        # ── Operational state from latest revenue snapshot ─────────────
        ops = {
            "active_accounts": scope_accounts(TradingAccount.objects.filter(status="Activo"), scope).count(),
            "open_positions":  exposure.open_position_count,
            "net_exposure":    float(exposure.net_notional),
            "net_color": risk_color(exposure.net_notional) if valuation_ready(exposure) else "warn",
            "gross_long":      float(exposure.long_notional),
            "gross_short":     float(exposure.short_notional),
        }

        context = dict(
            self.admin_site.each_context(request),
            title          = "Broker Analytics",
            account_scope=scope, account_scopes=ACCOUNT_SCOPES.items(), scope_label=ACCOUNT_SCOPES[scope],
            pricing_coverage_pct=float(exposure.pricing_coverage_pct),
            unpriced_position_count=exposure.unpriced_position_count,
            # KPI
            t_today        = t_today,
            t_yesterday    = t_yesterday,
            t_week         = t_week,
            t_month        = t_month,
            t_lifetime     = t_lifetime,
            growth_pct     = growth_pct,
            # Revenue breakdown
            by_type        = by_type,
            spread_pct     = spread_pct,
            commission_pct = commission_pct,
            t_spread_all   = t_spread_all,
            t_commission_all = t_commission_all,
            # Rankings
            top_symbols    = top_symbols,
            top_accounts   = top_accounts,
            sym_max        = top_symbols[0]["total"] if top_symbols else 1.0,
            acc_max        = top_accounts[0]["total"] if top_accounts else 1.0,
            # Trend
            daily          = daily,
            daily_max      = daily_max,
            # Equity curve
            equity_svg     = equity_svg,
            window         = window,
            curve_first    = curve_first,
            curve_last     = curve_last,
            curve_delta    = curve_delta,
            curve_pts_count = len(curve_pts),
            # Exposure × Revenue
            exp_rev        = exp_rev,
            # Ops
            ops            = ops,
            changelist_url = reverse("admin:simulator_brokerrevenuesnapshot_changelist"),
            revenue_url    = reverse("admin:brokerledger_revenue_dashboard"),
            exposure_url   = reverse("admin:broker_live_analytics"),
        )
        return render(request, "admin/broker_analytics_dashboard.html", context)


# ─────────────────────────────────────────────
# Challenge Control Panel
# ─────────────────────────────────────────────

_ENROLLMENT_STATUS_COLORS = {
    ChallengeEnrollment.ST_PHASE_1:   ("#0d2b45", "#29b6f6"),
    ChallengeEnrollment.ST_PHASE_2:   ("#1a2b0d", "#66bb6a"),
    ChallengeEnrollment.ST_FUNDED:    ("#1a2b0d", "#26a69a"),
    ChallengeEnrollment.ST_FAILED:    ("#4a0000", "#ef5350"),
    ChallengeEnrollment.ST_WITHDRAWN: ("#1a1a1a", "#888888"),
}


def _enroll_status_badge(status: str) -> str:
    bg, fg = _ENROLLMENT_STATUS_COLORS.get(status, ("#1a1a1a", "#888888"))
    return format_html(
        '<span style="background:{};color:{};padding:2px 8px;border-radius:3px;'
        'font-size:.7rem;font-weight:700;">{}</span>',
        bg, fg, status,
    )


def _account_link(account) -> str:
    if account is None:
        return "—"
    url = reverse("admin:simulator_tradingaccount_change", args=[account.pk])
    return format_html('<a href="{}">#{}  {}</a>', url, account.pk, account.phase or account.account_type)


@admin.action(description="Activate selected enrollments (create Phase 1 account)")
def activate_enrollments(modeladmin, request, queryset):
    ok = failed = 0
    for enrollment in queryset.select_related("product", "phase1_account"):
        try:
            challenge_engine.activate_challenge_enrollment(enrollment)
            ok += 1
        except Exception as exc:
            messages.error(request, f"Enrollment #{enrollment.pk}: {exc}")
            failed += 1
    if ok:
        messages.success(request, f"{ok} enrollment(s) activated.")
    if failed:
        messages.warning(request, f"{failed} enrollment(s) failed — see errors above.")


@admin.action(description="Evaluate selected enrollments now (auto-advance or fail)")
def evaluate_enrollments_now(modeladmin, request, queryset):
    counts = {challenge_engine.PASSED: 0, challenge_engine.FAILED: 0, challenge_engine.IN_PROGRESS: 0}
    for enrollment in queryset:
        try:
            result = challenge_engine.evaluate_enrollment_now(enrollment.pk)
            counts[result.status] += 1
        except Exception as exc:
            messages.error(request, f"Enrollment #{enrollment.pk}: {exc}")
    if counts[challenge_engine.PASSED]:
        messages.success(request, f"{counts[challenge_engine.PASSED]} enrollment(s) passed and advanced.")
    if counts[challenge_engine.FAILED]:
        messages.warning(request, f"{counts[challenge_engine.FAILED]} enrollment(s) failed.")
    if counts[challenge_engine.IN_PROGRESS]:
        messages.info(request, f"{counts[challenge_engine.IN_PROGRESS]} enrollment(s) still in progress.")


@admin.register(ChallengeProduct)
class ChallengeProductAdmin(admin.ModelAdmin):
    list_display  = ("name", "tier", "price_usd", "account_size", "phases_summary",
                      "profit_split_pct", "spread_markup_pips", "commission_per_lot",
                      "is_active", "created_at")
    list_filter   = ("is_active", "tier")
    search_fields = ("name",)
    readonly_fields = ("created_at",)

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    fieldsets = (
        (None, {
            "fields": ("name", "tier", "price_usd", "account_size", "profit_split_pct",
                       "max_lot_size", "max_open_positions", "is_active", "created_at"),
        }),
        ("Phase 1 Rules", {
            "fields": ("p1_profit_target_pct", "p1_max_drawdown_pct", "p1_max_daily_loss_pct",
                       "p1_min_trading_days", "p1_max_duration_days"),
        }),
        ("Phase 2 Rules", {
            "fields": ("p2_profit_target_pct", "p2_max_drawdown_pct", "p2_max_daily_loss_pct",
                       "p2_min_trading_days", "p2_max_duration_days"),
        }),
        ("Commercial Pricing (SPREAD-04)", {
            "fields": ("spread_markup_pips", "commission_per_lot", "commission_pct",
                       "min_spread_pips", "max_spread_pips"),
            "description": (
                "Applied to every TradingAccount created from this product "
                "(Phase 1, Phase 2, and Funded) — frozen at creation time, "
                "editing this afterward never retroactively changes existing "
                "accounts. min/max_spread_pips optionally override the "
                "symbol's own BrokerSpreadConfig floor/ceiling; leave blank "
                "to use the symbol's default."
            ),
        }),
    )

    @admin.display(description="Phases")
    def phases_summary(self, obj):
        return format_html(
            "P1: {}% / P2: {}%",
            obj.p1_profit_target_pct,
            obj.p2_profit_target_pct,
        )


@admin.register(AccountProduct)
class AccountProductAdmin(admin.ModelAdmin):
    """SPREAD-04 — previously not registered at all; AccountProduct rows
    could only be created/edited via seed_account_products.py or direct DB
    access. Registered here so commercial pricing (typical_spread_pips/
    commission_per_lot/commission_pct, already existing fields) is
    admin-editable like ChallengeProduct's."""

    list_display  = ("name", "code", "product_type", "family", "typical_spread_pips",
                      "commission_per_lot", "commission_pct", "is_active", "is_popular", "created_at")
    list_filter   = ("family", "product_type", "is_active", "is_popular")
    search_fields = ("name", "code")
    readonly_fields = ("created_at",)

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    fieldsets = (
        (None, {
            "fields": ("name", "code", "product_type", "family", "platform_label",
                       "description", "is_active", "created_at"),
        }),
        ("Economics", {
            "fields": ("min_deposit", "default_balance", "max_leverage",
                       "typical_spread_pips", "commission_per_lot", "commission_pct",
                       "spread_markup"),
            "description": (
                "Applied to every TradingAccount created from this product — "
                "frozen at creation time (see simulator/commercial_pricing.py); "
                "editing this afterward never retroactively changes existing "
                "accounts."
            ),
        }),
        ("Risk Parameters", {
            "fields": ("allowed_symbols", "max_lot_size", "margin_call_level", "stopout_level",
                       "max_margin_per_trade_pct", "max_total_margin_pct"),
            "description": (
                "max_margin_per_trade_pct / max_total_margin_pct (O.6c-1e): frozen at "
                "account creation, same as the other Risk Parameters above — editing "
                "these afterward never retroactively changes existing accounts. "
                "Defaults (10.00 / 50.00) match the platform's historical global caps."
            ),
        }),
        ("Display", {
            "fields": ("features", "is_popular", "sort_order"),
        }),
    )


@admin.register(ChallengeEnrollment)
class ChallengeEnrollmentAdmin(admin.ModelAdmin):
    # BBOOK-CLOSE-01 FASE B.1 — enrollment_source is visible (list_display,
    # list_filter, and the Status fieldset below) but NEVER editable via
    # admin, on either the Add or Change form — it joins readonly_fields
    # exactly like status already does, the established pattern in this
    # same admin class. This is a deliberate anti-bypass measure: exposing
    # it as an editable field would let a staff member relabel an existing
    # WALLET/DEPOSIT/EXTERNAL enrollment as ADMIN_GRANT to exempt it from
    # uniq_active_enrollment_per_user_product, then create a second real
    # purchase for the same user+product — silently defeating the Path B
    # race fix through the admin UI instead of a code path. A readonly
    # field is never bound to the ModelForm, so no POST payload (crafted
    # or not) can change it; new admin-issued rows still get
    # enrollment_source='ADMIN_GRANT' automatically, from the model
    # field's own default — the admin form never needs to set it.
    list_display  = ("__str__", "user", "product", "status_badge", "enrollment_source",
                     "phase1_link", "phase2_link", "funded_link", "enrolled_at")
    list_filter   = ("status", "enrollment_source", "product__tier")
    search_fields = ("user__username", "user__email", "product__name")
    readonly_fields = ("enrolled_at", "phase1_passed_at", "phase2_passed_at", "funded_at",
                       "status", "enrollment_source", "failed_at_phase", "failure_reason")
    actions = [activate_enrollments, evaluate_enrollments_now]

    fieldsets = (
        (None, {
            "fields": ("user", "product", "deposit"),
        }),
        ("Accounts", {
            "fields": ("phase1_account", "phase2_account", "funded_account"),
        }),
        ("Status", {
            "fields": ("status", "enrollment_source", "failed_at_phase", "failure_reason"),
        }),
        ("Timeline", {
            "fields": ("enrolled_at", "phase1_passed_at", "phase2_passed_at", "funded_at"),
        }),
    )

    @admin.display(description="Status")
    def status_badge(self, obj):
        return _enroll_status_badge(obj.status)

    @admin.display(description="Phase 1")
    def phase1_link(self, obj):
        return _account_link(obj.phase1_account)

    @admin.display(description="Phase 2")
    def phase2_link(self, obj):
        return _account_link(obj.phase2_account)

    @admin.display(description="Funded")
    def funded_link(self, obj):
        return _account_link(obj.funded_account)


@admin.register(FundedConfig)
class FundedConfigAdmin(admin.ModelAdmin):
    list_display  = ("enrollment", "funded_account_link", "funded_type",
                     "profit_split_pct", "min_payout_usd", "payout_cycle_days",
                     "min_trading_days", "is_active", "created_at")
    list_filter   = ("funded_type", "is_active")
    readonly_fields = ("enrollment", "funded_type", "profit_split_pct", "min_payout_usd",
                       "min_trading_days", "payout_cycle_days", "max_monthly_drawdown_pct",
                       "is_active", "created_at")

    @admin.display(description="Funded Account")
    def funded_account_link(self, obj):
        account = obj.enrollment.funded_account if obj.enrollment_id else None
        return _account_link(account)


# ─────────────────────────────────────────────
# KYC
# ─────────────────────────────────────────────

from . import swap_admin  # noqa: F401
from . import aml_admin  # noqa: F401
from . import residence_admin  # noqa: F401  Register the separate residence review.


from .identity_admin import KYCProfileAdmin  # noqa: E402,F401


# ─────────────────────────────────────────────
# Support Tickets
# ─────────────────────────────────────────────

@admin.action(description="📬 Marcar como En revisión (pending)")
def mark_pending(modeladmin, request, queryset):
    updated = queryset.update(status=SupportTicket.STATUS_PENDING)
    modeladmin.message_user(request, f"{updated} ticket(s) marcado(s) como En revisión.")


@admin.action(description="✅ Marcar como Resuelto")
def mark_resolved(modeladmin, request, queryset):
    from django.utils import timezone as _tz
    updated = queryset.update(
        status=SupportTicket.STATUS_RESOLVED,
        resolved_at=_tz.now(),
    )
    modeladmin.message_user(request, f"{updated} ticket(s) marcado(s) como Resuelto.")


@admin.action(description="🔒 Marcar como Cerrado")
def mark_closed(modeladmin, request, queryset):
    updated = queryset.update(status=SupportTicket.STATUS_CLOSED)
    modeladmin.message_user(request, f"{updated} ticket(s) marcado(s) como Cerrado.")


# ─────────────────────────────────────────────
# Compliance Center — O.2f-1
#
# Read-only observation surface only, mirroring the Treasury Audit &
# Reconciliation block (O.2e-1). No path here creates, edits or deletes
# an EmailVerification / TermsAcceptance / TOTPDevice row, and nothing
# here touches broker_audit.py / audit.py / two_factor.py /
# email_verification.py or any gate (_is_email_verified,
# _has_accepted_terms, the 2FA/KYC withdrawal gates) — those stay exactly
# as they are, in views.py.
#
# TOTPDevice.secret is deliberately absent from `fields` itself (not just
# `readonly_fields`) — Django never renders a field that isn't listed,
# so it cannot appear on the change form under any circumstance, not
# even as a masked/read-only value.
#
# KYCProfile is untouched in this block — still registered exactly as
# it was, still in CORE OPERATIONS. Its approve_kyc/reject_kyc actions
# are not modified.
# ─────────────────────────────────────────────

@admin.register(EmailVerification)
class EmailVerificationAdmin(admin.ModelAdmin):
    list_display   = ("user", "verified", "verified_at")
    list_filter    = ("verified",)
    search_fields  = ("user__username", "user__email")
    fields         = ("user", "verified", "verified_at")
    readonly_fields = fields
    ordering       = ("-verified_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(TermsAcceptance)
class TermsAcceptanceAdmin(admin.ModelAdmin):
    list_display   = ("user", "terms_version", "risk_disclaimer_version", "accepted_at", "ip_address")
    list_filter    = ("terms_version", "risk_disclaimer_version", "accepted_at")
    search_fields  = ("user__username", "user__email", "ip_address")
    fields         = (
        "user", "terms_version", "risk_disclaimer_version",
        "accepted_at", "ip_address", "user_agent",
    )
    readonly_fields = fields
    ordering       = ("-accepted_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(TOTPDevice)
class TOTPDeviceAdmin(admin.ModelAdmin):
    # "secret" is intentionally excluded from `fields` — see module note above.
    list_display   = ("user", "confirmed", "created_at", "confirmed_at")
    list_filter    = ("confirmed",)
    search_fields  = ("user__username", "user__email")
    fields         = ("user", "confirmed", "created_at", "confirmed_at")
    readonly_fields = fields
    ordering       = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SupportTicket)
class SupportTicketAdmin(admin.ModelAdmin):

    _STATUS_COLORS = {
        SupportTicket.STATUS_OPEN:     ("#0a1a2a", "#7986cb"),
        SupportTicket.STATUS_PENDING:  ("#2a1a00", "#f1c40f"),
        SupportTicket.STATUS_RESOLVED: ("#0a2a1a", "#27ae60"),
        SupportTicket.STATUS_CLOSED:   ("#1a1a1a", "#888888"),
    }
    _PRIORITY_COLORS = {
        SupportTicket.PRIORITY_LOW:    ("#1a1a1a", "#888888"),
        SupportTicket.PRIORITY_NORMAL: ("#0a1a2a", "#7986cb"),
        SupportTicket.PRIORITY_HIGH:   ("#2a1500", "#e67e22"),
        SupportTicket.PRIORITY_URGENT: ("#2a0000", "#e74c3c"),
    }

    @admin.display(description="Status")
    def status_badge(self, obj):
        bg, fg = self._STATUS_COLORS.get(obj.status, ("#1a1a1a", "#aaa"))
        return _badge(obj.get_status_display(), bg, fg)

    @admin.display(description="Priority")
    def priority_badge(self, obj):
        bg, fg = self._PRIORITY_COLORS.get(obj.priority, ("#1a1a1a", "#aaa"))
        return _badge(obj.get_priority_display(), bg, fg)

    @admin.display(description="User")
    def user_col(self, obj):
        return format_html(
            '<strong>{}</strong><br><small style="color:#888">{}</small>',
            obj.user.username, obj.user.email,
        )

    list_display   = ("id", "user_col", "category", "subject", "status_badge", "priority_badge", "created_at", "updated_at")
    list_filter    = ("status", "priority", "category")
    search_fields  = ("user__email", "user__username", "subject", "message")
    ordering       = ("-created_at",)
    date_hierarchy = "created_at"
    actions        = [mark_pending, mark_resolved, mark_closed]

    readonly_fields = ("user", "category", "subject", "message", "created_at", "updated_at", "resolved_at")

    fieldsets = (
        ("Ticket", {
            "fields": ("user", "category", "subject", "message"),
        }),
        ("Estado", {
            "fields": ("status", "priority", "admin_note", "resolved_at"),
        }),
        ("Fechas", {
            "fields": ("created_at", "updated_at"),
            "classes": ("collapse",),
        }),
    )


# ─────────────────────────────────────────────
# Funded payout — H.2/H.3 admin actions
# (logic lives in simulator/funded_payouts.py)
# ─────────────────────────────────────────────

@admin.register(FundedPayoutRequest)
class FundedPayoutRequestAdmin(admin.ModelAdmin):
    list_display = (
        "id", "user", "funded_type", "status_badge", "trader_cut",
        "cycle_profit", "created_at", "reviewed_by",
    )
    list_filter   = ("status", "funded_type")
    search_fields = ("user__username", "user__email")
    ordering      = ("-created_at",)
    date_hierarchy = "created_at"
    readonly_fields = (
        "enrollment", "funded_account", "funded_config", "user",
        "cycle_profit", "trader_cut", "broker_cut", "profit_split_pct",
        "balance_snapshot", "initial_balance_snapshot", "funded_type",
        "ledger_entry", "wallet_credit_tx", "withdrawal_request",
        "cycle_reset_at", "reviewed_by", "reviewed_at",
        "created_at", "updated_at",
    )
    actions = ["admin_approve_sim_payout", "admin_approve_internal_payout"]

    _STATUS_COLORS_FPR = {
        "pending":    ("#2a1a00", "#ffa726"),
        "approved":   ("#0a2a1a", "#26a69a"),
        "processing": ("#0a1a2a", "#29b6f6"),
        "completed":  ("#0a2a0a", "#66bb6a"),
        "rejected":   ("#2a0000", "#ef5350"),
        "failed":     ("#2a0000", "#e74c3c"),
        "cancelled":  ("#1a1a1a", "#888888"),
    }

    @admin.display(description="Status")
    def status_badge(self, obj):
        bg, fg = self._STATUS_COLORS_FPR.get(obj.status, ("#1a1a1a", "#aaa"))
        return _badge(obj.get_status_display(), bg, fg)

    @admin.action(description="Approve FUNDED_SIM payout (H.2)")
    @superuser_required_action
    def admin_approve_sim_payout(self, request, queryset):
        ok = err = 0
        for fpr in queryset:
            try:
                approve_sim_payout(fpr, request.user)
                ok += 1
            except FundedPayoutAlreadyProcessed as exc:
                self.message_user(request, str(exc), messages.WARNING)
                err += 1
            except InsufficientFundedBalance as exc:
                self.message_user(request, str(exc), messages.ERROR)
                err += 1
            except ValueError as exc:
                self.message_user(request, str(exc), messages.ERROR)
                err += 1
        if ok:
            self.message_user(
                request,
                f"{ok} FUNDED_SIM payout(s) approved successfully.",
                messages.SUCCESS,
            )

    @admin.action(description="Approve FUNDED_INTERNAL payout + submit to NowPayments (H.3)")
    @superuser_required_action
    def admin_approve_internal_payout(self, request, queryset):
        from django.urls import reverse as _rev
        ok = err = 0
        callback_url = request.build_absolute_uri(
            _rev("simulator:withdraw_payout_callback")
        )
        for fpr in queryset:
            try:
                approve_internal_payout(fpr, request.user, callback_url)
                ok += 1
            except FundedPayoutAlreadyProcessed as exc:
                self.message_user(request, str(exc), messages.WARNING)
                err += 1
            except InsufficientFundedBalance as exc:
                self.message_user(request, str(exc), messages.ERROR)
                err += 1
            except ValueError as exc:
                self.message_user(request, str(exc), messages.ERROR)
                err += 1
            except Exception as exc:
                self.message_user(
                    request,
                    f"NowPayments error on FPR #{fpr.pk}: {exc}",
                    messages.ERROR,
                )
                err += 1
        if ok:
            self.message_user(
                request,
                f"{ok} FUNDED_INTERNAL payout(s) approved and submitted to NowPayments.",
                messages.SUCCESS,
            )


# ─────────────────────────────────────────────
# Branding
# ─────────────────────────────────────────────

admin.site.site_header = "Money Broker — Risk Desk"
admin.site.site_title = "Money Broker"
admin.site.index_title = "Risk & Dealing Administration"


# ─────────────────────────────────────────────────────────────────────────────
# O.4b-2 — Treasury Permission Assignment Hardening (closes CRIT-2)
#
# TreasuryHardenedUserAdmin replaces Django's stock UserAdmin with one
# additional, independent restriction: the four Treasury permissions
# (can_submit/review/execute/recover_treasury_*) and is_superuser can
# only be granted/revoked by a superuser, and even a superuser cannot
# change either of those two things on THEIR OWN account through this
# form (self-grant prevention, O.4b Fase 0 decision 4). Every other
# field — including every non-Treasury permission — keeps its normal
# Django behavior for whoever already has auth.change_user, unchanged.
#
# Both protections are server-side, not cosmetic: user_permissions is
# restricted via formfield_for_manytomany()'s queryset (Django's
# ModelMultipleChoiceField.clean() rejects any submitted Treasury
# permission id that isn't in that queryset — a raw POST injection
# fails validation, not just a hidden checkbox), and is_superuser is
# marked disabled=True on the form for non-superusers (Django's
# ModelForm ignores submitted values for a disabled field and keeps
# the instance's current value — this is enforced in form.clean(), not
# in a template).
# ─────────────────────────────────────────────────────────────────────────────

from .treasury_permissions import (
    TREASURY_PERMISSION_CODENAMES,
    held_treasury_codenames as _held_treasury_codenames,
    record_concentration_blocked as _record_concentration_blocked,
    treasury_permission_queryset as _treasury_permission_queryset,
    would_be_concentrated as _would_be_concentrated,
)


def _audit_admin_treasury_permission_change(*, action, actor, target, permission,
                                             force_used: bool = False):
    """
    O.4b-2 — writes exactly one AuditLog row + one BrokerAuditEvent for a
    REAL grant or revoke performed through TreasuryHardenedUserAdmin.
    Reuses the exact event constants introduced in O.4b-1
    (EV_TREASURY_PERMISSION_GRANTED/REVOKED) — via="django_admin" is the
    only thing that distinguishes this call site from the management-
    command one. Never raises: an audit failure here must not surface as
    a form-save failure, since the permission mutation has already
    committed by the time this runs (called from save_related(), after
    super().save_related() has returned).

    action: "granted" | "revoked".

    O.4b-3 — also records the resulting Treasury permission combination
    and whether it is concentrated, and the current value of
    TREASURY_ROLE_CONCENTRATION_BLOCKING. force_used is always False
    here — TreasuryHardenedUserAdmin has no override mechanism (O.4b-3
    Fase 0: acceptable for this block that --force exists only in the
    management command; Django Admin always blocks when the flag is on)
    — the parameter exists only so this function's signature mirrors
    the CLI one and so a future admin-side override, if ever built,
    doesn't need a second audit writer.
    """
    from django.conf import settings

    from simulator.management.commands.assign_treasury_role import TREASURY_ROLE_CODENAMES

    role = next(
        (r for r, codename in TREASURY_ROLE_CODENAMES.items() if codename == permission.codename),
        permission.codename,
    )
    resulting_codenames = _held_treasury_codenames(target)
    resulting_count = len(resulting_codenames)

    detail = {
        "target_user_id": target.pk,
        "target_username": target.username,
        "role": role,
        "codename": permission.codename,
        "granted_by": actor.pk,
        "via": "django_admin",
        "is_self_grant": target.pk == actor.pk,
        "resulting_treasury_permission_count": resulting_count,
        "treasury_permissions": list(resulting_codenames),
        "concentration_detected": resulting_count > 1,
        "blocking_enabled": getattr(settings, "TREASURY_ROLE_CONCENTRATION_BLOCKING", False),
        "force_used": force_used,
        "actor": actor.pk,
        "outcome": action,
    }
    event_type = (
        "treasury.permission_granted" if action == "granted" else "treasury.permission_revoked"
    )

    try:
        from .models import AuditLog
        AuditLog.objects.create(
            event_type=event_type,
            action=f"Treasury permission '{permission.codename}' ({role}) {action} for user "
                   f"'{target.username}' via Django Admin (actor: {actor.username})",
            user=actor,
            detail=detail,
        )
    except Exception:
        pass

    from . import broker_audit as _audit
    _audit.record_admin_event(
        event_type=event_type,
        severity=_audit.Severity.WARNING,
        description=f"Treasury permission '{permission.codename}' ({role}) {action} for user "
                    f"#{target.pk} via Django Admin (actor: #{actor.pk})",
        actor_id=actor.pk,
        source_module="simulator.admin.TreasuryHardenedUserAdmin",
        metadata=detail,
    )


from django.contrib.auth.admin import UserAdmin as _DjangoUserAdmin


# ─────────────────────────────────────────────────────────────────────────────
# MONEY-INTEGRITY-FIX-02 — Owner Root / Ops Admin / Owner financial control
#
# The four models below are never created, changed, or deleted through
# Django Admin — has_add/change/delete_permission all return False,
# unconditionally, for every user including superusers. Same append-only-
# via-admin discipline already established for BrokerAuditEvent/
# WalletTransaction elsewhere in this file. OwnerRoot/OpsAdminProfile are
# only ever written by a deliberate one-off shell action (OwnerRoot) or by
# owner_actions.replace_ops_admin() (OpsAdminProfile); ManualBalance
# Adjustment/OwnerWalletAdjustment are only ever written by
# owner_actions.owner_trading_account_adjustment()/owner_wallet_
# adjustment(). All four are registered here purely for read/audit
# visibility in the admin.
# ─────────────────────────────────────────────────────────────────────────────

@admin.register(OwnerRoot)
class OwnerRootAdmin(admin.ModelAdmin):
    list_display = ("user", "established_at", "established_by")
    readonly_fields = [f.name for f in OwnerRoot._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(OpsAdminProfile)
class OpsAdminProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "assigned_by", "assigned_at")
    readonly_fields = [f.name for f in OpsAdminProfile._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ManualBalanceAdjustment)
class ManualBalanceAdjustmentAdmin(admin.ModelAdmin):
    list_display = ("reference", "trading_account", "amount", "actor", "created_at")
    search_fields = ("reference", "trading_account__id", "actor__username", "idempotency_key")
    ordering = ("-created_at",)
    readonly_fields = [f.name for f in ManualBalanceAdjustment._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(OwnerWalletAdjustment)
class OwnerWalletAdjustmentAdmin(admin.ModelAdmin):
    list_display = ("reference", "wallet", "amount", "actor", "created_at")
    search_fields = ("reference", "wallet__id", "actor__username", "idempotency_key")
    ordering = ("-created_at",)
    readonly_fields = [f.name for f in OwnerWalletAdjustment._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BrokerEconomicAdjustment)
class BrokerEconomicAdjustmentAdmin(admin.ModelAdmin):
    """
    BROKER-ECONOMICS-02B — sealed/read-only, matching the exact precedent
    of BrokerLedgerAdmin/ManualBalanceAdjustmentAdmin/
    OwnerWalletAdjustmentAdmin: staff can browse/audit every adjustment
    here, but the admin UI itself is not, and must never become, a way to
    create, edit, or delete one. The only sanctioned writer is
    simulator.broker_economic_adjustment.create_broker_economic_adjustment().
    """
    list_display = ("reference", "amount", "source_account", "symbol", "actor", "reverses", "created_at")
    list_filter = ("created_at",)
    search_fields = ("reference", "source_account__id", "actor__username", "idempotency_key")
    ordering = ("-created_at",)
    readonly_fields = [f.name for f in BrokerEconomicAdjustment._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class TreasuryHardenedUserAdmin(_DjangoUserAdmin):
    """
    Subclasses Django's own auth.UserAdmin directly — every existing
    field/fieldset/behavior (add form, password change view,
    filter_horizontal, list_display, etc.) stays 100% intact except for
    the three overrides below.
    """

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj and change and self.has_view_or_change_permission(request, obj):
            from .onboarding import customer_card
            context["mb_customer"] = customer_card(self.admin_site, request, obj)
        return super().render_change_form(request, context, add, change, form_url, obj)

    change_form_template = "admin/customer_record.html"

    def get_form(self, request, obj=None, **kwargs):
        # Stash the target user on the request so formfield_for_
        # manytomany() below (which Django calls with `request` only,
        # never `obj`) can tell whether this is a self-edit. Read, not
        # persisted anywhere — a plain request-scoped attribute, gone
        # once the response is built.
        request._o4b2_target_user = obj
        form = super().get_form(request, obj, **kwargs)
        if not request.user.is_superuser and "is_superuser" in form.base_fields:
            # Server-side: Django's ModelForm ignores POSTed values for
            # a disabled field and keeps the instance's current value —
            # enforced in BoundField/Form.clean(), not a template
            # attribute. Applies identically whether the non-superuser
            # is editing themselves or anyone else (O.4b-2 requirement 5).
            form.base_fields["is_superuser"].disabled = True

        # MONEY-INTEGRITY-FIX-02 — extends the O.4b-2 hardening above,
        # same server-side discipline (disabled fields, never a template
        # trick). Two additions, both keyed off is_owner_root() — never
        # is_superuser, since a non-Owner superuser must not be treated
        # as equivalent to Owner for either of these:
        from .permission_levels import is_owner_root

        actor_is_owner = is_owner_root(request.user)
        if _staff.enforced():
            self_edit = obj is not None and obj.pk == request.user.pk
            if self_edit or not request.user.is_superuser:
                for field in ("groups", "is_superuser"):
                    if field in form.base_fields:
                        form.base_fields[field].disabled = True
            if self_edit:
                if "user_permissions" in form.base_fields:
                    from django.contrib.auth.models import Permission
                    form.base_fields["user_permissions"].queryset = Permission.objects.filter(user=obj)
                for field in ("user_permissions", "is_active", "is_staff"):
                    if field in form.base_fields:
                        form.base_fields[field].disabled = True
            if not self_edit and not request.user.is_superuser and "user_permissions" in form.base_fields:
                # The existing Ops delegation covers only the support marker.
                from .permission_levels import is_ops_admin
                rights = form.base_fields["user_permissions"]
                if is_ops_admin(request.user):
                    rights.queryset = rights.queryset.filter(
                        content_type__app_label="simulator", content_type__model="supportticket",
                        codename="is_customer_support")
                else:
                    rights.queryset = rights.queryset.filter(user=obj) if obj and obj.pk else rights.queryset.none()

        if not actor_is_owner and "is_staff" in form.base_fields:
            # is_staff can only be granted/revoked by Owner Root — no
            # inferior (Ops, Support, or a bare superuser who isn't
            # Owner) can toggle it on anyone, including themselves.
            form.base_fields["is_staff"].disabled = True

        if obj is not None and not actor_is_owner:
            from .models import OwnerRoot

            if OwnerRoot.objects.filter(user_id=obj.pk).exists():
                # The target IS the Owner Root user. Nobody but Owner
                # Root themselves may change ANY field on this account —
                # full-form lock, not just is_staff/is_superuser/
                # permissions. Same disabled-field mechanism, applied to
                # every field Django put in this form.
                for field in form.base_fields.values():
                    field.disabled = True
        if (_staff.enforced() and obj is not None and obj.pk != request.user.pk
                and request.user.is_superuser and "user_permissions" in form.base_fields):
            # Report the conflict before saving fields or changing any relation.
            # Keep the m2m guard as the last check for concurrent edits.
            class SegregatedUserForm(form):
                def clean(self):
                    data = super().clean()
                    selected = data.get("user_permissions")
                    if selected is None:
                        return data
                    sensitive = _staff.sensitive_permissions()
                    chosen = set(selected.filter(pk__in=sensitive).values_list("codename", flat=True))
                    groups = data.get("groups")
                    if groups is not None:
                        chosen.update(sensitive.filter(group__in=groups).values_list("codename", flat=True))
                    current = _staff.financial_roles(obj.pk)
                    additions = chosen - current
                    if additions and len(current | chosen) > 1:
                        for code in sorted(additions):
                            _record_concentration_blocked(
                                actor_id=request.user.pk, target=obj, codename=code,
                                current_codenames=tuple(sorted(current)), via="django_admin",
                            )
                        self.add_error(None, "No se guardaron cambios. Solo se permite una función financiera por persona, incluidos los grupos. Revise primero la función anterior.")
                    return data

            return SegregatedUserForm
        return form

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        field = super().formfield_for_manytomany(db_field, request, **kwargs)
        if db_field.name == "user_permissions" and field is not None:
            target = getattr(request, "_o4b2_target_user", None)
            is_self_edit = target is not None and target.pk == request.user.pk
            if not request.user.is_superuser or is_self_edit:
                # Excluded from the queryset entirely — not hidden by
                # CSS/JS. A raw POST containing one of these permission
                # ids fails ModelMultipleChoiceField.clean() (the id is
                # not a member of this restricted queryset), so the
                # whole field is rejected as invalid rather than
                # silently accepted.
                field.queryset = field.queryset.exclude(
                    pk__in=_treasury_permission_queryset().values_list("pk", flat=True),
                )

            # MONEY-INTEGRITY-FIX-02 — permission-level hierarchy: only
            # OWNER or OPS may grant/revoke "is_customer_support" — a
            # below-OPS actor (or nobody, if they lack change_user
            # entirely) never sees it as an option. This queryset
            # exclusion is paired with the preservation logic in
            # save_related() below (MONEY-INTEGRITY-FIX-02 hardening
            # patch), which restores an existing grant a restricted actor
            # would otherwise drop as a side effect of saving any other
            # field.
            from .permission_levels import is_ops_admin

            if not is_ops_admin(request.user):
                from django.contrib.auth.models import Permission

                support_perm = Permission.objects.filter(
                    content_type__app_label="simulator", codename="is_customer_support",
                ).values_list("pk", flat=True)
                field.queryset = field.queryset.exclude(pk__in=support_perm)
        return field

    def save_related(self, request, form, formsets, change):
        target = form.instance
        treasury_pks = set(_treasury_permission_queryset().values_list("pk", flat=True))

        before_ids = (
            set(target.user_permissions.filter(pk__in=treasury_pks).values_list("pk", flat=True))
            if change else set()
        )

        # MONEY-INTEGRITY-FIX-02 hardening patch — same before/after
        # preservation pattern as the Treasury permissions below, applied
        # to "is_customer_support". formfield_for_manytomany() above
        # already keeps this permission out of a restricted actor's
        # submittable queryset, so it can only ever be DROPPED (never
        # granted) as a side effect of super().save_related()'s .set()
        # call — capture whether the target held it before, and restore
        # it after if the actor isn't authorized to change it.
        from .permission_levels import is_ops_admin
        from django.contrib.auth.models import Permission

        support_perm_id = Permission.objects.filter(
            content_type__app_label="simulator", codename="is_customer_support",
        ).values_list("pk", flat=True).first()
        had_support_before = bool(
            change and support_perm_id is not None
            and target.user_permissions.filter(pk=support_perm_id).exists()
        )

        if change and _staff.enforced() and (
                not request.user.is_superuser or target.pk == request.user.pk):
            # Preserve all hidden values without removing and re-adding unrelated grants.
            form.cleaned_data.pop("groups", None)
            selected = form.cleaned_data.pop("user_permissions", None)
            if (selected is not None and target.pk != request.user.pk
                    and is_ops_admin(request.user) and support_perm_id is not None):
                if any(p.pk == support_perm_id for p in selected):
                    target.user_permissions.add(support_perm_id)
                elif had_support_before:
                    target.user_permissions.remove(support_perm_id)
        super().save_related(request, form, formsets, change)

        if had_support_before and not is_ops_admin(request.user):
            if not target.user_permissions.filter(pk=support_perm_id).exists():
                target.user_permissions.add(support_perm_id)

        is_self_edit = change and target.pk == request.user.pk
        restricted = (not request.user.is_superuser) or is_self_edit

        if restricted:
            # This actor/target combination never had the four Treasury
            # permissions in the form's queryset at all (see
            # formfield_for_manytomany above), so save_m2m() above can
            # only have DROPPED any pre-existing ones (a `.set()` call
            # replaces the whole relation with what was submitted) —
            # never added new ones. Restore the exact pre-save state:
            # no grant, no revoke is possible through this path,
            # regardless of what was submitted.
            if before_ids:
                target.user_permissions.add(*before_ids)
            return

        # Unrestricted path: a superuser editing someone else. Treasury
        # permissions WERE in the form's queryset and may have
        # genuinely changed — diff before/after and audit exactly what
        # changed, once per permission (O.4b-2 requirement 7).
        by_pk = {p.pk: p for p in _treasury_permission_queryset()}
        after_ids = set(
            target.user_permissions.filter(pk__in=treasury_pks).values_list("pk", flat=True),
        )
        added_pks = after_ids - before_ids
        removed_pks = before_ids - after_ids

        # O.4b-3 — Treasury Role Concentration Guard. super().save_
        # related() above has already persisted whatever was submitted
        # (Django's normal .set() semantics) — if blocking is enabled
        # and the resulting combination would be concentrated because
        # of a genuinely NEW addition, revert exactly the newly-added
        # permissions here (never an already-held one, never a revoke),
        # so the persisted end state matches what the CLI achieves by
        # never calling .add() in the first place. No admin-side
        # override exists (O.4b-3 Fase 0: acceptable for this block) —
        # this always blocks when the flag is on, unconditionally.
        from django.conf import settings

        blocking_enabled = _staff.enforced() or getattr(settings, "TREASURY_ROLE_CONCENTRATION_BLOCKING", False)
        if added_pks and blocking_enabled:
            before_codenames = {by_pk[pk].codename for pk in before_ids}
            added_codenames = {by_pk[pk].codename for pk in added_pks}
            if len(before_codenames | added_codenames) > 1:
                target.user_permissions.remove(*added_pks)
                for codename in sorted(added_codenames):
                    _record_concentration_blocked(
                        actor_id=request.user.pk, target=target, codename=codename,
                        current_codenames=tuple(sorted(before_codenames)), via="django_admin",
                    )
                self.message_user(
                    request,
                    "⚠ Treasury role concentration blocked — granting "
                    f"{', '.join(sorted(added_codenames))} to '{target.username}' would "
                    f"result in {len(before_codenames | added_codenames)} Treasury "
                    "permissions. No Treasury permission changes were applied for this user.",
                    level=messages.WARNING,
                )
                added_pks = set()  # nothing net added — do not audit these as granted

        if not added_pks and not removed_pks:
            return  # no-op (or fully blocked above) — nothing further to audit

        for pk in added_pks:
            _audit_admin_treasury_permission_change(
                action="granted", actor=request.user, target=target, permission=by_pk[pk],
            )
        for pk in removed_pks:
            _audit_admin_treasury_permission_change(
                action="revoked", actor=request.user, target=target, permission=by_pk[pk],
            )


# ─────────────────────────────────────────────────────────────────────────────
# Admin sidebar reorganization — ADMIN_UI.1
# Groups all simulator models into named sections without touching registrations,
# URLs, migrations or any business logic.  Fully reversible: delete this block
# and admin.site.__class__ = MoneyBrokerAdminSite to undo.
# ─────────────────────────────────────────────────────────────────────────────

class MoneyBrokerAdminSite(admin.AdminSite):
    """
    Override get_app_list to reorganize the sidebar into logical sections.
    All models remain registered on admin.site — only the visual grouping changes.
    """

    index_template = "admin/corporate_home.html"

    def each_context(self, request):
        from .corporate_nav import corporate_modules

        context = super().each_context(request)
        links = corporate_modules(request)
        if links:
            context["corporate_links"] = links
            context["available_apps"] = [{
                "name": "Dirección Corporativa",
                "app_label": "mb_corporate",
                "app_url": reverse("admin:index") + "#direccion-corporativa",
                "has_module_perms": True,
                "models": links,
            }, *context["available_apps"]]
        return context

    def get_urls(self):
        from .ops_history import admin_history
        from .ddos import center as ddos_center
        from .recovery_center import center as recovery_center
        from . import load_center, security_review, watch_center
        from .disaster import save as save_disaster_targets
        return [
            path("centro-24-7/", self.admin_view(watch_center.center), name="money_watch_center"),
            path("centro-24-7/gestion/", self.admin_view(watch_center.manage), name="money_watch_manage"),
            path("auditoria-seguridad/", self.admin_view(security_review.center), name="money_security_review"),
            path("auditoria-seguridad/evidencia.csv", self.admin_view(security_review.export), name="money_security_evidence"),
            path("carga/", self.admin_view(load_center.center), name="money_capacity_center"),
            path("carga/objetivos/", self.admin_view(load_center.save), name="money_capacity_targets"),
            path("carga/mediciones.csv", self.admin_view(load_center.export), name="money_capacity_csv"),
            path("respaldos/objetivos/", self.admin_view(save_disaster_targets), name="money_disaster_targets"),
            path("respaldos/", self.admin_view(recovery_center), name="money_recovery_center"),
            path("proteccion-ddos/", self.admin_view(ddos_center), name="money_ddos_center"),
            path("ops/history/<slug:key>/<slug:state>/",
                 self.admin_view(admin_history), name="ops_history"),
        ] + super().get_urls()

    _SECTIONS = [
        ("CORE OPERATIONS", "core_ops", [
            "kycprofile",
            "residenceproof",
            "supportticket",
            "auditlog",
        ]),
        ("COMPLIANCE", "compliance", [
            "duediligence", "compliancealert", "fraudcase", "countryrule",
            "emailverification",
            "termsacceptance",
            "totpdevice",
        ]),
        ("TRADING ENGINE", "trading_eng", [
            "tradingaccount",
            "trade",
            "position",
            "riskrule",
            "tradingviolation",
            "drawdownsnapshot",
            "traderscore",
        ]),
        ("FUNDING PROGRAMS", "funding", [
            "challengeproduct",
            "challengeenrollment",
            "fundedconfig",
            "fundedpayoutrequest",
            "accountproduct",
        ]),
        ("PAYMENTS & LEDGER", "payments", [
            "deposit",
            "withdrawalrequest",
            "ledgerentry",
            "purchase",
            "bonus",
        ]),
        ("BROKER OPERATIONS", "broker_ops", [
            "copysource",
            "routingdecision",
            "liquidityprovider",
            "liquiditydecision",
            "liquidityledger",
            "dealingdeskdecision",
            "brokerauditevent",
            "brokerspreadconfig",
            "swaprule",
            "instrument",
        ]),
        ("TREASURY", "treasury", [
            "wallet",
            "wallettransaction",
            "internaltransfer",
            "treasuryoperationrequest",  # O.2g-1b — was falling into UNCATEGORIZED
        ]),
        ("BROKER BUSINESS", "broker_biz", [
            "brokerledger",
            "brokersnapshot",
            "brokerrevenuesnapshot",
            "brokerdocument",
        ]),
        ("GROWTH", "growth", [
            "referral",
        ]),
        ("TOOLS", "tools", [
            "expertadvisor",
            "calendarevent",
        ]),
    ]

    def get_app_list(self, request, app_label=None):
        original = super().get_app_list(request, app_label)

        # Separate auth/contenttypes apps from simulator models
        sim_models: dict = {}
        other_apps: list = []
        for app in original:
            if app["app_label"] == "simulator":
                for m in app["models"]:
                    sim_models[m["object_name"].lower()] = m
            elif app["app_label"] == "pamm_config":
                from .pamm_staff_portal import can_edit
                if can_edit(request.user):
                    app["models"].append({
                        "name": "Crear mi PAMM", "object_name": "PammFundCreate",
                        "admin_url": reverse("admin:pamm_fund_create"), "add_url": None, "view_only": False,
                    })
                    app["models"].append({
                        "name": "Resumen de fondos", "object_name": "PammAdmissions",
                        "admin_url": reverse("admin:pamm_admissions"), "add_url": None, "view_only": True,
                    })
                    app["models"].append({
                        "name": "Contratos y reparto", "object_name": "PammContracts",
                        "admin_url": reverse("admin:pamm_contracts"), "add_url": None, "view_only": False,
                    })
                app["models"].append({
                    "name": "Historial de ensayos (pruebas)", "object_name": "PammTrialHistory",
                    "admin_url": reverse("admin:pamm_trial_history"), "add_url": None, "view_only": True,
                })
                other_apps.insert(0, app)
            else:
                other_apps.append(app)

        # Only the owner and the existing designated Ops countersigner.
        # An Ops-only shortcut must not expose strategy drafts or rehearsals.
        if app_label in (None, "pamm_config") and getattr(request, "session", None):
            from pamm_config.real_books import role as real_book_role
            if real_book_role(request):
                group = next((a for a in other_apps if a["app_label"] == "pamm_config"), None)
                if group is None:
                    group = {"name": "Operaciones · PAMM", "app_label": "pamm_config",
                             "app_url": "", "has_module_perms": True, "models": []}
                    other_apps.insert(0, group)
                group["models"].insert(0, {
                    "name": "Centro de Entradas y Salidas PAMM", "object_name": "PammFlows",
                    "admin_url": reverse("admin:pamm_flows"), "add_url": None, "view_only": False,
                })
                group["models"].insert(0, {
                    "name": "Centro de Comisiones PAMM", "object_name": "PammFees",
                    "admin_url": reverse("admin:pamm_fees"), "add_url": None, "view_only": True,
                })
                group["models"].insert(0, {
                    "name": "Centro de Distribución PAMM", "object_name": "PammDistribution",
                    "admin_url": reverse("admin:pamm_distribution"), "add_url": None, "view_only": True,
                })
                group["models"].insert(0, {
                    "name": "Conciliación PAMM REAL", "object_name": "PammRealControl",
                    "admin_url": reverse("admin:pamm_real_control"), "add_url": None, "view_only": False,
                })
                group["models"].insert(0, {
                    "name": "Ejecución PAMM REAL", "object_name": "PammRealBooks",
                    "admin_url": reverse("admin:pamm_real_books"), "add_url": None, "view_only": False,
                })

        # Build custom sections
        custom = list(other_apps)
        placed: set = set()
        for section_name, section_label, model_keys in self._SECTIONS:
            section_models = []
            for key in model_keys:
                if key in sim_models:
                    section_models.append(sim_models[key])
                    placed.add(key)
            if section_label == "core_ops":
                from .ddos import can_view
                if can_view(request.user):
                    section_models.insert(0, {
                        "name": "Centro de Protección DDoS", "object_name": "MoneyDDoSCenter",
                        "admin_url": reverse("admin:money_ddos_center"), "add_url": None, "view_only": True,
                    })
                from . import recovery_center
                if recovery_center.can_view(request.user):
                    section_models.insert(0, {
                        "name": "Centro de Respaldos y Recuperación", "object_name": "MoneyRecoveryCenter",
                        "admin_url": reverse("admin:money_recovery_center"), "add_url": None, "view_only": True,
                    })
                    section_models.insert(0, {
                        "name": "Centro de Carga y Escalabilidad", "object_name": "MoneyCapacityCenter",
                        "admin_url": reverse("admin:money_capacity_center"), "add_url": None, "view_only": True,
                    })
                from . import security_review
                if security_review.can_view(request.user):
                    section_models.insert(0, {
                        "name": security_review.TITLE, "object_name": "MoneySecurityReview",
                        "admin_url": reverse("admin:money_security_review"), "add_url": None, "view_only": True,
                    })
                if recovery_center.can_view(request.user):
                    section_models.insert(0, {
                        "name": "Centro 24/7 · Monitorización y guardias", "object_name": "MoneyWatch",
                        "admin_url": reverse("admin:money_watch_center"), "add_url": None, "view_only": True,
                    })
            if section_label == "compliance" and request.user.has_perm("simulator.view_privacy_center"):
                section_models.insert(0, {
                    "name": "Centro de Protección de Datos", "object_name": "PrivacyCenter",
                    "admin_url": reverse("admin:simulator_privacy_center"), "add_url": None, "view_only": True,
                })
            if section_label == "compliance" and "auditlog" in sim_models and "brokerauditevent" in sim_models:
                section_models.insert(0, {
                    "name": "Centro de Auditoría", "object_name": "AuditCenter",
                    "admin_url": reverse("admin:simulator_audit_center"), "add_url": None, "view_only": True,
                })
            if section_models:
                custom.append({
                    "name": section_name,
                    "app_label": section_label,
                    "app_url": "",
                    "has_module_perms": True,
                    "models": section_models,
                })

        # Safety net — any simulator model not listed above goes to UNCATEGORIZED
        leftover = [m for k, m in sim_models.items() if k not in placed]
        if leftover:
            custom.append({
                "name": "UNCATEGORIZED",
                "app_label": "uncategorized",
                "app_url": "",
                "has_module_perms": True,
                "models": leftover,
            })

        return custom

    @staticmethod
    def _admin_login_rate_limit_keys(request):
        """
        O.4d-1 — derive the two independent rate-limit dimensions for an
        admin login attempt. Username is normalized (stripped + lowercased)
        for the Redis key ONLY — this never touches actual authentication,
        which remains 100% Django's own case-sensitive behavior, untouched.
        Truncated to the same max length already used for
        username_attempted in the existing failure audit event, so a
        maliciously long "username" can't be used to build unbounded key
        strings.
        """
        from . import broker_audit as _audit
        from .observability import get_client_ip

        ip = get_client_ip(request)
        username_raw = (request.POST.get("username", "") or "").strip()
        username_norm = username_raw.lower()[:_audit.ADMIN_LOGIN_USERNAME_ATTEMPTED_MAX_LENGTH]
        ip_key = f"admin_login_fail:ip:{ip}"
        user_key = f"admin_login_fail:user:{username_norm}" if username_norm else None
        return ip, ip_key, username_norm, user_key

    def _render_admin_login_blocked(self, request):
        """
        O.4d-1 — the HTTP 429 response for a pre-check-blocked admin login
        attempt. Renders the REAL admin login template via 100% public
        Django APIs — no authentication is attempted, no real credentials
        are bound to any form:

          - AdminAuthenticationForm(request) is constructed UNBOUND (no
            data= kwarg) — Django never validates an unbound form, so
            .clean()/authenticate() are never reached. Its only purpose
            here is to render the empty username/password fields exactly
            like a fresh GET would.
          - messages.error() + the admin templates' own pre-existing
            {% block messages %} (admin/base.html, never overridden by
            login.html/base_site.html in this project) surfaces the
            generic notice — no manual form.add_error()/cleaned_data
            manipulation needed.
          - Context mirrors what AdminSite.login()/LoginView.get_context_
            data() build for a normal GET, using only public methods
            (self.each_context()) and constants (REDIRECT_FIELD_NAME).

        The message is deliberately generic: it never reveals whether the
        submitted username exists, whether the password was correct, any
        permission information, or anything about TOTP device state.
        """
        from django.contrib import messages as django_messages
        from django.contrib.admin.forms import AdminAuthenticationForm
        from django.contrib.auth import REDIRECT_FIELD_NAME
        from django.urls import reverse as _reverse

        django_messages.error(
            request,
            "Demasiados intentos. Espera unos minutos e inténtalo de nuevo.",
        )
        context = {
            **self.each_context(request),
            "title": "Log in",
            "subtitle": None,
            "app_path": request.get_full_path(),
            "username": request.user.get_username(),
            REDIRECT_FIELD_NAME: (
                request.POST.get(REDIRECT_FIELD_NAME)
                or request.GET.get(REDIRECT_FIELD_NAME)
                or _reverse("admin:index", current_app=self.name)
            ),
            "form": AdminAuthenticationForm(request),
        }
        return render(request, self.login_template or "admin/login.html", context, status=429)

    def login(self, request, extra_context=None):
        """
        AUDIT-04b — observes the outcome of Django's own AdminSite.login()
        (which internally delegates to django.contrib.auth.views.LoginView
        + AdminAuthenticationForm). Never touches the form, the template,
        session handling, or the redirect — super() runs first and fully
        owns all of that; this method only reads request.user afterward.

        AdminAuthenticationForm.confirm_login_allowed() already rejects
        non-staff users before auth_login() is ever called, so "valid
        credentials but not staff" and "invalid credentials" both simply
        fall into the failed branch below — no separate reason code, by
        design (see AUDIT-04b design doc).

        O.4d-1 — Admin/TOTP Anti-Brute-Force Hardening (closes HIGH-3).
        Two independent, non-incrementing PRE-CHECKS (rate_peek(), never
        rate_check()) run before super().login() is ever called on a
        POST: if either the IP or the (normalized) attempted username is
        already at or over its threshold, super().login() is skipped
        entirely — no authentication attempt happens at all for an
        already-blocked identity — and a 429 is returned via the real
        admin login template (_render_admin_login_blocked() above).

        Only on a REAL, completed authentication failure (after
        super().login() has already run and request.user is still
        anonymous) do the counters increment, via rate_check() — a
        successful login NEVER touches these counters, so it can never
        consume the failure budget. This ordering is deliberate and is
        the entire reason this method does not simply call rate_check()
        upfront: rate_check() always increments, which would be wrong
        for a pre-check (see O.4d-1 Fase 0 finding).
        """
        from . import broker_audit as _audit
        from .observability import get_client_ip
        from .ratelimit import rate_check, rate_peek

        if request.method == "POST":
            ip, ip_key, username_norm, user_key = self._admin_login_rate_limit_keys(request)
            ip_blocked = rate_peek(ip_key) >= _audit.ADMIN_LOGIN_RATE_LIMIT_IP_THRESHOLD
            user_blocked = bool(user_key) and (
                rate_peek(user_key) >= _audit.ADMIN_LOGIN_RATE_LIMIT_USERNAME_THRESHOLD
            )
            if ip_blocked or user_blocked:
                return self._render_admin_login_blocked(request)

        response = super().login(request, extra_context)
        if request.method == "POST":
            if request.user.is_authenticated:
                _audit.record_auth_event(
                    event_type=_audit.EV_ADMIN_SITE_LOGIN_SUCCESS,
                    severity=_audit.Severity.WARNING,
                    actor_type=_audit.ActorType.STAFF,
                    user=request.user,
                    source_module="simulator.admin",
                    description=f"Admin site login succeeded for user #{request.user.pk}",
                    metadata={"ip": get_client_ip(request)},
                )
            else:
                username_attempted = (request.POST.get("username", "") or "").strip()
                username_attempted = username_attempted[:_audit.ADMIN_LOGIN_USERNAME_ATTEMPTED_MAX_LENGTH]
                _audit.record_auth_event(
                    event_type=_audit.EV_ADMIN_SITE_LOGIN_FAILED,
                    severity=_audit.Severity.WARNING,
                    actor_type=_audit.ActorType.STAFF,
                    source_module="simulator.admin",
                    description="Admin site login failed",
                    metadata={"username_attempted": username_attempted, "ip": get_client_ip(request)},
                )

                # O.4d-1 — increment ONLY now that we know this attempt
                # genuinely failed. A successful login never reaches this
                # branch, so it never consumes the failure budget.
                ip, ip_key, username_norm, user_key = self._admin_login_rate_limit_keys(request)
                _, ip_count = rate_check(
                    ip_key,
                    limit=_audit.ADMIN_LOGIN_RATE_LIMIT_IP_THRESHOLD,
                    window=_audit.ADMIN_LOGIN_RATE_LIMIT_IP_WINDOW_SECONDS,
                )
                if ip_count == _audit.ADMIN_LOGIN_RATE_LIMIT_IP_THRESHOLD:
                    _audit.record_auth_event(
                        event_type=_audit.EV_AUTH_RATE_LIMITED,
                        severity=_audit.Severity.WARNING,
                        actor_type=_audit.ActorType.STAFF,
                        source_module="simulator.admin",
                        description="Admin login rate limit reached by IP",
                        metadata={
                            "surface": "admin_login",
                            "dimension": "ip",
                            "ip": ip,
                            "attempt_count": ip_count,
                            "threshold": _audit.ADMIN_LOGIN_RATE_LIMIT_IP_THRESHOLD,
                            "window_seconds": _audit.ADMIN_LOGIN_RATE_LIMIT_IP_WINDOW_SECONDS,
                        },
                    )
                if user_key:
                    _, user_count = rate_check(
                        user_key,
                        limit=_audit.ADMIN_LOGIN_RATE_LIMIT_USERNAME_THRESHOLD,
                        window=_audit.ADMIN_LOGIN_RATE_LIMIT_USERNAME_WINDOW_SECONDS,
                    )
                    if user_count == _audit.ADMIN_LOGIN_RATE_LIMIT_USERNAME_THRESHOLD:
                        _audit.record_auth_event(
                            event_type=_audit.EV_AUTH_RATE_LIMITED,
                            severity=_audit.Severity.WARNING,
                            actor_type=_audit.ActorType.STAFF,
                            source_module="simulator.admin",
                            description="Admin login rate limit reached by username",
                            metadata={
                                "surface": "admin_login",
                                "dimension": "user",
                                "username_attempted": username_norm,
                                "attempt_count": user_count,
                                "threshold": _audit.ADMIN_LOGIN_RATE_LIMIT_USERNAME_THRESHOLD,
                                "window_seconds": _audit.ADMIN_LOGIN_RATE_LIMIT_USERNAME_WINDOW_SECONDS,
                            },
                        )
        return response

    def admin_view(self, view, cacheable=False):
        """
        O.4a-2 — wraps Django's own AdminSite.admin_view() (called via
        super() below, unmodified — this method never reimplements or
        bypasses its has_permission()/never_cache/csrf_protect behavior)
        with one additional, independent check: when
        TOTP_ADMIN_TREASURY_REQUIRED=True, any authenticated staff user
        for whom treasury_2fa_required() is True (superusers and holders
        of any of the four Treasury permissions — O.4a Fase 0 §3) must
        have a verified TOTP session (totp_session_verified()) before
        reaching the wrapped view.

        admin_view() is called via self.admin_site.admin_view(...) by
        every single URL registered under /admin/ — Django's own CRUD
        views AND every custom Treasury view (approve/reject/execute/
        recover/cancel/dashboard, all registered in this file's
        get_urls() methods) — so overriding it here is the one place
        that protects all of them without touching any of those view
        functions individually (O.4a Fase 0 §6/§11/§12: server-side,
        not button-hiding; direct URL access is equally protected).

        Deliberately NOT an override of has_permission(): that method is
        also consulted by AdminSite.login() to decide whether an
        already-authenticated user gets redirected straight to the index
        page. Folding the TOTP check into has_permission() would make
        that redirect decision False for a password-valid-but-not-yet-
        2FA-verified user, and Django's login() has no TOTP-awareness of
        its own — the user would be shown the login form again with
        nowhere to complete the TOTP step, an infinite loop. See O.4a
        Fase 0 design (rejected alternative). login() itself is not
        modified by this method.

        With TOTP_ADMIN_TREASURY_REQUIRED=False (the default), this
        method is a pure passthrough to super().admin_view() — the
        existing admin behavior is unchanged, byte-for-byte, for every
        caller (O.4a Fase 0 requirement 2).
        """
        original = super().admin_view(view, cacheable)

        def gated(request, *args, **kwargs):
            from django.conf import settings

            if getattr(settings, "TOTP_ADMIN_TREASURY_REQUIRED", False):
                user = request.user
                if getattr(user, "is_authenticated", False) and user.is_staff:
                    # admin:logout must stay reachable even mid-gate —
                    # the same exemption Django's own admin_view()
                    # already grants it against has_permission(), for
                    # the identical reason (never trap a user with no
                    # way out).
                    logout_path = reverse("admin:logout", current_app=self.name)
                    if request.path != logout_path:
                        from .two_factor import (
                            totp_session_verified, treasury_2fa_required,
                        )
                        if treasury_2fa_required(user) and not totp_session_verified(request):
                            from .models import TOTPDevice
                            request.session["2fa_next"] = request.get_full_path()
                            has_confirmed_device = TOTPDevice.objects.filter(
                                user=user, confirmed=True,
                            ).exists()
                            if has_confirmed_device:
                                return redirect("simulator:totp_verify")
                            return redirect("simulator:totp_setup")

            return original(request, *args, **kwargs)

        return gated


# Swap the class on the existing admin.site instance.
# All @admin.register() decorators already bound to this object remain intact.
# URLs remain unchanged. No registrations are affected.
admin.site.__class__ = MoneyBrokerAdminSite


# O.4b-2 — replace Django's default auth.User registration with the
# hardened one. django.contrib.auth.apps.AuthConfig.ready() registers
# the stock UserAdmin via autodiscovery before this module finishes
# importing, so it is unregistered here and re-registered with
# TreasuryHardenedUserAdmin — same model, same admin.site, only the
# ModelAdmin class differs.
from django.contrib.auth.models import User as _AuthUser

from django.contrib.auth.admin import GroupAdmin as _GroupAdmin
from django.contrib.auth.models import Group as _AuthGroup


class StaffGroupAdmin(_GroupAdmin):
    def has_add_permission(self, request):
        return (not _staff.enforced() or request.user.is_superuser) and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return (not _staff.enforced() or request.user.is_superuser) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return (not _staff.enforced() or request.user.is_superuser) and super().has_delete_permission(request, obj)


@admin.register(_staff.StaffAccessEvent)
class StaffAccessEventAdmin(admin.ModelAdmin):
    list_display = ("created_at", "subject_id", "actor_id", "source")
    ordering = ("-pk",)
    actions = None

    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.unregister(_AuthGroup)
admin.site.register(_AuthGroup, StaffGroupAdmin)
admin.site.unregister(_AuthUser)
admin.site.register(_AuthUser, TreasuryHardenedUserAdmin)


# IB-ADMIN-OPS-04B — registrations live in a separate module (this file
# is already 6400+ lines); this import is the only wiring admin.py needs
# — it triggers ib_admin_ops.py's own @admin.register()/admin.site.
# register() calls at import time, same "split registration module,
# import once" pattern Django itself documents for large admin.py files.
# No ModelAdmin/view/query logic lives in this file for IB Ops — see
# simulator/ib_admin_ops.py.
from . import ib_admin_ops  # noqa: F401

# IB-REVERSALS-FRAUD-05C — same reasoning as the ib_admin_ops import
# above: registrations for IBCommissionAdjustment (the reversal/
# adjustment accounting model from IB-REVERSALS-FRAUD-05B) live in
# their own module, kept separate from both this file and
# ib_admin_ops.py. No ModelAdmin/view/query logic for IB reversals
# lives in this file — see simulator/ib_reversal_admin.py.
from . import ib_reversal_admin  # noqa: F401

# Additive network configuration and read-only fractional accrual audit.
from . import ib_network_admin  # noqa: F401,E402

from . import investor_review_admin  # noqa: F401,E402

from . import luma_admin  # noqa: F401, E402
from . import psp_admin  # noqa: F401, E402
from . import crypto_lab_admin  # noqa: E402,F401
from . import deposit_lab_admin  # noqa: E402,F401

from . import custody_lab_admin  # noqa: E402,F401

from . import close_admin  # noqa: F401

from . import fraud_admin  # noqa: F401,E402

from .copy_trading.views import CopyAdmin, CopySource
admin.site.register(CopySource, CopyAdmin)
