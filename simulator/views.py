# simulator/views.py
from . import crypto_runtime as crypto_terms
from decimal import Decimal, InvalidOperation
from django.utils import timezone
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.views.decorators.http import require_POST, require_GET
from django.views.decorators.cache import never_cache
from django.core.serializers.json import DjangoJSONEncoder
from django.contrib.auth import authenticate, login as auth_login, logout
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse, HttpResponse, Http404
from django.contrib.auth.decorators import login_required
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.conf import settings
from django.db.models import Sum, Count, Max, Min, Avg, Case, When, Q, Exists, OuterRef, Subquery, DecimalField
from django.db.models.functions import Coalesce, TruncDate
from django.db import transaction
from django.urls import reverse
import json, random, logging, time, secrets as _secrets

from .models import (
    Purchase, TradingAccount, Trade, Position, LedgerEntry, Deposit,
    WalletTransaction, WithdrawalRequest, MARGIN_ENGINE_TYPES,
    CalendarEvent, Referral, Bonus, BrokerDocument, ExpertAdvisor,
    TradingViolation, TraderScore, AccountEquitySnapshot,
    ChallengeEnrollment, ChallengeProduct, AccountProduct, Wallet,
    EmailVerification, TermsAcceptance, TERMS_VERSION, RISK_DISCLOSURE_VERSION,
    KYCProfile, SupportTicket, SupportMessage,
    FundedConfig, FundedPayoutRequest,
    WithdrawalEmailOTPChallenge, VerifiedWithdrawalWallet,
    IBCommissionObligation, IBCommissionRule, ReferralAttribution, LotExecutionEvent,
)
from .challenge_engine import (
    evaluate_phase as _ce_evaluate_phase,
    IN_PROGRESS as _CE_IN_PROGRESS,
    PASSED as _CE_PASSED,
    FAILED as _CE_FAILED,
    activate_challenge_enrollment as _ce_activate,
)
from .forms import (
    LoginForm, RegisterForm, DepositForm, WithdrawForm, CreateAccountForm, FundAccountForm,
    WithdrawAccountForm, KYCProfileForm, UserProfileForm,
    WithdrawOTPVerifyForm, RegisterWithdrawalWalletForm,
)
from .wallet_ledger import credit_wallet, debit_wallet, transfer_to_account, transfer_to_wallet, get_or_create_wallet, InsufficientFunds
from .currencies import to_np_code, CURRENCY_MAP
from .observability import security_log, get_client_ip
from .ratelimit import rate_limit
from .services.history import closed_trades_for_account
from . import history_summary as _hs
from . import dashboard_transfer as _dt
from .funded_payouts import handle_internal_payout_webhook
from .two_factor import staff_require_2fa, totp_session_verified
from .address_validators import ASSET_NETWORK_BY_CURRENCY, CURRENCY_BY_ASSET_NETWORK
from .verified_wallets import get_active_wallet, create_pending_wallet, AddressChangeAlreadyPending
from .withdrawal_otp import (
    create_challenge as create_otp_challenge,
    verify_challenge as verify_otp_challenge,
    mark_challenge_used, resend_challenge, can_resend,
    ActiveChallengeExists, ChallengeNotFound, ChallengeNotVerifiable,
    ChallengeExpired, ChallengeLocked, InvalidCode, ResendCooldownActive,
    expire_if_stale,
)
from .withdrawal_emails import send_withdrawal_otp_email
from .audit import (
    log_audit,
    EV_AUTH_LOGIN_SUCCESS, EV_AUTH_LOGIN_FAILED,
    EV_DEPOSIT_CREATED, EV_DEPOSIT_CREDITED, EV_DEPOSIT_CALLBACK,
    EV_WITHDRAW_REQUEST, EV_WITHDRAW_CALLBACK, EV_WITHDRAW_APPROVED,
    EV_WITHDRAW_REJECTED, EV_WITHDRAW_COMPLETE,
    EV_WITHDRAW_FAILED, EV_WITHDRAW_REFUNDED,
    EV_WITHDRAW_OTP_CHALLENGE_CREATED, EV_WITHDRAW_OTP_VERIFIED,
    EV_WITHDRAW_OTP_FAILED, EV_WITHDRAW_OTP_LOCKED,
    EV_WITHDRAW_AUTO_AUTHORIZED,
    EV_ADDRESS_CHANGE_REQUESTED, EV_ADDRESS_CHANGE_ACTIVATED,
    EV_ACCOUNT_FUNDED, EV_ACCOUNT_WITHDRAWN,
    EV_ADMIN_VIEW,
)


def _mask_wallet(addr: str) -> str:
    """Return a privacy-safe representation: first 6 + ... + last 4 chars."""
    if not addr or len(addr) <= 10:
        return addr
    return f"{addr[:6]}...{addr[-4:]}"


def _is_email_verified(user) -> bool:
    """Return True only when the user has a confirmed EmailVerification record."""
    try:
        return user.email_verification.verified
    except Exception:
        return False


_EMAIL_GATE_MSG = (
    "Debes verificar tu email antes de usar funciones financieras. "
    "Revisa tu bandeja de entrada."
)


def _has_accepted_terms(user) -> bool:
    """Return True if the user has accepted the current terms and risk disclosure versions."""
    try:
        return TermsAcceptance.objects.filter(
            user=user,
            terms_version=TERMS_VERSION,
            risk_disclaimer_version=RISK_DISCLOSURE_VERSION,
        ).exists()
    except Exception:
        return False


_TERMS_GATE_MSG = (
    "Debes aceptar los términos y el aviso de riesgo antes de usar funciones financieras."
)

_KYC_GATE_MSG = (
    "Debes completar y aprobar tu verificación KYC antes de retirar fondos."
)

_DAILY_LIMIT_STATUSES = (
    WithdrawalRequest.STATUS_PENDING,
    WithdrawalRequest.STATUS_PROCESSING,
    WithdrawalRequest.STATUS_APPROVED,
    WithdrawalRequest.STATUS_COMPLETED,
)


def _get_daily_withdrawal_used(user):
    """Return total USD used toward the daily limit (UTC day) for this user."""
    today = timezone.now().date()
    agg = WithdrawalRequest.objects.filter(
        user=user,
        created_at__date=today,
        status__in=_DAILY_LIMIT_STATUSES,
    ).aggregate(total=Sum("amount_usd"))
    return agg["total"] or Decimal("0")


from market_data.symbol_specs import (
    get_spec as _get_sym_spec, allowed_symbols as _allowed_symbols, get_all_specs as _get_all_specs,
)

logger = logging.getLogger(__name__)


def landing_view(request):
    return render(request, 'simulator/landing.html')


# SPREAD-03 FASE B: the legacy SYMBOL_BASE_PRICES / SPREAD / SLIPPAGE /
# get_base_price() / apply_spread_and_slippage() pricing helpers that used
# to live here were removed — they were a second, independent pricing
# engine (frozen base price, one hardcoded spread/slippage magnitude for
# every symbol regardless of asset class) used only by the now-retired
# trading_dashboard POST branch and api_orden below. See
# docs/PRICING_CONTEXT.md and the SPREAD-01 audit for the full history.
# The only real order-entry pipeline is the WebSocket flow in
# simulator/consumers.py (spread_engine.broker_price() + commission_for()).


# -----------------------
# REGISTRO DE USUARIO
# -----------------------
def register_view(request):
    if request.method == "POST":
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()

            # IB-ATTRIBUTION-FOUNDATION-01 — permanent, exactly-once
            # attribution to the referring Referral, if any valid
            # session/cookie signal is present. attribute_user() is
            # fully fail-open (its own try/except) — never blocks or
            # fails registration on any error, expected or not.
            from .referral_attribution import attribute_user
            attribute_user(user, request)

            # Wallet con saldo cero
            Wallet.objects.get_or_create(user=user)

            # Email verification — registro sin cuenta verificada
            EmailVerification.objects.create(user=user, verified=False)
            try:
                from .email_verification import make_email_token as _make_token
                from .tasks import send_email_async as _send_async
                _token = _make_token(user.pk)
                _verify_url = (
                    settings.SITE_URL + reverse("simulator:verify_email", args=[_token])
                )
                _send_async.delay(
                    subject="Verifica tu email — TRX Simulator",
                    message=(
                        f"Hola {user.username},\n\n"
                        f"Verifica tu email visitando el siguiente enlace:\n{_verify_url}\n\n"
                        "El enlace expira en 48 horas.\n\n"
                        "Si no creaste esta cuenta, ignora este mensaje."
                    ),
                    recipient_list=[user.email],
                )
                _send_async.delay(
                    subject="📢 Nuevo usuario registrado",
                    message=(
                        f"Un nuevo usuario ha creado cuenta:\n\n"
                        f"- Usuario: {user.username}\n"
                        f"- Email: {user.email}\n"
                    ),
                    recipient_list=["nafferphotographer@gmail.com"],
                )
            except Exception as _exc:
                logger.warning("[register] email task failed for user=%s: %s",
                               user.username, _exc)

            auth_login(request, user)
            return redirect("simulator:accounts")
    else:
        form = RegisterForm()
    return render(request, "simulator/register.html", {
        "form": form,
    })


# -----------------------
# LOGIN CON CÓDIGO DE ACCESO (flexible)
# -----------------------
@rate_limit("login", limit=8, window=300)
def login_view(request):
    error = None
    if request.method == "GET":
        if request.GET.get("next") == reverse("simulator:pamm_ensayos_titular"):
            request.session["return_to_pamm_trials"] = True
        else:
            request.session.pop("return_to_pamm_trials", None)

    if request.method == 'POST':
        username = request.POST.get('username', '')
        password = request.POST.get('password', '')

        # Allow login with email address — resolve to username transparently
        if "@" in username:
            from django.contrib.auth import get_user_model as _gum
            _email_user = _gum().objects.filter(email=username).first()
            if _email_user:
                username = _email_user.username

        ip   = get_client_ip(request)
        user = authenticate(request, username=username, password=password)

        if user is None:
            error = "Usuario o contraseña inválidos"
            security_log("auth.login_failed", ip=ip, username=username, reason="bad_credentials")
            log_audit(request, EV_AUTH_LOGIN_FAILED,
                      f"Login failed (bad credentials) for {username}",
                      detail={"username": username, "ip": ip, "reason": "bad_credentials"})
        else:
            from .login_2fa import begin_login_challenge
            return_to_trials = request.session.get("return_to_pamm_trials", False)
            challenge = begin_login_challenge(request, user)
            if challenge is not None:
                # CHARTS-LINK DIC-2026: recordar a dónde iba tras el código de Authy.
                from .safe_next import safe_next as _safe_next
                _n = _safe_next(request, request.POST.get("next") or request.GET.get("next"))
                if _n:
                    request.session["login_next"] = _n
                # Starting the TOTP challenge clears the previous session.
                if return_to_trials:
                    request.session["return_to_pamm_trials"] = True
                return challenge
            auth_login(request, user)
            security_log("auth.login_success", level="info", ip=ip,
                         username=username, user_id=user.pk)
            log_audit(request, EV_AUTH_LOGIN_SUCCESS,
                      f"Login success for {username}",
                      detail={"username": username, "ip": ip})
            active = (
                TradingAccount.objects
                .filter(user=user, status="Activo")
                .order_by("-id")
                .first()
            )
            if active:
                request.session["account_id"] = active.id
            from .safe_next import safe_next as _safe_next
            return redirect(_safe_next(request, request.POST.get("next") or request.GET.get("next")) or "simulator:home")

    from .safe_next import safe_next as _safe_next
    _next_val = _safe_next(request, request.POST.get("next") or request.GET.get("next")) or ""
    return render(request, 'simulator/login.html', {'error': error, 'form': LoginForm(), 'next': _next_val})


# -----------------------
# LOGOUT
# -----------------------
def logout_view(request):
    logout(request)
    return redirect('simulator:login')


# -----------------------
# DASHBOARD
# -----------------------
# PRE-VPS-POLISH-03C.1 — presentation routing foundation. Conservative,
# dependency-free mobile detection: a false negative (-> Desktop) is
# preferred over a false positive (-> Mobile), so Desktop stays the
# fallback for any unrecognized/ambiguous User-Agent. iPhone/iPod always
# match; Android only matches alongside the "Mobile" token real Android
# phones' UA strings carry (tablets typically omit it) — no iPad/tablet
# detection. Same URL, same account resolution, same trading_dashboard()
# — only the final render target varies.
_MOBILE_UA_MARKERS = ("iphone", "ipod")


def _is_mobile_request(request) -> bool:
    ua = request.META.get('HTTP_USER_AGENT', '').lower()
    if any(marker in ua for marker in _MOBILE_UA_MARKERS):
        return True
    if 'android' in ua and 'mobile' in ua:
        return True
    return False


@login_required
def trading_dashboard(request, account_id=None):
    if account_id:
        account = TradingAccount.objects.filter(pk=account_id, user=request.user).first()
    else:
        account = _resolve_account(request)

    if not account:
        return redirect("simulator:accounts")

    if request.method == 'POST':
        # SPREAD-03 FASE B — retired. This branch used to create Position/
        # Trade rows directly with its own pricing (apply_spread_and_slippage:
        # a hardcoded global spread+slippage magnitude for every symbol,
        # wrong for non-EUR/USD-like instruments, and a PnL calc missing
        # contract_size entirely) — bypassing spread_engine.broker_price(),
        # commission_for(), risk_engine, and BrokerLedger completely. See
        # docs/PRICING_CONTEXT.md / SPREAD-01 audit for the full finding.
        # Confirmed zero real consumers before retiring: no
        # <form method="post"> anywhere in dashboard.html, no test coverage
        # (every existing dashboard test only ever does GET). The live
        # dashboard trades exclusively via the WebSocket order:new/
        # order:close flow in simulator/consumers.py. GET (rendering the
        # dashboard itself) is completely unaffected — see below.
        return HttpResponse(
            "Esta ruta de envío de órdenes por HTTP fue retirada. "
            "Usa el panel de trading (conexión en tiempo real) para operar.",
            status=410,
        )

    trades = Trade.objects.filter(account=account).order_by('-opened_at')[:10]
    open_trades = Trade.objects.filter(account=account).values(
        'entry_price', 'stop_loss', 'take_profit',
        'trade_type', 'symbol', 'lot_size',
        'opened_at', 'exit_price',
    )
    formatted_trades = []
    for t in open_trades:
        formatted_trades.append({
            'entry_price': float(t['entry_price']),
            'stop_loss'  : float(t['stop_loss']) if t['stop_loss'] else None,
            'take_profit': float(t['take_profit']) if t['take_profit'] else None,
            'trade_type' : t['trade_type'],
            'symbol'     : t['symbol'],
            'lot_size'   : float(t['lot_size']),
            'time'       : t['opened_at'].isoformat(),
            'exit_price' : float(t['exit_price']) if t['exit_price'] else None,
        })

    # ── Phase 4A: Trader Intelligence ────────────────────────────────────
    _tier_limits = {
        "10K":  {"max_dd": 10.0, "max_daily": 5.0},
        "50K":  {"max_dd":  8.0, "max_daily": 4.0},
        "100K": {"max_dd":  6.0, "max_daily": 3.0},
    }
    _tl = _tier_limits.get(account.tier, _tier_limits["10K"])
    intel_max_dd_pct    = _tl["max_dd"]
    intel_max_daily_pct = _tl["max_daily"]

    _peak = float(account.peak_balance or account.balance or 1)
    _bal  = float(account.balance or 0)
    realized_dd_pct = max(0.0, (_peak - _bal) / _peak * 100) if _peak > 0 else 0.0

    _today = timezone.now().date()
    _today_pnl_raw = LedgerEntry.objects.filter(
        account=account,
        event_type=LedgerEntry.EV_REALIZED,
        created_at__date=_today,
    ).aggregate(t=Sum("amount"))["t"]
    today_realized_pnl    = float(_today_pnl_raw or 0)
    daily_realized_dd_pct = (
        abs(today_realized_pnl) / _peak * 100
        if (_peak > 0 and today_realized_pnl < 0) else 0.0
    )

    _initial       = float(account.initial_balance or _peak)
    _profit_gained = _bal - _initial
    has_profit_target = (
        account.profit_target is not None and account.profit_target > 0
    )
    profit_pct = (
        max(0.0, min(100.0, _profit_gained / float(account.profit_target) * 100))
        if has_profit_target else None
    )

    equity_curve = list(
        AccountEquitySnapshot.objects.filter(account=account)
        .order_by("-taken_at")[:24]
        .values("taken_at", "equity", "balance")
    )
    equity_curve.reverse()
    equity_curve_json = json.dumps(
        [{"e": float(p["equity"]), "b": float(p["balance"])} for p in equity_curve]
    )

    # INTERNAL-BROKER-TRADING-CERTIFICATION-01B — single source of truth
    # for the dashboard's contract-size lookup. Covers every registered
    # SymbolSpec (not just allowed_symbols()) so a disabled/metadata-only
    # symbol (e.g. XAU/USD) keeps the same entry the old hardcoded
    # frontend table carried, and no future symbol addition needs this
    # file touched again.
    from . import demo_instruments as instruments
    instruments.bind(account)
    contract_size_json = json.dumps(
        {sp.symbol: crypto_terms.order_spec(account, sp.symbol).contract_size for sp in _get_all_specs()}
    )

    # PRE-VPS-POLISH-03C.2.3 — Mobile's symbol watchlist/selector needs a
    # real catalog, not a second hardcoded list (Desktop's own SYMS/
    # ALL_SYMBOLS duplicate backend _ALLOWED_SYMBOLS already — not
    # repeating that here). Reuses the exact same authority the backend's
    # own change_symbol WS handler enforces (_ALLOWED_SYMBOLS =
    # allowed_symbols()) — only symbol + asset_class, both real
    # SymbolSpec fields, nothing invented. No daily %/sparkline/high-low/
    # market-status/fake-quote fields exist on SymbolSpec, so none are
    # exposed here.
    from .gold_demo_policy import gold_trading_for_account
    gold_demo_enabled = gold_trading_for_account(account)
    dashboard_symbols = _allowed_symbols() | ({'XAU/USD'} if gold_demo_enabled else set())
    dashboard_symbols = instruments.visible_symbols(account, dashboard_symbols)
    mobile_allowed_symbols_json = json.dumps(
        [
            {"symbol": sp.symbol, "asset_class": sp.asset_class}
            for sp in _get_all_specs()
            if sp.symbol in dashboard_symbols
        ]
    )

    try:
        trader_score = account.trader_score
    except Exception:
        trader_score = None

    recent_violations = list(
        TradingViolation.objects.filter(account=account).order_by("-created_at")[:5]
    )

    _trade_agg = Trade.objects.filter(
        account=account, profit_loss__isnull=False
    ).aggregate(
        total_trades=Count("id"),
        wins=Count("id", filter=Q(profit_loss__gt=0)),
        total_pnl=Sum("profit_loss"),
    )
    _total_trades      = _trade_agg["total_trades"] or 0
    win_rate_pct       = (_trade_agg["wins"] / _total_trades * 100) if _total_trades > 0 else None
    total_realized_pnl = float(_trade_agg["total_pnl"] or 0)

    # Bar fill percentages (capped 0-100) and safe flags for template
    daily_dd_bar_pct = (
        min(100.0, daily_realized_dd_pct / intel_max_daily_pct * 100)
        if intel_max_daily_pct > 0 else 0.0
    )
    max_dd_bar_pct = (
        min(100.0, realized_dd_pct / intel_max_dd_pct * 100)
        if intel_max_dd_pct > 0 else 0.0
    )
    daily_dd_safe = daily_realized_dd_pct < (intel_max_daily_pct * 0.5)
    max_dd_safe   = realized_dd_pct       < (intel_max_dd_pct   * 0.5)
    # ─────────────────────────────────────────────────────────────────────

    # ── Phase 4C.1: Challenge Lifecycle ──────────────────────────────────
    challenge_enrollment = None
    for _rel in ("enrollment_phase1", "enrollment_phase2", "enrollment_funded"):
        try:
            challenge_enrollment = getattr(account, _rel)
            break
        except ChallengeEnrollment.DoesNotExist:
            pass

    challenge_phase_label      = None
    challenge_eval_status      = None
    challenge_eval_fail_reason = None
    challenge_trading_days     = None
    challenge_min_trading_days = None
    challenge_days_remaining   = None
    challenge_max_duration_days = None
    challenge_funded_config    = None

    if challenge_enrollment:
        _enroll_product = challenge_enrollment.product
        _enroll_status  = challenge_enrollment.status

        if _enroll_status == ChallengeEnrollment.ST_PHASE_1:
            challenge_phase_label       = "Phase 1"
            challenge_min_trading_days  = _enroll_product.p1_min_trading_days
            challenge_max_duration_days = _enroll_product.p1_max_duration_days
        elif _enroll_status == ChallengeEnrollment.ST_PHASE_2:
            challenge_phase_label       = "Phase 2"
            challenge_min_trading_days  = _enroll_product.p2_min_trading_days
            challenge_max_duration_days = _enroll_product.p2_max_duration_days
        elif _enroll_status == ChallengeEnrollment.ST_FUNDED:
            challenge_phase_label = "Funded"
        elif _enroll_status == ChallengeEnrollment.ST_FAILED:
            challenge_phase_label = "Failed"
        else:
            challenge_phase_label = _enroll_status

        if _enroll_status in (ChallengeEnrollment.ST_PHASE_1, ChallengeEnrollment.ST_PHASE_2):
            _eval = _ce_evaluate_phase(challenge_enrollment)
            challenge_eval_status      = _eval.status
            challenge_eval_fail_reason = _eval.fail_reason
            _metrics = _eval.metrics
            challenge_trading_days  = _metrics.get("trading_days", 0)
            _days_elapsed           = _metrics.get("days_elapsed", 0)
            challenge_days_remaining = max(0, challenge_max_duration_days - _days_elapsed)

        if _enroll_status == ChallengeEnrollment.ST_FUNDED:
            try:
                challenge_funded_config = challenge_enrollment.funded_config
            except Exception:
                challenge_funded_config = None
    # ─────────────────────────────────────────────────────────────────────

    # ── Phase 4C.2: Funded Dashboard Section ─────────────────────────────
    funded_section           = False
    funded_cycle_profit      = None
    funded_trader_cut        = None
    funded_broker_cut        = None
    funded_payout_eligible   = None
    funded_payout_label      = None
    funded_trading_days      = None
    funded_min_trading_days  = None
    funded_next_payout_date  = None
    funded_days_until_payout = None

    _fc = challenge_funded_config
    if _fc is not None and account.account_type == "FUNDED":
        funded_section = True
        _ZERO_D = Decimal("0")
        _PENNY_D = Decimal("0.01")
        _HUNDRED_D = Decimal("100")

        # Cycle profit: realized gain above initial balance (floored to 0)
        _funded_bal  = Decimal(str(account.balance))
        _funded_init = Decimal(str(account.initial_balance or account.balance))
        _cycle_profit = max(_ZERO_D, _funded_bal - _funded_init)
        funded_cycle_profit = _cycle_profit

        # Split
        _split_pct = Decimal(str(_fc.profit_split_pct))
        funded_trader_cut = (_cycle_profit * _split_pct / _HUNDRED_D).quantize(_PENNY_D)
        funded_broker_cut = (_cycle_profit - funded_trader_cut).quantize(_PENNY_D)

        # Trading days in current cycle (since funded_at, fallback: all time)
        _funded_at_dt = (
            challenge_enrollment.funded_at if challenge_enrollment else None
        )
        _trade_qs = Trade.objects.filter(account=account, closed_at__isnull=False)
        if _funded_at_dt:
            _trade_qs = _trade_qs.filter(closed_at__gte=_funded_at_dt)
        funded_trading_days     = _trade_qs.dates("closed_at", "day").count()
        funded_min_trading_days = _fc.min_trading_days

        # Payout eligibility
        _profit_ok  = _cycle_profit >= Decimal(str(_fc.min_payout_usd))
        _days_ok    = funded_trading_days >= _fc.min_trading_days
        _account_ok = account.status == TradingAccount.STATUS_ACTIVE
        funded_payout_eligible = _profit_ok and _days_ok and _account_ok

        if not _account_ok:
            funded_payout_label = "Account suspended — payout blocked"
        elif funded_payout_eligible:
            funded_payout_label = "Eligible for payout"
        elif not _profit_ok:
            funded_payout_label = f"Minimum ${_fc.min_payout_usd} profit required"
        else:
            funded_payout_label = f"Minimum {_fc.min_trading_days} trading days required"

        # Next payout date
        _today_date = timezone.now().date()
        if _funded_at_dt:
            _funded_date  = _funded_at_dt.date()
            _cycle_days   = _fc.payout_cycle_days
            _days_since   = (_today_date - _funded_date).days
            _cycles_ahead = max(1, (_days_since // _cycle_days) + 1)
            _next_date    = _funded_date + timezone.timedelta(days=_cycles_ahead * _cycle_days)
            funded_next_payout_date  = _next_date
            funded_days_until_payout = max(0, (_next_date - _today_date).days)
    # ─────────────────────────────────────────────────────────────────────

    # ── Panel mode: which right-column card to show ───────────────────────────
    _acct_type = account.account_type
    show_challenge_panel    = _acct_type in ("CHALLENGE", "FUNDED")
    show_account_rules_panel = _acct_type in MARGIN_ENGINE_TYPES

    # Account rules snapshot — used by the Account Rules card for margin accounts
    acct_rules = {
        "product_name":       account.product_name_snapshot or _acct_type,
        "account_type":       _acct_type,
        "currency":           account.currency or "USD",
        "leverage":           account.leverage_snapshot or account.leverage,
        "spread_pips":        account.spread_pips_snapshot,
        "commission_per_lot": account.commission_per_lot_snapshot,
        "margin_call_level":  account.margin_call_level_snapshot,
        "stopout_level":      account.stopout_level_snapshot,
        "max_lot_size":       account.max_lot_size_snapshot,
    }

    # Closed trades for History panel — last 50, newest first, this account
    # only. FIX-HISTORY-AUTO-CLOSE-SYNC-01 — extracted to
    # services/history.py so consumers.py's get_closed_trades WS action
    # (the live-reconciliation counterpart) can reuse this SAME
    # definition instead of a second, independently-drifting one.
    closed_trades_json = json.dumps(
        closed_trades_for_account(account),
        cls=DjangoJSONEncoder,
    )

    context = {
        'account': account,
        'account_id': account.id,
        'trades': trades,
        'open_trades_json': json.dumps(formatted_trades, cls=DjangoJSONEncoder),
        'active_section': 'trading',
        # Panel mode flags
        'show_challenge_panel':    show_challenge_panel,
        'show_account_rules_panel': show_account_rules_panel,
        'acct_rules':              acct_rules,
        # Phase 4A intelligence
        'realized_dd_pct':       realized_dd_pct,
        'daily_realized_dd_pct': daily_realized_dd_pct,
        'today_realized_pnl':    today_realized_pnl,
        'profit_pct':            profit_pct,
        'has_profit_target':     has_profit_target,
        'intel_max_dd_pct':      intel_max_dd_pct,
        'intel_max_daily_pct':   intel_max_daily_pct,
        'equity_curve':          equity_curve,
        'equity_curve_json':     equity_curve_json,
        'contract_size_json':    contract_size_json,
        'crypto_order_specs_json': json.dumps(instruments.frontend(account, dashboard_symbols, crypto_terms)),
        'mobile_allowed_symbols_json': mobile_allowed_symbols_json,
        'dashboard_symbol_names': [sp.symbol for sp in _get_all_specs() if sp.symbol in dashboard_symbols],
        'gold_demo_enabled': gold_demo_enabled,
        'trader_score':          trader_score,
        'recent_violations':     recent_violations,
        'win_rate_pct':          win_rate_pct,
        'total_realized_pnl':    total_realized_pnl,
        # Bar helpers (Paso 2)
        'daily_dd_bar_pct':      daily_dd_bar_pct,
        'max_dd_bar_pct':        max_dd_bar_pct,
        'daily_dd_safe':         daily_dd_safe,
        'max_dd_safe':           max_dd_safe,
        # Phase 4C.1 — Challenge lifecycle
        'challenge_enrollment':        challenge_enrollment,
        'challenge_phase_label':       challenge_phase_label,
        'challenge_eval_status':       challenge_eval_status,
        'challenge_eval_fail_reason':  challenge_eval_fail_reason,
        'challenge_trading_days':      challenge_trading_days,
        'challenge_min_trading_days':  challenge_min_trading_days,
        'challenge_days_remaining':    challenge_days_remaining,
        'challenge_max_duration_days': challenge_max_duration_days,
        'challenge_funded_config':     challenge_funded_config,
        # Phase 4C.2 — Funded section
        'funded_section':            funded_section,
        'funded_cycle_profit':       funded_cycle_profit,
        'funded_trader_cut':         funded_trader_cut,
        'funded_broker_cut':         funded_broker_cut,
        'funded_payout_eligible':    funded_payout_eligible,
        'funded_payout_label':       funded_payout_label,
        'funded_trading_days':       funded_trading_days,
        'funded_min_trading_days':   funded_min_trading_days,
        'funded_next_payout_date':   funded_next_payout_date,
        'funded_days_until_payout':  funded_days_until_payout,
        # History panel seed
        'closed_trades_json':        closed_trades_json,
    }
    template_name = (
        'simulator/trade/mobile.html' if _is_mobile_request(request)
        else 'simulator/trade/shell.html'
    )
    # DESKTOP-V2 (vista previa) — solo la ruta /dashboard/v2/ usa el template nuevo.
    # Misma vista, mismos permisos y mismos datos: únicamente cambia el template final.
    if getattr(request, "_desktop_v2", False) and not _is_mobile_request(request):
        template_name = 'simulator/trade/desktop_v2.html'
    return render(request, template_name, context)


@login_required
def trading_dashboard_v2(request, account_id=None):
    """DESKTOP-V2 (vista previa) — reutiliza trading_dashboard() completa
    (resolución de cuenta, permisos y contexto); solo cambia el template final."""
    request._desktop_v2 = True
    return trading_dashboard(request, account_id)


# -----------------------
# API AJAX PARA ÓRDENES
# -----------------------
@csrf_exempt
@login_required
def api_orden(request):
    """
    SPREAD-03 FASE B — retired. This endpoint used to create Position/Trade
    rows directly with its own pricing (apply_spread_and_slippage, plus a
    contract_size=100_000 hardcoded for every symbol — wrong for crypto/
    indices) — bypassing spread_engine.broker_price(), commission_for(),
    risk_engine, and BrokerLedger entirely. See docs/PRICING_CONTEXT.md /
    SPREAD-01 audit for the full finding. Confirmed zero real consumers
    before retiring: no fetch()/XHR call to this URL anywhere in the
    templates, no test coverage. The live dashboard trades exclusively via
    the WebSocket order:new/order:close flow in simulator/consumers.py.
    """
    return JsonResponse(
        {"error": "endpoint_retired",
         "message": "Esta ruta de órdenes fue retirada. Usa el panel de trading "
                     "(conexión en tiempo real) para operar."},
        status=410,
    )


# -----------------------
# HOME DASHBOARD
# -----------------------
@login_required
def switch_account_view(request, account_id):
    """Set session account_id and return to the page that triggered the switch."""
    acc = TradingAccount.objects.filter(pk=account_id, user=request.user).first()
    if acc:
        request.session['account_id'] = acc.id
    next_url = request.GET.get('next', '')
    return redirect(next_url or 'simulator:home')


def _resolve_account(request):
    """
    Return the TradingAccount for this session, falling back to the user's
    most-recent active account.  Updates session if a fallback is used.
    Returns None only when the user has no active accounts at all.
    """
    acc_id = request.session.get("account_id")
    account = TradingAccount.objects.filter(pk=acc_id, user=request.user, status='Activo').first()
    if not account:
        account = (
            TradingAccount.objects
            .filter(user=request.user, status='Activo')
            .order_by('-created_at')
            .first()
        )
        if account:
            request.session['account_id'] = account.id
    return account


def _home_total_margin(account, positions):
    """
    DASHBOARD-UX-01A.2 — authoritative margin aggregate for home_view.
    Reuses pnl_engine.calculate_required_margin() per open position —
    same formula/effective-leverage clamp as the live order-open,
    pretrade-guard, and admin-display paths (see admin.py's identically
    shaped _retail_total_margin(), which this mirrors) — instead of the
    ad-hoc `avg_price * qty / leverage` shortcut this replaces, which
    omitted contract_size entirely and understated margin for every
    contract_size != 1 instrument, plus omitted the per-instrument
    leverage cap and FX conversion (see DASHBOARD-UX-01A.1 audit).

    effective_leverage mirrors the real order-open derivation exactly:
    min(account.leverage, symbol.max_leverage). A missing conversion makes
    the displayed total unavailable. Never show zero or a partial total
    as complete margin, or let unavailable market data crash the dashboard.
    """
    from . import pnl_engine
    from .fx_conversion import ConversionUnavailable

    account_lev = max(1, int(getattr(account, 'leverage', 50) or 50))
    total = 0.0
    for p in positions:
        try:
            spec = _get_sym_spec(p.symbol)
        except Exception:
            continue
        effective_lev = crypto_terms.position_leverage(p, account_lev)
        try:
            margin, _err = pnl_engine.calculate_required_margin(
                p.symbol, p.avg_price, p.qty, effective_lev, account.currency,
                contract_size=crypto_terms.contract(p),
            )
        except ConversionUnavailable:
            return None
        if margin is None:
            return None
        total += margin
    return total


# DASHBOARD-UX-01B — whitelisted period selector for the customer dashboard
# analytics widgets (Performance Overview, financial cards, performance
# metrics, Top Instruments). Deliberately a positive allowlist: an
# unrecognized/absent ?period= value falls back to the default rather than
# being interpreted at all — never accepts an arbitrary client-supplied
# range. Does NOT affect the top 4 KPI cards (Balance/Equity/P&L
# Hoy/Margin Used), which remain current-state or "today" figures with
# their own precise, unchanged labels.
_DASHBOARD_PERIODS = (
    ('today', 'Hoy'),
    ('7d', '7D'),
    ('30d', '30D'),
    ('month', 'Este mes'),
    ('3m', '3M'),
    ('6m', '6M'),
    ('1y', '1A'),
    ('all', 'Todo'),
)
_DASHBOARD_PERIOD_KEYS = frozenset(k for k, _ in _DASHBOARD_PERIODS)
_DASHBOARD_PERIOD_LABELS = dict(_DASHBOARD_PERIODS)
_DASHBOARD_DEFAULT_PERIOD = '30d'


def _dashboard_period_start(period, now):
    """
    Return the inclusive start datetime for *period* (already validated
    against _DASHBOARD_PERIOD_KEYS by the caller), or None for 'all' (no
    lower bound — every historical row). Single, unambiguous definition
    per period: 'today'/'month' are calendar-boundary anchored (local
    server day/month start); the rest are rolling N-day windows back from
    now. No other interpretation is implemented.
    """
    if period == 'today':
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == '7d':
        return now - timezone.timedelta(days=7)
    if period == '30d':
        return now - timezone.timedelta(days=30)
    if period == 'month':
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if period == '3m':
        return now - timezone.timedelta(days=90)
    if period == '6m':
        return now - timezone.timedelta(days=180)
    if period == '1y':
        return now - timezone.timedelta(days=365)
    return None  # 'all'


@login_required
def home_view(request):
    if request.session.pop("return_to_pamm_trials", False):
        return redirect("simulator:pamm_ensayos_titular")
    account = _resolve_account(request)
    if not account:
        return redirect("simulator:accounts")

    all_accounts = (
        TradingAccount.objects
        .filter(user=request.user)
        .order_by('-created_at')
    )

    today = timezone.now().date()

    pnl_today = LedgerEntry.objects.filter(
        account=account,
        event_type=LedgerEntry.EV_REALIZED,
        created_at__date=today,
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

    open_positions = Position.objects.filter(account=account)
    open_positions_count = open_positions.count()
    margin_used = _home_total_margin(account, open_positions)
    display_equity = account.equity
    home_valuation_reason = ''
    from .closed_market_valuation import value_positions
    from .fx_conversion import ConversionUnavailable
    from market_data.sessions.service import evaluate_market_session_for_symbol
    from market_data.contracts import OrderPolicy
    if margin_used is None and any(evaluate_market_session_for_symbol(p.symbol).order_policy == OrderPolicy.MARKET_CLOSED
           for p in open_positions):
        try:
            mark = value_positions(account, open_positions)
            margin_used, display_equity = mark['margin_used'], mark['equity']
            home_valuation_reason = mark['valuation_reason']
        except ConversionUnavailable:
            margin_used, display_equity = None, None
            home_valuation_reason = 'Pendiente de cotización'


    initial_balance = float(account.initial_balance or account.balance or 1)
    daily_loss = float(pnl_today) if float(pnl_today) < 0 else 0.0
    daily_dd_pct = round(abs(daily_loss) / initial_balance * 100, 1) if initial_balance else 0.0
    daily_dd_pct = min(daily_dd_pct, 100)

    total_trades = Trade.objects.filter(account=account).count()
    recent_moves = LedgerEntry.objects.filter(account=account).order_by('-created_at')[:8]
    recent_trades = Trade.objects.filter(account=account).order_by('-opened_at')[:5]

    now = timezone.now()

    # ── DASHBOARD-UX-01B — period selector (whitelisted; see
    # _DASHBOARD_PERIODS / _dashboard_period_start above) ──────────────────
    period = request.GET.get('period', _DASHBOARD_DEFAULT_PERIOD)
    if period not in _DASHBOARD_PERIOD_KEYS:
        period = _DASHBOARD_DEFAULT_PERIOD
    period_start = _dashboard_period_start(period, now)

    # ── Financial cards: Total Deposited / Total Withdrawn / Available
    # funds. Deposits use the same credited=True, challenge_product=None,
    # credited_at-anchored definition already established by
    # ib_commission_triggers.sweep_deposit_percent() for "real wallet
    # deposit" — never recomputed, just the identical filter. Withdrawals
    # use status=COMPLETED (the only state where funds actually left),
    # anchored on created_at (request time — WithdrawalRequest has no
    # dedicated completion timestamp). Wallet available_balance is a
    # current-state balance, not a period flow — never period-filtered. ──
    deposit_qs = Deposit.objects.filter(user=request.user, credited=True, challenge_product__isnull=True)
    withdrawal_qs = WithdrawalRequest.objects.filter(user=request.user, status=WithdrawalRequest.STATUS_COMPLETED)
    if period_start is not None:
        deposit_qs = deposit_qs.filter(credited_at__gte=period_start)
        withdrawal_qs = withdrawal_qs.filter(created_at__gte=period_start)
    total_deposited = deposit_qs.aggregate(total=Sum('amount_usd'))['total'] or Decimal('0.00')
    total_withdrawn = withdrawal_qs.aggregate(total=Sum('amount_usd'))['total'] or Decimal('0.00')
    wallet, _ = get_or_create_wallet(request.user)

    # ── Performance metrics (Win Rate / Wins / Losses / Avg Win / Avg
    # Loss) for the selected period, over CLOSED trades on this account.
    # win/loss definition mirrors history_view()'s own established
    # profit_loss__gt=0 / profit_loss__lte=0 split exactly — one
    # .aggregate() call via conditional Count/Avg, no per-trade Python
    # loop, no duplicated formula (profit_loss itself is the certified,
    # already-account-currency-converted field — see Trade.profit_loss /
    # MARGIN-02). ──
    closed_trades_qs = Trade.objects.filter(account=account, closed_at__isnull=False)
    if period_start is not None:
        closed_trades_qs = closed_trades_qs.filter(closed_at__gte=period_start)
    perf_agg = closed_trades_qs.aggregate(
        total=Count('id'),
        wins=Count(Case(When(profit_loss__gt=0, then=1))),
        losses=Count(Case(When(profit_loss__lte=0, then=1))),
        avg_win=Avg(Case(When(profit_loss__gt=0, then='profit_loss'))),
        avg_loss=Avg(Case(When(profit_loss__lte=0, then='profit_loss'))),
    )
    perf_total = perf_agg['total'] or 0
    win_rate = round((perf_agg['wins'] / perf_total * 100), 1) if perf_total else None
    performance_metrics = {
        'total': perf_total,
        'wins': perf_agg['wins'] or 0,
        'losses': perf_agg['losses'] or 0,
        'win_rate': win_rate,
        'avg_win': perf_agg['avg_win'],
        'avg_loss': perf_agg['avg_loss'],
    }

    # ── Top Instruments — closed trades in the selected period, grouped
    # by symbol. Single ranking semantic: number of trades (trade_count).
    # total_lots/total_pnl shown as additional context only, never used
    # to re-sort — no mixed/incompatible ranking. Isolated to this
    # account's own trades (account=account), never cross-user. ──
    top_instruments = list(
        closed_trades_qs.values('symbol')
        .annotate(trade_count=Count('id'), total_lots=Sum('lot_size'), total_pnl=Sum('profit_loss'))
        .order_by('-trade_count')[:5]
    )

    # ── Performance Overview — equity curve for the selected period, read
    # ONLY from AccountEquitySnapshot.equity. DASHBOARD-UX-01A.1 flagged
    # margin_used/free_margin on this same model as a DEFERRED finding
    # (snapshots.py reimplements margin math without FX conversion) — this
    # view never reads those two fields. .equity is a verbatim copy of
    # TradingAccount.equity at snapshot time (see snapshots.py's own
    # `.values("id","balance","equity","drawdown","leverage")` read),
    # with zero margin/FX dependency, so it carries none of that risk.
    # Capped at the 500 most recent points within the period (a single
    # indexed LIMIT query, not a full scan) — plenty for a chart, and
    # bounded regardless of account age. ──
    equity_curve_qs = AccountEquitySnapshot.objects.filter(account=account)
    if period_start is not None:
        equity_curve_qs = equity_curve_qs.filter(taken_at__gte=period_start)
    equity_curve = list(
        equity_curve_qs.order_by('-taken_at').values('taken_at', 'equity')[:500]
    )
    equity_curve.reverse()
    # Same {time, value} shape lightweight-charts' AreaSeries.setData()
    # expects, mirroring trading_dashboard()'s own equity_curve_json
    # pattern (json.dumps + explicit float()) — never the raw Decimal.
    equity_curve_json = json.dumps([
        {'time': int(p['taken_at'].timestamp()), 'value': float(p['equity'])}
        for p in equity_curve
    ])

    # ── Challenge/Account Progress + Monthly Goal equivalent. Uses only
    # real TradingAccount fields (profit_target, equity, initial_balance,
    # drawdown, max_drawdown — all certified engine fields, never
    # recomputed by the challenge engine itself) — no challenge-engine
    # phase-advancement formula is reimplemented (see TradingAccount.
    # check_rules() for that certified logic, untouched by this view).
    # None for a normal (non-Challenge/Funded) account or one without a
    # persisted profit_target — the template renders a real "Trading
    # Activity" component or a neutral empty state instead, never an
    # invented challenge. ──
    challenge_progress = None
    if account.account_type in ('CHALLENGE', 'FUNDED') and account.profit_target:
        target = float(account.profit_target)
        current_profit = float(account.equity) - initial_balance
        progress_pct = max(0.0, min(100.0, round(current_profit / target * 100, 1))) if target else 0.0
        dd_used = float(account.drawdown or 0)
        dd_max = float(account.max_drawdown or 0)
        dd_used_pct = round(min(dd_used / dd_max * 100, 100), 1) if dd_max else 0.0
        challenge_progress = {
            'profit_target': round(target, 2),
            'current_profit': round(current_profit, 2),
            'progress_pct': progress_pct,
            'daily_dd_pct': daily_dd_pct,
            'max_drawdown': round(dd_max, 2),
            'drawdown_used': round(dd_used, 2),
            'drawdown_used_pct': dd_used_pct,
        }

    # Broker ecosystem widgets
    upcoming_events   = CalendarEvent.objects.filter(published=True, event_date__gte=now).order_by('event_date')[:3]
    active_bonuses_ct = Bonus.objects.filter(active=True).count()
    referral, _       = Referral.objects.get_or_create(
        user=request.user,
        defaults={'code': _secrets.token_urlsafe(8)},
    )
    recent_docs       = BrokerDocument.objects.filter(public=True).order_by('-created_at')[:3]
    ea_count          = ExpertAdvisor.objects.filter(active=True).count()

    from .wallet_practice import practice_funds
    from .readiness import get_user_readiness as _get_readiness
    from .dashboard_balance import build_real_balance as _build_real_balance, group_accounts as _group_accounts
    return render(request, 'simulator/home.html', {
        'account': account,
        'all_accounts': all_accounts,
        'pnl_today': pnl_today,
        'margin_used': round(margin_used, 2) if margin_used is not None else None,
        'display_equity': display_equity,
        'home_valuation_reason': home_valuation_reason,
        'open_positions_count': open_positions_count,
        'daily_dd_pct': daily_dd_pct,
        'total_trades': total_trades,
        'recent_moves': recent_moves,
        'recent_trades': recent_trades,
        # DASHBOARD-UX-01B — period selector + analytics widgets
        'period': period,
        'period_label': _DASHBOARD_PERIOD_LABELS[period],
        'period_choices': _DASHBOARD_PERIODS,
        'total_deposited': total_deposited,
        'total_withdrawn': total_withdrawn,
        'wallet_available': wallet.available_balance,
        'practice_funds': practice_funds(wallet),
        'real_balance': _build_real_balance(wallet.available_balance, all_accounts),
        'account_groups': _group_accounts(all_accounts),
        'transfer_options': _dt.transfer_options(wallet.available_balance, all_accounts),
        'acct_success': request.session.pop('acct_success', None),
        'acct_error': request.session.pop('acct_error', None),
        'performance_metrics': performance_metrics,
        'top_instruments': top_instruments,
        'equity_curve': equity_curve,
        'equity_curve_json': equity_curve_json,
        'challenge_progress': challenge_progress,
        # Ecosystem widgets
        'upcoming_events': upcoming_events,
        'active_bonuses_ct': active_bonuses_ct,
        'referral': referral,
        'recent_docs': recent_docs,
        'ea_count': ea_count,
        'active_section': 'dashboard',
        'readiness': _get_readiness(request.user),
    })


# HISTORIAL DE TRADES
# -----------------------
@login_required
def history_view(request):
    # ACCOUNT-03a — reuse the same resolution as /home/ and /dashboard/
    # (session account_id, requires status='Activo', self-healing fallback
    # to the user's most-recent active account) instead of a divergent
    # inline lookup with no status filter and no fallback — previously the
    # only surface that could show a suspended/violated account's history
    # while dashboard/home had already silently switched away from it.
    account = _resolve_account(request)
    if not account:
        return redirect("simulator:accounts")

    all_trades = Trade.objects.filter(account=account)
    symbols = list(all_trades.order_by('symbol').values_list('symbol', flat=True).distinct())
    selected_symbol = request.GET.get('symbol', '')
    if selected_symbol not in symbols:
        selected_symbol = ''
    trades = all_trades.filter(symbol=selected_symbol) if selected_symbol else all_trades
    trades = trades.order_by('-opened_at')
    ledger = LedgerEntry.objects.filter(account=account).order_by('-created_at')[:50]

    total = trades.count()
    wins = trades.filter(profit_loss__gt=0).count()
    losses = trades.filter(profit_loss__lte=0).count()
    win_rate = round((wins / total * 100), 1) if total else 0
    win_pct = win_rate if total else 0
    loss_pct = round(100 - win_pct, 1) if total else 0

    agg = trades.aggregate(
        total_pnl=Sum('profit_loss'),
        best=Max('profit_loss'),
        worst=Min('profit_loss'),
    )
    total_pnl = agg['total_pnl'] or Decimal('0.00')
    best_trade = agg['best'] or Decimal('0.00')
    worst_trade = agg['worst'] or Decimal('0.00')

    trade_list = list(trades)
    best_obj, worst_obj = _hs.extreme_trades(trade_list)
    context = {
        'account': account,
        'trades': trades,
        'trade_rows': _hs.trade_rows(trade_list),
        'spark': _hs.sparkline(_hs.cumulative_pnl(trade_list)),
        'best_obj': best_obj,
        'worst_obj': worst_obj,
        'symbols': symbols,
        'selected_symbol': selected_symbol,
        'win_pct': win_pct,
        'loss_pct': loss_pct,
        'ledger': ledger,
        'total': total,
        'wins': wins,
        'losses': losses,
        'win_rate': win_rate,
        'total_pnl': total_pnl,
        'best_trade': best_trade,
        'worst_trade': worst_trade,
        'total_pnl_fmt': _hs.money_label(total_pnl),
        'best_fmt': _hs.money_label(best_trade),
        'worst_fmt': _hs.money_label(worst_trade),
        'active_section': 'analysis',
    }
    return render(request, 'simulator/history.html', context)


# -----------------------

# ═══════════════════════════════════════════════════════
# MY ACCOUNTS  —  User Capital Flow
# ═══════════════════════════════════════════════════════

@login_required
def accounts_view(request):
    """My Accounts page — wallet summary + existing trading accounts only."""
    acct_success = request.session.pop("acct_success", None)
    acct_error   = request.session.pop("acct_error",   None)

    wallet, _ = get_or_create_wallet(request.user)
    accounts  = (
        TradingAccount.objects
        .filter(user=request.user)
        .prefetch_related("positions")
        .order_by("-created_at")
    )
    accounts_data = []
    for acc in accounts:
        pos_count = Position.objects.filter(account=acc).count()
        accounts_data.append({"account": acc, "open_positions": pos_count})

    from .wallet_practice import practice_funds
    return render(request, "simulator/accounts.html", {
        "practice_funds":  practice_funds(wallet),
        "wallet":          wallet,
        "accounts_data":   accounts_data,
        "active_section":  "accounts",
        "acct_success":    acct_success,
        "acct_error":      acct_error,
        "email_verified":  _is_email_verified(request.user),
    })


@login_required
def account_open_view(request):
    """Product catalog page — /accounts/open/ — choose Demo or Real account to open."""
    wallet, _ = get_or_create_wallet(request.user)
    catalog = (
        AccountProduct.objects
        .filter(is_active=True)
        .order_by("family", "sort_order", "name")
    )
    demo_products = [p for p in catalog if p.family == AccountProduct.FAMILY_DEMO]
    real_products = [p for p in catalog if p.family == AccountProduct.FAMILY_REAL]
    challenge_products = ChallengeProduct.objects.filter(is_active=True).order_by("tier", "price_usd")

    return render(request, "simulator/account_open.html", {
        "wallet":             wallet,
        "demo_products":      demo_products,
        "real_products":      real_products,
        "challenge_products": challenge_products,
        "active_section":     "account_open",
    })


@login_required
def create_account_view(request):
    """
    POST /accounts/create/

    Creates a TradingAccount from an AccountProduct catalog entry.
    Expects: product_id=<int>  [amount=<decimal> — required for REAL accounts]

    Demo accounts: no wallet debit, uses product.default_balance.
    Real accounts:  validates amount >= product.min_deposit, transfers wallet → account.
    CHALLENGE/FUNDED cannot be created via this endpoint.
    """
    if request.method != "POST":
        return redirect("simulator:accounts")

    # ── Resolve product ────────────────────────────────────────────────────────
    try:
        product_id = int(request.POST.get("product_id", ""))
    except (ValueError, TypeError):
        request.session["acct_error"] = "Producto inválido."
        return redirect("simulator:accounts")

    product = AccountProduct.objects.filter(pk=product_id, is_active=True).first()
    if not product:
        request.session["acct_error"] = "Producto no encontrado o inactivo."
        return redirect("simulator:accounts")

    # Guard: CHALLENGE and FUNDED cannot be created via this flow
    if product.product_type in ("CHALLENGE", "FUNDED"):
        request.session["acct_error"] = (
            "Las cuentas Challenge y Funded solo se crean mediante el proceso de compra."
        )
        return redirect("simulator:accounts")

    is_demo = product.family == AccountProduct.FAMILY_DEMO
    demo_balance = product.default_balance
    if is_demo:
        from .forms import DemoBalanceForm
        balance_form = DemoBalanceForm({
            "demo_initial_balance": request.POST.get("demo_initial_balance", product.default_balance)
        })
        if not balance_form.is_valid():
            request.session["acct_error"] = "Introduce un saldo demo válido desde 50 USD, con hasta dos decimales."
            return redirect("simulator:accounts")
        demo_balance = balance_form.cleaned_data["demo_initial_balance"]
    wallet, _ = get_or_create_wallet(request.user)

    # ── Compliance gates — real accounts only ─────────────────────────────────
    if not is_demo:
        if not _is_email_verified(request.user):
            request.session["acct_error"] = _EMAIL_GATE_MSG
            return redirect("simulator:accounts")
        if not _has_accepted_terms(request.user):
            request.session["acct_error"] = _TERMS_GATE_MSG
            return redirect("simulator:accounts")

        from .aml import entry_restricted, BLOCKED
        if entry_restricted(request.user):
            request.session["acct_error"] = BLOCKED
            return redirect("simulator:accounts")

    # ── Validate amount for REAL ───────────────────────────────────────────────
    if not is_demo:
        raw_amount = request.POST.get("amount", "").strip()
        if not raw_amount:
            request.session["acct_error"] = "El monto es requerido para cuentas reales."
            return redirect("simulator:accounts")

        try:
            amount = Decimal(str(raw_amount))
        except Exception:
            request.session["acct_error"] = "Monto inválido."
            return redirect("simulator:accounts")

        if amount <= 0:
            request.session["acct_error"] = "El monto debe ser mayor a cero."
            return redirect("simulator:accounts")

        if amount < product.min_deposit:
            request.session["acct_error"] = (
                f"El monto mínimo para {product.name} es ${product.min_deposit:.2f}. "
                f"Ingresaste ${amount:.2f}."
            )
            return redirect("simulator:accounts")

        if wallet.available_balance < amount:
            request.session["acct_error"] = (
                f"Saldo insuficiente en wallet. Disponible: ${wallet.available_balance:.2f}, "
                f"solicitado: ${amount:.2f}. Por favor deposita primero."
            )
            return redirect("simulator:accounts")

    # ── Create account ─────────────────────────────────────────────────────────
    try:
        from .tasks import send_email_async as _send_email
        with transaction.atomic():
            if is_demo:
                account = TradingAccount.objects.create(
                    user=request.user,
                    wallet=wallet,
                    account_type=AccountProduct.TYPE_DEMO,
                    leverage=product.max_leverage,
                    initial_balance=demo_balance,
                )
            else:
                account = TradingAccount.objects.create(
                    user=request.user,
                    wallet=wallet,
                    account_type=product.product_type,
                    leverage=product.max_leverage,
                    initial_balance=Decimal("0"),
                )
                transfer_to_account(
                    wallet.id, account.id, amount,
                    note=f"Initial funding — {product.name} #{account.id}",
                    initiated_by=request.user,
                )
                account.refresh_from_db()

            # Freeze product rules as immutable snapshots on the account.
            # Uses .update() to bypass TradingAccount.save() balance logic.
            # SPREAD-04: commercial_profile_snapshot is the SAME computation
            # simulator.commercial_pricing's resolver would use as its own
            # AccountProduct fallback — frozen here so it never has to.
            from .commercial_pricing import commercial_pricing_fields_from_account_product
            TradingAccount.objects.filter(pk=account.pk).update(
                account_product=product,
                product_code_snapshot=product.code,
                product_name_snapshot=product.name,
                leverage_snapshot=product.max_leverage,
                spread_pips_snapshot=product.typical_spread_pips,
                commission_per_lot_snapshot=product.commission_per_lot,
                allowed_symbols_snapshot=product.allowed_symbols,
                max_lot_size_snapshot=product.max_lot_size,
                margin_call_level_snapshot=product.margin_call_level,
                stopout_level_snapshot=product.stopout_level,
                max_margin_per_trade_pct_snapshot=product.max_margin_per_trade_pct,
                max_total_margin_pct_snapshot=product.max_total_margin_pct,
                commercial_profile_snapshot=commercial_pricing_fields_from_account_product(product),
            )
            account.refresh_from_db()

    except InsufficientFunds as exc:
        request.session["acct_error"] = str(exc)
        return redirect("simulator:accounts")
    except Exception as exc:
        logger.error("create_account_view error: %s", exc, exc_info=True)
        request.session["acct_error"] = "La creación de cuenta falló. Intenta de nuevo."
        return redirect("simulator:accounts")

    # ── Confirmation email ─────────────────────────────────────────────────────
    email = request.user.email
    if email:
        if is_demo:
            subject = "Tu cuenta Demo fue creada — Money Broker"
        else:
            subject = "Tu cuenta Real fue creada — Money Broker"

        message = (
            f"Hola {request.user.username},\n\n"
            f"Tu cuenta ha sido creada exitosamente.\n\n"
            f"  Producto       : {product.name}\n"
            f"  Plataforma     : {product.platform_label}\n"
            f"  Account ID     : #{account.id}\n"
            f"  Tipo interno   : {account.account_type}\n"
            f"  Balance inicial: ${account.balance:.2f}\n"
            f"  Apalancamiento : 1:{account.leverage}\n"
            f"  Spread típico  : {product.typical_spread_pips} pips\n"
            f"  Comisión/lote  : ${product.commission_per_lot:.2f}\n\n"
            f"  Acceder al dashboard: /dashboard/{account.id}/\n"
            f"  Login: /login/\n\n"
            f"— Money Broker"
        )
        _send_email.delay(
            subject=subject,
            message=message,
            recipient_list=[email],
        )

    request.session["acct_success"] = (
        f"Cuenta {product.name} #{account.id} creada exitosamente."
    )
    return redirect("simulator:dashboard_account", account_id=account.id)


@login_required
def fund_account_view(request, account_id):
    """POST: transfer funds from wallet into an existing trading account."""
    if request.method != "POST":
        return redirect("simulator:accounts")

    account = TradingAccount.objects.filter(pk=account_id, user=request.user).first()
    if not account:
        return redirect("simulator:accounts")

    form = FundAccountForm(request.POST)
    if not form.is_valid():
        request.session["acct_error"] = "Invalid amount."
        return redirect("simulator:accounts")

    if not _is_email_verified(request.user):
        request.session["acct_error"] = _EMAIL_GATE_MSG
        return redirect("simulator:accounts")
    if not _has_accepted_terms(request.user):
        request.session["acct_error"] = _TERMS_GATE_MSG
        return redirect("simulator:accounts")

    amount = form.cleaned_data["amount"]
    wallet, _ = get_or_create_wallet(request.user)

    from .aml import entry_restricted, BLOCKED
    if account.account_type in TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES and entry_restricted(request.user):
        request.session["acct_error"] = BLOCKED
        return redirect("simulator:accounts")

    try:
        transfer_to_account(
            wallet.id, account.id, amount,
            note=f"Fund account #{account.id}",
            initiated_by=request.user,
        )
        request.session["acct_success"] = f"${amount:.2f} transferred to account #{account.id}."
        log_audit(
            request, EV_ACCOUNT_FUNDED,
            f"Account #{account.id} funded ${amount:.2f} from wallet",
            account=account,
            detail={"amount": str(amount), "wallet_id": wallet.id, "account_id": account.id},
        )
    except InsufficientFunds:
        request.session["acct_error"] = (
            f"Insufficient wallet balance. Available: ${wallet.available_balance:.2f}."
        )
    except Exception as exc:
        logger.error("fund_account_view error: %s", exc, exc_info=True)
        request.session["acct_error"] = "Transfer failed. Please try again."

    return redirect("simulator:accounts")


@login_required
def withdraw_account_view(request, account_id):
    """POST: transfer funds from trading account back to wallet."""
    if request.method != "POST":
        return redirect("simulator:accounts")

    account = TradingAccount.objects.filter(pk=account_id, user=request.user).first()
    if not account:
        return redirect("simulator:accounts")

    # MONEY-INTEGRITY-FIX-01 — UX-only early check; the real protection
    # lives in wallet_ledger.transfer_to_wallet() itself (see there), which
    # enforces this regardless of how/where it's called from.
    if account.account_type not in TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES:
        request.session["acct_error"] = (
            "This account type does not hold withdrawable funds — its balance cannot be transferred to your wallet."
        )
        return redirect("simulator:accounts")

    form = WithdrawAccountForm(request.POST)
    if not form.is_valid():
        request.session["acct_error"] = "Invalid amount."
        return redirect("simulator:accounts")

    amount = form.cleaned_data["amount"]
    wallet, _ = get_or_create_wallet(request.user)

    try:
        transfer_to_wallet(
            wallet.id, account.id, amount,
            note=f"Withdraw from account #{account.id}",
            initiated_by=request.user,
        )
        request.session["acct_success"] = f"${amount:.2f} withdrawn to wallet from account #{account.id}."
        log_audit(
            request, EV_ACCOUNT_WITHDRAWN,
            f"Account #{account.id} withdrew ${amount:.2f} to wallet",
            account=account,
            detail={"amount": str(amount), "wallet_id": wallet.id, "account_id": account.id},
        )
    except (InsufficientFunds, ValueError) as exc:
        request.session["acct_error"] = str(exc)
    except Exception as exc:
        logger.error("withdraw_account_view error: %s", exc, exc_info=True)
        request.session["acct_error"] = "Withdrawal failed. Please try again."

    return redirect("simulator:accounts")


@login_required
def transfer_funds_view(request):
    """POST: mover dinero entre la wallet y una cuenta real (desde el dashboard).

    Reutiliza transfer_to_account / transfer_to_wallet (mismas validaciones y
    ledger que Fund/Withdraw). Cuenta -> cuenta directo no está soportado.
    """
    back = redirect("simulator:home")
    if request.method != "POST":
        return back

    src = _dt.parse_endpoint(request.POST.get("from"))
    dst = _dt.parse_endpoint(request.POST.get("to"))
    err = _dt.direction_error(src, dst)
    if err:
        request.session["acct_error"] = err
        return back

    form = FundAccountForm(request.POST)
    if not form.is_valid():
        request.session["acct_error"] = "Monto inválido. El mínimo es $1."
        return back

    if not _is_email_verified(request.user):
        request.session["acct_error"] = _EMAIL_GATE_MSG
        return back
    if not _has_accepted_terms(request.user):
        request.session["acct_error"] = _TERMS_GATE_MSG
        return back

    amount = form.cleaned_data["amount"]
    wallet, _ = get_or_create_wallet(request.user)
    acc_id = (dst if src[0] == "wallet" else src)[1]
    account = TradingAccount.objects.filter(pk=acc_id, user=request.user).first()
    if not account or account.account_type not in TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES:
        request.session["acct_error"] = "Esa cuenta no admite transferencias de dinero real."
        return back

    try:
        if src[0] == "wallet":
            from .aml import entry_restricted, BLOCKED
            if entry_restricted(request.user):
                request.session["acct_error"] = BLOCKED
                return back
            transfer_to_account(
                wallet.id, account.id, amount,
                note=f"Fund account #{account.id}",
                initiated_by=request.user,
            )
            request.session["acct_success"] = f"✓ ${amount:.2f} · Wallet → #{account.id}"
            log_audit(
                request, EV_ACCOUNT_FUNDED,
                f"Account #{account.id} funded ${amount:.2f} from wallet",
                account=account,
                detail={"amount": str(amount), "wallet_id": wallet.id, "account_id": account.id},
            )
        else:
            transfer_to_wallet(
                wallet.id, account.id, amount,
                note=f"Withdraw from account #{account.id}",
                initiated_by=request.user,
            )
            request.session["acct_success"] = f"✓ ${amount:.2f} · #{account.id} → Wallet"
            log_audit(
                request, EV_ACCOUNT_WITHDRAWN,
                f"Account #{account.id} withdrew ${amount:.2f} to wallet",
                account=account,
                detail={"amount": str(amount), "wallet_id": wallet.id, "account_id": account.id},
            )
    except InsufficientFunds:
        request.session["acct_error"] = "Saldo insuficiente para esa transferencia."
    except ValueError as exc:
        request.session["acct_error"] = str(exc)
    except Exception as exc:
        logger.error("transfer_funds_view error: %s", exc, exc_info=True)
        request.session["acct_error"] = "No se pudo completar la transferencia. Inténtalo de nuevo."

    return back


# ===================================================
# NOWPAYMENTS — imported from service layer
# ===================================================
from . import nowpayments as _np


# ===================================================
# EXTERNAL CHALLENGE ACTIVATION WEBHOOK
# ===================================================

import hashlib as _hashlib
import hmac as _hmac_mod


def _verify_challenge_webhook_sig(body: bytes, signature: str) -> bool:
    """
    Verify HMAC-SHA256 signature from an external sales platform.

    The external platform signs: JSON body with keys sorted alphabetically,
    compact encoding — same convention as NowPayments IPN.

    Rejects immediately if CHALLENGE_WEBHOOK_SECRET is not configured.
    """
    secret = getattr(settings, "CHALLENGE_WEBHOOK_SECRET", "").strip()
    if not secret:
        logger.error("[ext_challenge] CHALLENGE_WEBHOOK_SECRET not configured — rejecting")
        return False
    if not signature:
        return False
    try:
        payload   = json.loads(body)
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        computed  = _hmac_mod.new(
            secret.encode("utf-8"),
            canonical.encode("utf-8"),
            _hashlib.sha256,
        ).hexdigest()
        return _hmac_mod.compare_digest(computed, signature.lower())
    except Exception:
        return False


def _find_or_create_external_user(email: str, full_name: str):
    """
    Return (user, created, temp_password).

    Finds existing user by email (first match). If none found, creates one
    with an auto-derived username and a random password. temp_password is
    non-empty only when the user is newly created.
    """
    from django.contrib.auth import get_user_model as _gum
    User = _gum()

    existing = User.objects.filter(email__iexact=email).first()
    if existing:
        return existing, False, ""

    # Derive a unique username from the email prefix
    base = email.split("@")[0][:28].replace("+", "_").replace(".", "_")
    username = base
    suffix = 1
    while User.objects.filter(username=username).exists():
        username = f"{base}_{suffix}"
        suffix += 1

    parts = full_name.strip().split(None, 1) if full_name.strip() else ["", ""]
    first = parts[0]
    last  = parts[1] if len(parts) > 1 else ""

    import secrets as _sec
    temp_password = _sec.token_urlsafe(10)
    user = User.objects.create_user(
        username=username,
        email=email,
        password=temp_password,
        first_name=first,
        last_name=last,
    )
    return user, True, temp_password


@csrf_exempt
def external_challenge_activate(request):
    """
    POST /api/internal/challenge/activate/

    Called by an external sales platform after a challenge purchase is confirmed.
    Creates the user (if new), ChallengeEnrollment, and Phase 1 account.

    Security: HMAC-SHA256 via X-MoneyBroker-Signature header.
    Idempotency: checked via external_event_id (strict) and external_payment_id (secondary).
    """
    if request.method != "POST":
        return JsonResponse({"error": "method not allowed"}, status=405)

    body = request.body
    sig  = request.headers.get("X-MoneyBroker-Signature", "")

    if not _verify_challenge_webhook_sig(body, sig):
        logger.warning("[ext_challenge] rejected — invalid signature sig=%s…", sig[:16])
        return JsonResponse({"error": "invalid signature"}, status=401)

    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid JSON"}, status=400)

    # ── Validate required fields ──────────────────────────────────────────────
    event_id     = (data.get("event_id") or "").strip()
    email        = (data.get("email") or "").strip().lower()
    full_name    = (data.get("full_name") or "").strip()
    product_code = (data.get("challenge_product_code") or "").strip()
    payment_id   = (data.get("payment_id") or "").strip()
    amount_raw   = data.get("amount_paid")

    missing = [f for f, v in [("event_id", event_id), ("email", email),
                               ("challenge_product_code", product_code)] if not v]
    if missing:
        return JsonResponse({"error": f"missing required fields: {missing}"}, status=400)

    # ── Idempotency: event_id (strict) ────────────────────────────────────────
    existing = ChallengeEnrollment.objects.filter(external_event_id=event_id).first()
    if existing:
        logger.info("[ext_challenge] duplicate event_id=%s enrollment=%d", event_id, existing.pk)
        return JsonResponse({
            "ok": True, "idempotent": True,
            "enrollment_id": existing.pk,
            "account_id": existing.phase1_account_id,
        })

    # ── Idempotency: payment_id (secondary) ───────────────────────────────────
    if payment_id:
        existing = ChallengeEnrollment.objects.filter(external_payment_id=payment_id).first()
        if existing:
            logger.info("[ext_challenge] duplicate payment_id=%s enrollment=%d", payment_id, existing.pk)
            return JsonResponse({
                "ok": True, "idempotent": True,
                "enrollment_id": existing.pk,
                "account_id": existing.phase1_account_id,
            })

    # ── Resolve product ───────────────────────────────────────────────────────
    product = ChallengeProduct.objects.filter(external_code=product_code, is_active=True).first()
    if not product:
        logger.warning("[ext_challenge] product not found code=%r", product_code)
        return JsonResponse({"error": f"product '{product_code}' not found or inactive"}, status=400)

    # ── Validate amount ───────────────────────────────────────────────────────
    if amount_raw is not None:
        try:
            amount_paid = Decimal(str(amount_raw))
        except Exception:
            return JsonResponse({"error": "invalid amount_paid"}, status=400)
        if amount_paid < product.price_usd:
            return JsonResponse({
                "error": f"amount_paid {amount_paid} is less than product price {product.price_usd}"
            }, status=400)

    # ── Find or create user ───────────────────────────────────────────────────
    user, user_created, temp_password = _find_or_create_external_user(email, full_name)

    # ── Atomic: create enrollment + activate ──────────────────────────────────
    from .tasks import send_email_async as _send_email
    from .challenge_revenue import DuplicateChallengeRevenue, record_challenge_fee_revenue

    with transaction.atomic():
        enrollment = ChallengeEnrollment.objects.create(
            user=user,
            product=product,
            deposit=None,
            status=ChallengeEnrollment.ST_PHASE_1,
            enrollment_source=ChallengeEnrollment.SRC_EXTERNAL,
            external_event_id=event_id or None,
            external_payment_id=payment_id or None,
        )
        try:
            record_challenge_fee_revenue(enrollment)
        except DuplicateChallengeRevenue as exc:
            logger.warning("[ext_challenge] %s", exc)
        _ce_activate(enrollment)

    logger.info(
        "[ext_challenge] activated enrollment=%d product=%d user=%d user_created=%s",
        enrollment.pk, product.pk, user.pk, user_created,
    )

    # ── Email ─────────────────────────────────────────────────────────────────
    login_url = request.build_absolute_uri(reverse("simulator:login"))
    enrollment.refresh_from_db()
    account_id = enrollment.phase1_account_id

    if user_created:
        subject = f"Tu Challenge {product.name} está listo — acceso a Money Broker"
        message = (
            f"Hola {user.first_name or user.username},\n\n"
            f"Tu Challenge {product.name} ({product.tier}) ha sido activado.\n\n"
            f"Credenciales de acceso a Money Broker:\n"
            f"  Usuario:    {user.username}\n"
            f"  Contraseña: {temp_password}\n\n"
            f"Accede aquí: {login_url}\n\n"
            f"Por seguridad, cambia tu contraseña después de tu primer inicio de sesión.\n\n"
            f"— TRX Simulator"
        )
    else:
        subject = f"Nuevo Challenge {product.name} activado en Money Broker"
        message = (
            f"Hola {user.first_name or user.username},\n\n"
            f"Tu Challenge {product.name} ({product.tier}) ha sido activado "
            f"y añadido a tu cuenta.\n\n"
            f"Accede aquí: {login_url}\n\n"
            f"— TRX Simulator"
        )

    if user.email:
        _send_email.delay(
            subject=subject,
            message=message,
            recipient_list=[user.email],
        )

    return JsonResponse({
        "ok": True,
        "idempotent": False,
        "enrollment_id": enrollment.pk,
        "account_id": account_id,
        "user_created": user_created,
        "login_url": login_url,
    })


# ===================================================
# CHALLENGE PURCHASE
# ===================================================

def _fulfill_challenge_purchase(deposit):
    """
    Called inside the deposit_callback atomic block when a challenge payment is confirmed.

    Creates ChallengeEnrollment and activates Phase 1.
    Idempotency: guarded by UniqueConstraint(deposit) on ChallengeEnrollment — a second
    call for the same deposit raises IntegrityError which the caller catches and logs.

    Must be called while still inside transaction.atomic() so that any exception here
    rolls back the entire callback transaction, leaving deposit.credited=False for retry.
    """
    from .tasks import send_email_async
    from .challenge_revenue import DuplicateChallengeRevenue, record_challenge_fee_revenue
    product = deposit.challenge_product
    enrollment = ChallengeEnrollment.objects.create(
        user=deposit.user,
        product=product,
        deposit=deposit,
        status=ChallengeEnrollment.ST_PHASE_1,
        enrollment_source=ChallengeEnrollment.SRC_DEPOSIT,
    )
    try:
        record_challenge_fee_revenue(enrollment)
    except DuplicateChallengeRevenue as exc:
        logger.warning("[challenge_purchase] %s", exc)
    _ce_activate(enrollment)
    logger.info(
        "[challenge_purchase] enrollment=%d product=%d user=%s phase1 activated",
        enrollment.pk, product.pk, deposit.user_id,
    )
    email = deposit.user.email
    if email:
        send_email_async.delay(
            subject=f"Tu Challenge {product.name} está activo",
            message=(
                f"Hola {deposit.user.username},\n\n"
                f"Tu pago fue confirmado y tu Challenge {product.name} ({product.tier}) "
                f"ha sido activado.\n\n"
                f"Accede al simulador para ver tu cuenta Fase 1.\n\n"
                f"Buena suerte.\n— TRX Simulator"
            ),
            recipient_list=[email],
        )


@login_required
def challenge_catalog_view(request):
    """List active ChallengeProducts the user can purchase."""
    products = ChallengeProduct.objects.filter(is_active=True).order_by("tier", "price_usd")
    return render(request, "simulator/challenge_catalog.html", {
        "products": products,
        "active_section": "challenges",
    })


@login_required
def challenge_purchase_view(request, product_id):
    """
    GET  — show product detail + crypto selector + wallet payment option.
    POST — create a NowPayments Deposit tagged with challenge_product, redirect to status page.
    """
    product = ChallengeProduct.objects.filter(pk=product_id, is_active=True).first()
    if not product:
        return redirect("simulator:challenge_catalog")

    wallet, _ = get_or_create_wallet(request.user)
    price = product.price_usd

    error = None
    if request.method == "POST":
        # ── Compliance gates (email → terms) ─────────────────────────────────
        if not _is_email_verified(request.user):
            error = _EMAIL_GATE_MSG
        elif not _has_accepted_terms(request.user):
            error = _TERMS_GATE_MSG
        else:
            crypto_currency = request.POST.get("crypto_currency", "").strip()
            try:
                _np.to_np_code(crypto_currency)   # validates the currency exists
            except (ValueError, AttributeError):
                error = f"Moneda no soportada: {crypto_currency}"
            else:
                deposit = Deposit.objects.create(
                    user=request.user,
                    amount_usd=product.price_usd,
                    crypto_currency=crypto_currency,
                    status=Deposit.STATUS_PENDING,
                    challenge_product=product,
                )
                logger.info(
                    "[challenge_purchase] deposit=%d product=%d user=%s amount=%.2f",
                    deposit.pk, product.pk, request.user.username, float(product.price_usd),
                )
                try:
                    callback_url = request.build_absolute_uri(
                        reverse("simulator:deposit_callback")
                    )
                    data = _np.create_payment(
                        product.price_usd, crypto_currency, deposit.id, callback_url
                    )
                    from django.utils.dateparse import parse_datetime
                    exp_raw = data.get("expiration_estimate_date")
                    Deposit.objects.filter(pk=deposit.pk).update(
                        nowpayments_payment_id  = str(data.get("payment_id", "")),
                        nowpayments_invoice_url = data.get("invoice_url", "") or "",
                        pay_address             = data.get("pay_address", "") or "",
                        pay_amount              = data.get("pay_amount"),
                        expires_at              = parse_datetime(exp_raw) if exp_raw else None,
                        status                  = data.get("payment_status", Deposit.STATUS_WAITING),
                    )
                    return redirect("simulator:deposit_status", deposit_id=deposit.pk)
                except Exception as exc:
                    logger.error(
                        "[challenge_purchase] NP failed deposit=%d %s: %s",
                        deposit.pk, type(exc).__name__, exc, exc_info=True,
                    )
                    Deposit.objects.filter(pk=deposit.pk).update(status=Deposit.STATUS_FAILED)
                    error = "No se pudo crear el pago. Por favor intenta más tarde."

    # Refresh wallet for accurate balance after any concurrent changes
    wallet.refresh_from_db()
    wallet_error = request.session.pop("challenge_error", None)
    from .currencies import CRYPTO_CHOICES
    return render(request, "simulator/challenge_purchase.html", {
        "product":             product,
        "crypto_choices":      CRYPTO_CHOICES,
        "error":               error,
        "wallet":              wallet,
        "wallet_balance":      wallet.available_balance,
        "can_pay_with_wallet": wallet.available_balance >= price,
        "wallet_shortfall":    max(price - wallet.available_balance, Decimal("0")),
        "wallet_error":        wallet_error,
        "active_section":      "challenges",
    })


@login_required
def challenge_wallet_purchase_view(request, product_id):
    """
    POST /challenges/<int:product_id>/wallet-buy/

    Purchase a ChallengeProduct by debiting the user's internal wallet balance.
    The external NOWPayments flow (challenge_purchase_view POST) is unaffected.

    Atomic guarantees:
      - wallet debit and enrollment creation are a single atomic transaction
      - if activation fails, the entire transaction rolls back (wallet stays intact)
      - idempotent: an active enrollment for this user+product blocks a second purchase
    """
    if request.method != "POST":
        return redirect("simulator:challenge_purchase", product_id=product_id)

    product = ChallengeProduct.objects.filter(pk=product_id, is_active=True).first()
    if not product:
        return redirect("simulator:challenge_catalog")

    # Compliance gates — same as challenge_purchase_view
    if not _is_email_verified(request.user):
        request.session["challenge_error"] = _EMAIL_GATE_MSG
        return redirect("simulator:challenge_purchase", product_id=product_id)
    if not _has_accepted_terms(request.user):
        request.session["challenge_error"] = _TERMS_GATE_MSG
        return redirect("simulator:challenge_purchase", product_id=product_id)

    wallet, _ = get_or_create_wallet(request.user)
    price = product.price_usd

    # Fast pre-check — real guard is inside atomic with select_for_update
    if wallet.available_balance < price:
        request.session["challenge_error"] = (
            f"Saldo insuficiente. Disponible: ${wallet.available_balance:.2f}, "
            f"requerido: ${price:.2f}."
        )
        return redirect("simulator:challenge_purchase", product_id=product_id)

    class _AlreadyEnrolled(Exception):
        pass

    enrollment = None
    try:
        from django.db import IntegrityError
        from .tasks import send_email_async
        from .challenge_revenue import DuplicateChallengeRevenue, record_challenge_fee_revenue
        with transaction.atomic():
            # BBOOK-CLOSE-01 — the DB-authoritative idempotency guard.
            # Attempt the enrollment INSERT first, inside its own savepoint,
            # BEFORE any wallet debit. models.py's
            # uniq_active_enrollment_per_user_product UniqueConstraint is the
            # real protection here — not a pre-check select_for_update(),
            # which cannot lock rows that don't exist yet (the FASE A audit
            # proved that check locks nothing on a first purchase, letting
            # two concurrent requests both pass it). A concurrent duplicate
            # loses this race at the DB level, inside the savepoint, and is
            # caught as IntegrityError here — never reaching debit_wallet(),
            # so the loser never debits, never creates a WalletTransaction,
            # never books REV_CHALLENGE_FEE, never activates a second
            # TradingAccount/RiskRule, and never sends a duplicate email.
            # Enrollment with deposit=None marks this as a wallet-funded purchase.
            try:
                with transaction.atomic():
                    enrollment = ChallengeEnrollment.objects.create(
                        user=request.user,
                        product=product,
                        deposit=None,
                        status=ChallengeEnrollment.ST_PHASE_1,
                        enrollment_source=ChallengeEnrollment.SRC_WALLET,
                    )
            except IntegrityError:
                raise _AlreadyEnrolled()

            # Debit wallet (TX type "CHALLENGE_FEE" — stored as plain string since
            # WalletTransaction.TX_CHOICES is not DB-enforced; add to TX_CHOICES
            # formally in a future cleanup migration if desired)
            debit_wallet(
                wallet.id, price, "CHALLENGE_FEE",
                note=f"Challenge purchase — {product.name} (#{product.pk})",
                initiated_by=request.user,
            )

            try:
                record_challenge_fee_revenue(enrollment)
            except DuplicateChallengeRevenue as exc:
                logger.warning("[challenge_wallet_purchase] %s", exc)

            # Activate Phase 1 — creates TradingAccount + RiskRule (idempotent)
            _ce_activate(enrollment)

        logger.info(
            "[challenge_wallet_purchase] enrollment=%d product=%d user=%s amount=%.2f",
            enrollment.pk, product.pk, request.user.username, float(price),
        )

        email = request.user.email
        if email:
            send_email_async.delay(
                subject=f"Tu Challenge {product.name} está activo",
                message=(
                    f"Hola {request.user.username},\n\n"
                    f"Tu Challenge {product.name} ({product.tier}) ha sido activado "
                    f"usando tu balance interno.\n\n"
                    f"Accede al simulador para ver tu cuenta Fase 1.\n\n"
                    f"Buena suerte.\n— TRX Simulator"
                ),
                recipient_list=[email],
            )

        request.session["challenge_success"] = (
            f"¡Challenge {product.name} activado exitosamente!"
        )
        return redirect("simulator:accounts")

    except _AlreadyEnrolled:
        request.session["challenge_error"] = (
            "Ya tienes un Challenge activo para este producto."
        )
        return redirect("simulator:challenge_purchase", product_id=product_id)

    except InsufficientFunds:
        request.session["challenge_error"] = (
            "Saldo insuficiente en wallet. Por favor deposita primero."
        )
        return redirect("simulator:challenge_purchase", product_id=product_id)

    except Exception as exc:
        logger.error(
            "[challenge_wallet_purchase] failed product=%d user=%s: %s",
            product_id, request.user.username, exc, exc_info=True,
        )
        request.session["challenge_error"] = (
            "Error interno al procesar el pago. Por favor intenta más tarde."
        )
        return redirect("simulator:challenge_purchase", product_id=product_id)


# ===================================================
# DEPÓSITOS
# ===================================================

@login_required
def deposit_view(request):
    """
    Show deposit form (GET) or create a NowPayments payment and redirect to
    the on-platform payment status page (POST).

    Wallet-first: no trading account needed. Funds land in Wallet.
    """
    from .aml import entry_restricted, BLOCKED
    if request.method == "POST" and entry_restricted(request.user):
        return HttpResponse(BLOCKED, status=403)
    # The active Luma pilot owns new deposits; never fall through to NOWPayments.
    from .luma_payments import enabled as luma_enabled
    from .luma_pilot import deposit_allowed as luma_allowed
    if luma_enabled():
        if not luma_allowed(request.user):
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden("Tu cuenta no está habilitada para depósitos.")
        return redirect("simulator:luma_checkout")

    wallet, _ = get_or_create_wallet(request.user)
    error = None

    if request.method == "POST":
        # ── Compliance gates (email → terms) ─────────────────────────────────
        _gate_err = None
        if not _is_email_verified(request.user):
            _gate_err = _EMAIL_GATE_MSG
        elif not _has_accepted_terms(request.user):
            _gate_err = _TERMS_GATE_MSG
        if _gate_err:
            return render(request, "simulator/deposit.html", {
                "form": DepositForm(), "wallet": wallet,
                "error": _gate_err, "active_section": "deposit",
            })

        form = DepositForm(request.POST)
        if form.is_valid():
            amount_usd      = form.cleaned_data["amount_usd"]
            crypto_currency = form.cleaned_data["crypto_currency"]

            # ── Guard: validate our code maps to a real NP currency ──────────
            try:
                np_code = to_np_code(crypto_currency)
            except ValueError as exc:
                logger.error("[deposit] invalid currency key '%s': %s", crypto_currency, exc)
                error = f"Moneda no soportada: {crypto_currency}"
                form = DepositForm()
                return render(request, "simulator/deposit.html", {
                    "form": form, "wallet": wallet, "error": error,
                    "active_section": "deposit",
                })

            deposit = Deposit.objects.create(
                user=request.user,
                amount_usd=amount_usd,
                crypto_currency=crypto_currency,
                status=Deposit.STATUS_PENDING,
            )
            logger.info(
                "[deposit] row created deposit_id=%d user=%s amount_usd=%.2f currency=%s",
                deposit.id, request.user.username, float(amount_usd), crypto_currency,
            )
            # AUDIT-02 — activates a constant that existed since Phase B but
            # was never called. Procedural, pre-financial moment: stays in
            # AuditLog only (see docs/AUDIT_TRAIL_ENGINE_PLAN.md §2).
            log_audit(
                request, EV_DEPOSIT_CREATED,
                f"Deposit #{deposit.id} created — ${amount_usd} {crypto_currency}",
                detail={
                    "deposit_id": deposit.id,
                    "amount_usd": str(amount_usd),
                    "currency": crypto_currency,
                },
            )
            try:
                callback_url = request.build_absolute_uri(
                    reverse("simulator:deposit_callback")
                )
                data = _np.create_payment(
                    amount_usd, crypto_currency, deposit.id, callback_url
                )
                from django.utils.dateparse import parse_datetime
                exp_raw = data.get("expiration_estimate_date")
                Deposit.objects.filter(pk=deposit.pk).update(
                    nowpayments_payment_id = str(data.get("payment_id", "")),
                    nowpayments_invoice_url= data.get("invoice_url", "") or "",
                    pay_address            = data.get("pay_address", "") or "",
                    pay_amount             = data.get("pay_amount"),
                    expires_at             = parse_datetime(exp_raw) if exp_raw else None,
                    status                 = data.get("payment_status", Deposit.STATUS_WAITING),
                )
                logger.info(
                    "[deposit] invoice created deposit_id=%d payment_id=%s → redirect",
                    deposit.id, data.get("payment_id", "?"),
                )
                return redirect("simulator:deposit_status", deposit_id=deposit.id)

            except Exception as exc:
                np_body = getattr(getattr(exc, "response", None), "text", "")[:500]
                logger.error(
                    "[deposit] FAILED deposit_id=%d %s: %s np=%s",
                    deposit.id, type(exc).__name__, exc, np_body, exc_info=True,
                )
                Deposit.objects.filter(pk=deposit.pk).update(status=Deposit.STATUS_FAILED)
                error = "No se pudo crear el pago. Por favor intenta más tarde."
    else:
        form = DepositForm()

    return render(request, "simulator/deposit.html", {
        "form":           form,
        "wallet":         wallet,
        "error":          error,
        "active_section": "deposit",
    })


@csrf_exempt
@rate_limit("deposit_callback", limit=30, window=60)
def deposit_callback(request):
    """
    IPN webhook from NowPayments → credit Wallet.

    Idempotency: Deposit.credited is committed atomically with credit_wallet()
    inside select_for_update(). Any duplicate/retry sees credited=True and exits
    immediately — double-credit is impossible regardless of retry frequency.

    Security: HMAC-SHA512 signature verified before ANY DB read.
    """
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    body = request.body
    sig  = request.headers.get("x-nowpayments-sig", "")

    logger.info(
        "[callback] IPN received body_len=%d sig=%s…",
        len(body), sig[:16] if sig else "(none)",
    )

    if not _np.verify_ipn_signature(body, sig):
        logger.warning("[callback] IPN REJECTED — signature invalid sig=%s…", sig[:16])
        return JsonResponse({"error": "Invalid signature"}, status=400)

    logger.info("[callback] IPN signature VERIFIED")

    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    # BROKER-ECONOMICS-04C.3 — durable evidence capture. Signature already
    # verified, body already parsed — placed BEFORE the Deposit lookup so
    # even an unrecognized/orphan payment_id is preserved, and BEFORE the
    # atomic block below so a later rollback there can never erase it.
    # Fail-open: capture_payment_webhook_event() never raises.
    from .payment_webhook_inbox import capture_payment_webhook_event
    payment_webhook_event = capture_payment_webhook_event(data)

    # BROKER-ECONOMICS-04C.4 — provider-agnostic cost normalization.
    # Fully independent of, and fail-open around, the Wallet/challenge
    # processing below: zero economic interpretation happens in this
    # block itself — only the adapter/inbox/posting services decide
    # whether anything becomes a booked BrokerLedger row, and each of
    # those already enforces its own booking gate. A failure here must
    # never affect deposit processing.
    if payment_webhook_event is not None:
        try:
            from .provider_cost_adapters import get_cost_adapter_for_provider
            from .provider_cost_economics import record_provider_cost_revenue
            from .provider_cost_inbox import capture_provider_cost_candidate
            cost_adapter = get_cost_adapter_for_provider(payment_webhook_event.provider)
            if cost_adapter is not None:
                for candidate in cost_adapter.normalize_payment_cost(payment_webhook_event):
                    cost_record = capture_provider_cost_candidate(candidate)
                    if cost_record is not None:
                        record_provider_cost_revenue(cost_record)
        except Exception:
            logger.warning(
                "[callback] provider cost normalization failed (non-fatal)", exc_info=True,
            )

    payment_id     = str(data.get("payment_id", ""))
    payment_status = data.get("payment_status", "")
    order_id       = str(data.get("order_id", ""))
    logger.info(
        "[callback] payment_id=%s order_id=%s status=%s",
        payment_id, order_id, payment_status,
    )

    # Locate deposit: payment_id first, fallback to order_id (our Deposit pk)
    deposit = Deposit.objects.filter(nowpayments_payment_id=payment_id).first()
    if not deposit and order_id:
        try:
            deposit = Deposit.objects.filter(pk=int(order_id)).first()
        except (ValueError, TypeError):
            pass

    if not deposit:
        logger.warning(
            "[callback] deposit NOT FOUND payment_id=%s order_id=%s", payment_id, order_id,
        )
        return JsonResponse({"error": "Deposit not found"}, status=404)

    logger.info("[callback] matched deposit_id=%d user=%s", deposit.id, deposit.user_id)

    # AUDIT-02 — activates a constant that existed since Phase B but was
    # never called. Deliberately BEFORE the idempotency gate below: every
    # inbound callback attempt (including NowPayments retries/duplicates) is
    # recorded, not just the first — reconstructing "did NP even call us,
    # how many times, with what status" requires every attempt, not only
    # the one that ended up crediting.
    log_audit(
        request, EV_DEPOSIT_CALLBACK,
        f"IPN callback for deposit #{deposit.id} — status={payment_status}",
        detail={
            "deposit_id": deposit.id,
            "payment_id": payment_id,
            "payment_status": payment_status,
        },
    )

    with transaction.atomic():
        # Two concurrent callbacks serialize here; the loser reads credited=True.
        deposit = Deposit.objects.select_for_update().get(pk=deposit.pk)

        # ── Idempotency gate ──────────────────────────────────────────────
        if deposit.credited:
            logger.info(
                "[callback] DUPLICATE skipped — deposit_id=%d already credited",
                deposit.id,
            )
            return JsonResponse({"ok": True, "idempotent": True})
        # ─────────────────────────────────────────────────────────────────

        update_fields = {"status": payment_status}
        if not deposit.nowpayments_payment_id and payment_id:
            update_fields["nowpayments_payment_id"] = payment_id

        # FIX-NOWPAYMENTS-DEPOSIT-CREDIT-AMOUNT-01 — deposit.amount_usd is the
        # fixed USD obligation Money Broker sent to NowPayments as
        # price_amount/price_currency=usd at creation time, and is the only
        # reliable USD source. actually_paid/actually_paid_at_fiat are
        # denominated in pay_currency (crypto units) or unreliable, and
        # outcome_amount/outcome_currency is NowPayments' internal settlement
        # leg (can be an unrelated currency, e.g. BTC for crypto2crypto) —
        # none of these may ever be treated as USD or used to credit Wallet.
        credit_amount = deposit.amount_usd

        if payment_status in Deposit.CREDITED_STATUSES:
            if deposit.challenge_product_id:
                # ── Challenge purchase ────────────────────────────────────────────
                # FIX-NOWPAYMENTS-DEPOSIT-CREDIT-AMOUNT-01 — challenge sufficiency
                # is a DIFFERENT question than "how much USD to credit" and must
                # never reuse credit_amount/amount_usd for it: amount_usd equals
                # challenge_product.price_usd by construction, so comparing them
                # can never detect underpayment. Instead compare the actual
                # provider-reported payment against the expected payment, both in
                # pay_currency (crypto units) — never converted to USD.
                # Fail-closed: any missing/invalid field means NOT sufficient.
                required_pay_amount = deposit.pay_amount
                provider_paid_raw   = data.get("actually_paid")
                sufficient = False
                if required_pay_amount is not None and provider_paid_raw is not None:
                    try:
                        provider_paid = Decimal(str(provider_paid_raw))
                    except (InvalidOperation, TypeError, ValueError):
                        provider_paid = None
                    if provider_paid is not None:
                        callback_currency = str(data.get("pay_currency") or "").lower()
                        currency_ok = (
                            not callback_currency
                            or callback_currency == deposit.crypto_currency.lower()
                        )
                        if currency_ok:
                            sufficient = provider_paid >= required_pay_amount

                if not sufficient:
                    logger.warning(
                        "[callback] CHALLENGE UNDERPAID deposit_id=%d "
                        "required_pay_amount=%s actually_paid=%s pay_currency=%s "
                        "— enrollment NOT created",
                        deposit.id, required_pay_amount, provider_paid_raw,
                        deposit.crypto_currency,
                    )
                    # credited stays False; status row is updated for support visibility
                else:
                    _fulfill_challenge_purchase(deposit)
                    logger.info(
                        "[callback] CHALLENGE ACTIVATED deposit_id=%d product_id=%d user=%s",
                        deposit.id, deposit.challenge_product_id, deposit.user_id,
                    )
                    update_fields["credited"]     = True
                    update_fields["credited_at"]  = timezone.now()
                    update_fields["confirmed_at"] = timezone.now()
            else:
                # ── Regular wallet top-up: credit confirmed amount ────────────────
                wallet, _ = get_or_create_wallet(deposit.user)
                credit_wallet(
                    wallet.id,
                    credit_amount,
                    WalletTransaction.TX_DEPOSIT,
                    deposit=deposit,
                    note=f"NowPayments #{payment_id} {deposit.crypto_currency.upper()}",
                )

                # Drain pending_balance if it was incremented during confirming.
                # Always drain deposit.amount_usd (what was added), not credit_amount.
                if deposit.status == Deposit.STATUS_CONFIRMING:
                    from django.db.models import F
                    from .models import Wallet as WalletModel
                    WalletModel.objects.filter(pk=wallet.pk).update(
                        pending_balance=F("pending_balance") - deposit.amount_usd
                    )

                logger.info(
                    "[callback] WALLET CREDITED deposit_id=%d payment_id=%s "
                    "confirmed_usd=%s requested_usd=%s currency=%s wallet_id=%d",
                    deposit.id, payment_id,
                    credit_amount, deposit.amount_usd,
                    deposit.crypto_currency.upper(), wallet.id,
                )
                log_audit(
                    request, EV_DEPOSIT_CREDITED,
                    f"Deposit #{deposit.id} credited ${credit_amount}",
                    detail={
                        "deposit_id":     deposit.id,
                        "payment_id":     payment_id,
                        "amount_usd":     str(deposit.amount_usd),
                        "confirmed_usd":  str(credit_amount),
                        "currency":       deposit.crypto_currency,
                        "wallet_id":      wallet.id,
                        "payment_status": payment_status,
                    },
                )
                # AUDIT-02 — mirrors the financial fact into BrokerAuditEvent
                # (Category.PAYMENTS), the institutional cross-engine trail.
                # AuditLog above remains the HTTP-request-scoped record; this
                # is additive, not a replacement — same "financial vs.
                # administrative events are distinct" precedent as force-close
                # (see broker_audit.py module docstring). Closes the asymmetry
                # where funded payouts (money out) had institutional coverage
                # but deposits (money in) did not. Fail-open: never raises,
                # never affects the credit above (already committed by the
                # time this runs).
                from . import broker_audit as _audit
                _audit.record_payment_event(
                    event_type=_audit.EV_DEPOSIT_CREDITED,
                    deposit=deposit, correlation_id=deposit.correlation_id,
                    actor_type=_audit.ActorType.SYSTEM,
                    source_module="simulator.views",
                    description=f"Deposit #{deposit.id} credited ${credit_amount}",
                    metadata={
                        "payment_id": payment_id,
                        "amount_usd": str(deposit.amount_usd),
                        "confirmed_usd": str(credit_amount),
                        "currency": deposit.crypto_currency,
                        "wallet_id": wallet.id,
                    },
                )

                update_fields["credited"]     = True
                update_fields["credited_at"]  = timezone.now()
                update_fields["confirmed_at"] = timezone.now()

        elif payment_status == Deposit.STATUS_PARTIALLY_PAID:
            # Partial payment: do NOT credit. Log the raw provider-reported
            # crypto amount (NOT labeled as USD/confirmed) for support triage —
            # actually_paid is denominated in pay_currency, never USD.
            logger.warning(
                "[callback] PARTIAL PAYMENT deposit_id=%d requested_usd=%s "
                "actually_paid_raw=%s pay_currency=%s — NOT credited, pending support review",
                deposit.id, deposit.amount_usd,
                data.get("actually_paid"), deposit.crypto_currency,
            )

        elif payment_status == Deposit.STATUS_CONFIRMING:
            # Funds on-chain but not yet final — show as pending in wallet.
            # Only increment if the deposit was NOT already in confirming state;
            # duplicate confirming IPNs must not double-increment pending_balance.
            if deposit.status != Deposit.STATUS_CONFIRMING:
                from django.db.models import F
                from .models import Wallet as WalletModel
                wallet, _ = get_or_create_wallet(deposit.user)
                WalletModel.objects.filter(pk=wallet.pk).update(
                    pending_balance=F("pending_balance") + deposit.amount_usd
                )
                logger.info(
                    "[callback] status → confirming deposit_id=%d — pending_balance +%s",
                    deposit.id, deposit.amount_usd,
                )
            else:
                logger.info(
                    "[callback] confirming IPN duplicate deposit_id=%d — pending_balance unchanged",
                    deposit.id,
                )

        else:
            logger.info(
                "[callback] status update deposit_id=%d %s → %s (no credit)",
                deposit.id, deposit.status, payment_status,
            )

        Deposit.objects.filter(pk=deposit.pk).update(**update_fields)

    # Send confirmation email outside the atomic block so a queuing failure
    # never rolls back the credit.  update_fields["credited"] is True only when
    # this callback is the one that just credited the deposit for the first time;
    # duplicate IPNs return before reaching here via the idempotency gate above.
    if update_fields.get("credited"):
        try:
            from .deposit_emails import send_deposit_confirmed_email
            send_deposit_confirmed_email(deposit)
        except Exception as mail_exc:
            logger.warning(
                "[callback] deposit email failed deposit_id=%d: %s",
                deposit.id, mail_exc,
            )

    return JsonResponse({"ok": True})


# ── Payment status page (on-platform) ────────────────────────────────────────

@login_required
def deposit_status_view(request, deposit_id):
    """
    Show the on-platform payment page for a specific deposit.
    Includes crypto address, amount, expiry, and live-polling status banner.
    """
    deposit = Deposit.objects.filter(pk=deposit_id, user=request.user).select_related("challenge_product").first()
    if not deposit:
        return redirect("simulator:deposit_history")

    wallet, _ = get_or_create_wallet(request.user)

    is_final = deposit.credited or deposit.status in (
        Deposit.STATUS_FAILED, Deposit.STATUS_EXPIRED, Deposit.STATUS_REFUNDED
    )
    is_challenge = bool(deposit.challenge_product_id)

    account_id  = None
    account_url = None
    if is_challenge and deposit.credited:
        account_id = deposit.challenge_enrollments.values_list("phase1_account_id", flat=True).first()
        if account_id:
            account_url = reverse("simulator:dashboard_account", args=[account_id])

    return render(request, "simulator/deposit_status.html", {
        "deposit":           deposit,
        "wallet":            wallet,
        "is_final":          is_final,
        "active_section":    "deposit",
        "is_challenge":      is_challenge,
        "challenge_product": deposit.challenge_product,
        "account_id":        account_id,
        "account_url":       account_url,
    })


@login_required
def deposit_status_json(request, deposit_id):
    """
    Lightweight JSON endpoint polled by the payment status page every 5 s.
    Returns: status, credited, pay_address, pay_amount, wallet_balance
    """
    deposit = Deposit.objects.filter(pk=deposit_id, user=request.user).select_related("challenge_product").first()
    if not deposit:
        return JsonResponse({"error": "not found"}, status=404)

    logger.debug(
        "[poll] deposit_id=%d user=%s status=%s credited=%s",
        deposit.id, request.user.username, deposit.status, deposit.credited,
    )

    # Refresh from NP if still active and has a payment_id
    if (
        not deposit.credited
        and deposit.nowpayments_payment_id
        and deposit.status not in (
            Deposit.STATUS_EXPIRED, Deposit.STATUS_FAILED, Deposit.STATUS_REFUNDED
        )
    ):
        try:
            np_data = _np.get_payment_status(deposit.nowpayments_payment_id)
            new_status = np_data.get("payment_status", deposit.status)
            if new_status != deposit.status:
                logger.info(
                    "[poll] status change deposit_id=%d %s → %s",
                    deposit.id, deposit.status, new_status,
                )
                Deposit.objects.filter(pk=deposit.pk).update(status=new_status)
                deposit.status = new_status
        except Exception as exc:
            logger.debug("[poll] NP fetch error deposit_id=%d: %s", deposit_id, exc)

    wallet, _ = get_or_create_wallet(request.user)

    is_challenge = bool(deposit.challenge_product_id)
    challenge_name = deposit.challenge_product.name if is_challenge else ""
    account_id  = None
    account_url = None
    if is_challenge and deposit.credited:
        account_id = deposit.challenge_enrollments.values_list("phase1_account_id", flat=True).first()
        if account_id:
            account_url = reverse("simulator:dashboard_account", args=[account_id])

    return JsonResponse({
        "status":          deposit.status,
        "credited":        deposit.credited,
        "amount_usd":      str(deposit.amount_usd),
        "pay_address":     deposit.pay_address or "",
        "pay_amount":      str(deposit.pay_amount) if deposit.pay_amount else "",
        "crypto_currency": deposit.crypto_currency.upper(),
        "wallet_balance":  str(wallet.available_balance),
        "is_challenge":    is_challenge,
        "challenge_name":  challenge_name,
        "account_id":      account_id,
        "account_url":     account_url,
    })


@login_required
def deposit_history_view(request):
    wallet, _ = get_or_create_wallet(request.user)
    from itertools import chain
    from .wallet_practice import practice_funds

    deposits = Deposit.objects.filter(user=request.user)
    practice_deposits = list(wallet.practice_deposits.all())
    if practice_deposits:
        deposits = sorted(chain(deposits, practice_deposits),
                          key=lambda row: getattr(row, "created_at", None) or row.credited_at, reverse=True)
    return render(request, "simulator/deposit_history.html", {
        "practice_funds": practice_funds(wallet),
        "wallet":         wallet,
        "deposits":       deposits,
        "active_section": "deposit_history",
    })


@login_required
def wallet_balance_json(request):
    wallet, _ = get_or_create_wallet(request.user)
    pending = Deposit.objects.filter(
        user=request.user, credited=False
    ).exclude(
        status__in=["failed", "expired", "refunded"]
    ).aggregate(total=Sum("amount_usd"))["total"] or Decimal("0")
    data = {"balance": str(wallet.available_balance), "pending": str(pending)}
    if request.GET.get("summary") == "1":
        from django.template.loader import render_to_string
        from .wallet_practice import practice_funds
        data["summary_html"] = render_to_string("simulator/wallet_amount.html", {
            "account_summary": request.GET.get("view") == "accounts",
            "cash": wallet.available_balance, "practice_funds": practice_funds(wallet),
        }, request=request)
    response = JsonResponse(data)
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def np_diagnostics_view(request):
    """
    Superuser-only: verify API key, connectivity, and currency code mapping.
    GET /api/np-check/
    """
    if not request.user.is_superuser:
        return JsonResponse({"error": "forbidden"}, status=403)
    result = _np.api_status()
    logger.info("[NP-diag] %s", json.dumps(result, indent=2))
    return JsonResponse(result, json_dumps_params={"indent": 2})


@login_required
def np_supported_currencies_view(request):
    """
    Returns our CURRENCY_MAP with each code's NP support status.
    Uses the 30-min cached NP currencies list.
    GET /api/np-supported-currencies/
    """
    if not request.user.is_staff:
        return JsonResponse({"error": "forbidden"}, status=403)

    force = request.GET.get("refresh") == "1"
    try:
        live = set(_np.get_available_currencies(force_refresh=force))
        status_map = {
            db_key: {
                "np_code":   np_code,
                "label":     label,
                "supported": np_code in live,
            }
            for db_key, (np_code, label) in CURRENCY_MAP.items()
        }
        return JsonResponse({
            "our_currencies": status_map,
            "total_np_currencies": len(live),
            "cache_ttl_seconds": _np._NP_CURRENCIES_CACHE_TTL,
        }, json_dumps_params={"indent": 2})
    except Exception as exc:
        logger.error("[NP] np_supported_currencies_view error: %s", exc)
        return JsonResponse({"error": str(exc)}, status=502)

# ── Crypto Withdrawal ─────────────────────────────────────────────────────────

class _PendingWithdrawalExists(Exception):
    """Raised inside the atomic block when a PENDING withdrawal already exists."""


class _BelowMinimumWithdrawal(Exception):
    """WITHDRAWAL-POLICY-CORRECTION-02 — raised inside the atomic block when
    final_amount < Decimal("20"), the Owner-locked policy floor. Distinct
    from InsufficientFunds: a user with $19.99 available is not short of
    funds, they're below the minimum. Authoritative for BOTH manual amount
    entry and Withdraw All — both converge on final_amount in _finalize()
    before this check runs."""


class _PendingFundedPayoutExists(Exception):
    """Raised inside the atomic block when a pending/approved funded payout already exists."""


@login_required
@rate_limit("funded_payout", limit=3, window=300, by="user")
def funded_payout_request_view(request):
    """
    POST /funded/payout/request/  — create a FundedPayoutRequest (status=pending).

    H.1: compliance + eligibility gates only. No funds move here.
    Admin approval flows are H.2 (FUNDED_SIM) and H.3 (FUNDED_INTERNAL).

    Double-request prevention:
      funded_account is locked with select_for_update() before the pending-guard
      check, so concurrent requests for the same enrollment serialize on the lock.
    """
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "Method not allowed."}, status=405)

    # ── Resolve enrollment ────────────────────────────────────────────────────
    try:
        enrollment_id = int(request.POST.get("enrollment_id", ""))
    except (TypeError, ValueError):
        return JsonResponse({"ok": False, "error": "enrollment_id inválido."}, status=400)

    try:
        enrollment = (
            ChallengeEnrollment.objects
            .select_related("product", "funded_account", "funded_config")
            .get(pk=enrollment_id, user=request.user)
        )
    except ChallengeEnrollment.DoesNotExist:
        return JsonResponse({"ok": False, "error": "Enrollment no encontrado."}, status=404)

    if enrollment.status != ChallengeEnrollment.ST_FUNDED:
        return JsonResponse(
            {"ok": False, "error": "El enrollment no está en estado FUNDED."},
            status=400,
        )

    funded_account = enrollment.funded_account
    if funded_account is None:
        return JsonResponse({"ok": False, "error": "No hay cuenta fondeada asociada."}, status=400)

    try:
        fc = enrollment.funded_config
    except FundedConfig.DoesNotExist:
        return JsonResponse({"ok": False, "error": "No hay configuración fondeada."}, status=400)

    # ── Compliance gates: email → terms → 2FA → KYC ──────────────────────────
    if not _is_email_verified(request.user):
        return JsonResponse({"ok": False, "error": _EMAIL_GATE_MSG}, status=403)

    if not _has_accepted_terms(request.user):
        return JsonResponse({"ok": False, "error": _TERMS_GATE_MSG}, status=403)

    from .models import TOTPDevice
    from .two_factor import verify_totp as _verify_totp

    _has_device = TOTPDevice.objects.filter(user=request.user, confirmed=True).exists()
    if not _has_device:
        return JsonResponse(
            {"ok": False, "error": "Debes activar 2FA antes de solicitar un payout fondeado."},
            status=403,
        )
    otp_code = request.POST.get("otp_code", "").strip()
    if not _verify_totp(request.user, otp_code):
        security_log(
            "funded_payout.2fa_failed",
            username=request.user.username,
            user_id=request.user.pk,
        )
        return JsonResponse(
            {"ok": False, "error": "Código 2FA incorrecto. Verifica tu app y vuelve a intentarlo."},
            status=403,
        )

    try:
        kyc_approved = request.user.kyc_profile.status == KYCProfile.STATUS_APPROVED
    except KYCProfile.DoesNotExist:
        kyc_approved = False
    if not kyc_approved:
        return JsonResponse({"ok": False, "error": _KYC_GATE_MSG}, status=403)

    # ── Eligibility gates ─────────────────────────────────────────────────────
    funded_account.refresh_from_db()

    if funded_account.status != TradingAccount.STATUS_ACTIVE:
        return JsonResponse(
            {"ok": False, "error": "La cuenta fondeada está suspendida. El payout está bloqueado."},
            status=400,
        )

    _ZERO    = Decimal("0")
    _PENNY   = Decimal("0.01")
    _HUNDRED = Decimal("100")

    balance      = Decimal(str(funded_account.balance))
    initial      = Decimal(str(funded_account.initial_balance or funded_account.balance))
    cycle_profit = max(_ZERO, balance - initial)

    min_payout = Decimal(str(fc.min_payout_usd))
    if cycle_profit < min_payout:
        return JsonResponse(
            {
                "ok":    False,
                "error": (
                    f"El profit del ciclo (${cycle_profit:,.2f}) es menor al mínimo requerido "
                    f"(${min_payout:,.2f})."
                ),
            },
            status=400,
        )

    trading_days = (
        Trade.objects.filter(account=funded_account, closed_at__isnull=False)
        .dates("closed_at", "day")
        .count()
    )
    if trading_days < fc.min_trading_days:
        return JsonResponse(
            {
                "ok":    False,
                "error": (
                    f"Días de trading insuficientes: {trading_days} de "
                    f"{fc.min_trading_days} requeridos."
                ),
            },
            status=400,
        )

    # ── FUNDED_INTERNAL: require crypto destination ───────────────────────────
    crypto_currency = ""
    wallet_address  = ""
    if fc.funded_type == FundedConfig.FUNDED_INTERNAL:
        from .currencies import WITHDRAWAL_CHOICES as _WC
        _valid = {c[0] for c in _WC}
        crypto_currency = request.POST.get("crypto_currency", "").strip()
        wallet_address  = request.POST.get("wallet_address",  "").strip()
        if crypto_currency not in _valid:
            return JsonResponse(
                {"ok": False, "error": "crypto_currency inválido para cuenta FUNDED_INTERNAL."},
                status=400,
            )
        if not wallet_address:
            return JsonResponse(
                {"ok": False, "error": "wallet_address es requerido para cuenta FUNDED_INTERNAL."},
                status=400,
            )

    # ── Compute split (all Decimal, no float) ────────────────────────────────
    split_pct  = Decimal(str(fc.profit_split_pct))
    trader_cut = (cycle_profit * split_pct / _HUNDRED).quantize(_PENNY)
    broker_cut = (cycle_profit - trader_cut).quantize(_PENNY)

    # ── Atomic: lock funded_account + duplicate guard + create FPR ───────────
    # BBOOK-CLOSE-02 (F-01) — fpr_one_active_request_per_enrollment (migration
    # 0095) is the real, DB-level barrier; select_for_update()+.exists() above
    # remains the fast, no-op-in-the-normal-case path. A legitimate race that
    # somehow reaches .create() concurrently is a normal, expected outcome —
    # not a server error — so it must resolve to the same graceful 409 as the
    # application-level check, never an unhandled 500.
    from django.db import IntegrityError

    try:
        with transaction.atomic():
            TradingAccount.objects.select_for_update().get(pk=funded_account.pk)

            if FundedPayoutRequest.objects.filter(
                enrollment=enrollment,
                status__in=[FundedPayoutRequest.ST_PENDING, FundedPayoutRequest.ST_APPROVED],
            ).exists():
                raise _PendingFundedPayoutExists()

            fpr = FundedPayoutRequest.objects.create(
                enrollment=enrollment,
                funded_account=funded_account,
                funded_config=fc,
                user=request.user,
                cycle_profit=cycle_profit,
                trader_cut=trader_cut,
                broker_cut=broker_cut,
                profit_split_pct=split_pct,
                balance_snapshot=balance,
                initial_balance_snapshot=initial,
                funded_type=fc.funded_type,
                crypto_currency=crypto_currency,
                wallet_address=wallet_address,
                status=FundedPayoutRequest.ST_PENDING,
            )

    except (_PendingFundedPayoutExists, IntegrityError):
        return JsonResponse(
            {
                "ok":    False,
                "error": "Ya existe una solicitud de payout pendiente o aprobada para este enrollment.",
            },
            status=409,
        )

    security_log(
        "funded_payout.requested",
        level="info",
        user_id=request.user.pk,
        username=request.user.username,
        fpr_id=fpr.pk,
        trader_cut=str(trader_cut),
        funded_type=fc.funded_type,
    )

    return JsonResponse({"ok": True, "id": fpr.pk}, status=201)


@login_required
@rate_limit("withdraw", limit=5, window=60, by="user")
def withdraw_view(request):
    """
    GET  /withdraw/  — show withdrawal form with wallet balance + verified wallets.
    POST /withdraw/  — validate + create a WithdrawalEmailOTPChallenge
                        (purpose=WITHDRAWAL) with the congealed payload,
                        email the code, redirect to /withdraw/otp/.

    WITHDRAWAL-SECURITY-EXTENSION-01 — step 1 of 2. No WithdrawalRequest is
    created here and no wallet debit happens here; both happen only after a
    successful OTP verification (withdraw_otp_verify_view), built
    exclusively from the challenge's frozen payload (see Design Lock
    rule 3 / sections G-H) — never from data resubmitted at that second step.
    """
    wallet, _ = get_or_create_wallet(request.user)
    error = None

    try:
        kyc_approved = request.user.kyc_profile.status == KYCProfile.STATUS_APPROVED
    except KYCProfile.DoesNotExist:
        kyc_approved = False

    daily_used     = _get_daily_withdrawal_used(request.user)

    if request.method == "POST":
        form = WithdrawForm(request.POST, user=request.user)
        if form.is_valid():
            from .luma_pilot import allowed, amount_allowed
            if not allowed(request.user) or not amount_allowed((wallet.available_balance if form.cleaned_data.get('withdraw_all') else form.cleaned_data.get('amount_usd'))):
                messages.error(request, 'Retiro fuera del ensayo interno habilitado (máximo 25 USD).')
                return redirect('simulator:withdraw')
            # ── Compliance gates (email → terms → 2FA → KYC) — SAME order as before ──
            if not _is_email_verified(request.user):
                error = _EMAIL_GATE_MSG
            elif not _has_accepted_terms(request.user):
                error = _TERMS_GATE_MSG

            # ── 2FA gate — checked before any financial operation ──────────────
            if not error:
                from .models import TOTPDevice
                from .two_factor import verify_totp as _verify_totp
                _has_device = TOTPDevice.objects.filter(
                    user=request.user, confirmed=True
                ).exists()
                if not _has_device:
                    error = "Debes activar 2FA (autenticación de dos factores) antes de solicitar retiros."
                else:
                    _otp_code = request.POST.get("otp_code", "").strip()
                    if not _verify_totp(request.user, _otp_code):
                        security_log("withdrawal.2fa_failed",
                                     username=request.user.username, user_id=request.user.pk)
                        error = "Código 2FA incorrecto. Verifica tu app y vuelve a intentarlo."

            # ── KYC gate — identity must be approved before any financial operation ──
            if not error and not kyc_approved:
                error = _KYC_GATE_MSG

            withdraw_all = False
            if error:
                pass  # fall through to re-render form with error
            else:
                withdraw_all    = form.cleaned_data["withdraw_all"]
                amount_usd      = form.cleaned_data.get("amount_usd")
                crypto_currency = form.cleaned_data["crypto_currency"]
                verified_wallet = form.cleaned_data.get("verified_wallet")

                if verified_wallet is None:
                    error = "Selecciona una wallet verificada de destino."

            # WITHDRAWAL-POLICY-CORRECTION-02 — Owner-locked minimum
            # withdrawal floor: USD 20, no daily cap, no maximum cap.
            # WithdrawForm.amount_usd's own min_value=Decimal("20")
            # already covers manual entry here. The only path that
            # doesn't submit an amount_usd validated by that field is
            # Withdraw All (below) — checked explicitly against the
            # same floor for early UX/advisory purposes only. The
            # authoritative, unbypassable gate for BOTH paths is the
            # final_amount < Decimal("20") check inside _finalize()
            # (withdraw_otp_verify_view) — this early check cannot
            # catch balance dropping below $20 between challenge
            # creation and OTP verification; that race is exactly
            # what the authoritative gate exists for.
            if not error and not withdraw_all and wallet.available_balance < amount_usd:
                error = f"Balance insuficiente. Disponible: ${wallet.available_balance:,.2f}"

            if not error and withdraw_all and wallet.available_balance <= 0:
                error = "No tienes balance disponible para retirar."

            if not error and withdraw_all and wallet.available_balance < Decimal("20"):
                error = "El monto mínimo de retiro es $20.00 USD."

            # ── Early advisory guard — the authoritative check happens again,
            # under lock, at OTP-verify time (withdraw_otp_verify_view) ──────────
            if not error and WithdrawalRequest.objects.filter(
                user=request.user, status=WithdrawalRequest.STATUS_PENDING,
            ).exists():
                error = (
                    "Ya tienes un retiro pendiente. "
                    "Espera a que sea procesado antes de solicitar otro."
                )

            if not error:
                asset, network = ASSET_NETWORK_BY_CURRENCY[crypto_currency]
                try:
                    challenge, code = create_otp_challenge(
                        request.user,
                        purpose=WithdrawalEmailOTPChallenge.PURPOSE_WITHDRAWAL,
                        asset=asset, network=network,
                        wallet_address=verified_wallet.address,
                        amount_usd=(amount_usd if not withdraw_all else wallet.available_balance),
                        withdraw_all=withdraw_all,
                    )
                except ActiveChallengeExists:
                    error = (
                        "Ya tienes una verificación de retiro en curso. "
                        "Complétala o espera a que expire antes de solicitar otra."
                    )
                else:
                    try:
                        send_withdrawal_otp_email(challenge, code)
                    except Exception as mail_exc:
                        logger.warning(
                            "[withdraw] OTP email failed challenge=%d: %s", challenge.id, mail_exc,
                        )
                    log_audit(
                        request, EV_WITHDRAW_OTP_CHALLENGE_CREATED,
                        f"Withdrawal OTP challenge #{challenge.id} created for user {request.user.username}",
                        detail={
                            "challenge_id": challenge.id,
                            "asset": asset, "network": network,
                            "withdraw_all": withdraw_all,
                            "amount_usd": str(challenge.amount_usd),
                        },
                    )
                    request.session["withdraw_otp_challenge_id"] = challenge.id
                    return redirect("simulator:withdraw_otp_verify")
    else:
        form = WithdrawForm(user=request.user)

    wallet.refresh_from_db()
    daily_used = _get_daily_withdrawal_used(request.user)
    from .models import TOTPDevice as _TD
    _totp_enabled = _TD.objects.filter(user=request.user, confirmed=True).exists()
    from .readiness import get_user_readiness as _get_readiness
    _readiness = _get_readiness(request.user)

    has_verified_wallet = any(
        get_active_wallet(request.user, asset=a, network=n) is not None
        for a, n in ASSET_NETWORK_BY_CURRENCY.values()
    )

    return render(request, "simulator/withdraw.html", {
        "form":                form,
        "wallet":              wallet,
        "error":               error,
        "kyc_approved":        kyc_approved,
        "daily_used":          daily_used,
        "totp_enabled":        _totp_enabled,
        "readiness":           _readiness,
        "has_verified_wallet": has_verified_wallet,
        "active_section":      "withdraw",
    })


@login_required
@rate_limit("withdraw_otp_verify", limit=10, window=60, by="user")
def withdraw_otp_verify_view(request):
    """
    GET  /withdraw/otp/  — show the pending challenge summary + code form.
    POST /withdraw/otp/  — verify the code; on success, create the
                            WithdrawalRequest from the challenge's frozen
                            payload + debit_wallet(), inside the SAME atomic
                            block that also marks the challenge USED
                            (Design Lock sections G/H). Carries ONLY
                            {challenge_id, code} — amount/asset/network/
                            address can never be changed here.

    If the code was already verified in a previous request but finalization
    (debit+create) failed for some reason (e.g. the pending-withdrawal guard
    raced), this view retries finalization directly on GET/resend — it does
    NOT ask for the code again, since the challenge is already VERIFIED.
    """
    challenge_id = request.session.get("withdraw_otp_challenge_id")
    challenge = None
    if challenge_id:
        challenge = WithdrawalEmailOTPChallenge.objects.filter(
            pk=challenge_id, user=request.user,
            purpose=WithdrawalEmailOTPChallenge.PURPOSE_WITHDRAWAL,
        ).first()

    # WITHDRAWAL-OTP-STALE-PENDING-FIX-02 — a challenge that's PENDING
    # only by a stale DB row (expired by clock, never resubmitted since)
    # must not be shown as if it were still awaiting a code. Normalize
    # first; the existing status check right below already redirects
    # cleanly back to /withdraw/ once this flips it out of PENDING — no
    # new branch needed.
    if challenge is not None:
        expire_if_stale(challenge)

    if challenge is None or challenge.status not in (
        WithdrawalEmailOTPChallenge.STATUS_PENDING, WithdrawalEmailOTPChallenge.STATUS_VERIFIED,
    ):
        request.session.pop("withdraw_otp_challenge_id", None)
        return redirect("simulator:withdraw")

    def _finalize(verified_challenge):
        """Create WithdrawalRequest + debit_wallet() from the frozen payload."""
        wallet, _ = get_or_create_wallet(request.user)
        try:
            with transaction.atomic():
                wallet_locked = Wallet.objects.select_for_update().get(pk=wallet.id)

                # Re-read both authorizations in the same transaction as the debit.
                # The prior KYC decision may have changed since the email was sent.
                verified_challenge = WithdrawalEmailOTPChallenge.objects.select_for_update().filter(
                    pk=verified_challenge.pk, user=request.user,
                    purpose=WithdrawalEmailOTPChallenge.PURPOSE_WITHDRAWAL,
                    status=WithdrawalEmailOTPChallenge.STATUS_VERIFIED,
                ).first()
                if verified_challenge is None:
                    request.session.pop("withdraw_otp_challenge_id", None)
                    return None, "Vuelve a iniciar la solicitud de retiro."
                current_kyc = KYCProfile.objects.select_for_update().only("status").filter(
                    user=request.user,
                ).first()
                if not current_kyc or not current_kyc.is_approved:
                    verified_challenge.status = WithdrawalEmailOTPChallenge.STATUS_EXPIRED
                    verified_challenge.save(update_fields=["status"])
                    request.session.pop("withdraw_otp_challenge_id", None)
                    return None, _KYC_GATE_MSG

                if WithdrawalRequest.objects.filter(
                    user=request.user, status=WithdrawalRequest.STATUS_PENDING,
                ).exists():
                    raise _PendingWithdrawalExists()

                if verified_challenge.withdraw_all:
                    final_amount = wallet_locked.available_balance
                else:
                    final_amount = verified_challenge.amount_usd

                if final_amount is None or final_amount <= 0:
                    raise InsufficientFunds(f"Wallet #{wallet_locked.id}: nothing available to withdraw.")

                # WITHDRAWAL-POLICY-CORRECTION-02 — authoritative policy
                # floor. Runs for BOTH manual amount entry and Withdraw
                # All (both already converge on final_amount above), under
                # the same select_for_update() lock as the balance read —
                # catches the case where available_balance dropped below
                # $20 between challenge creation and OTP verification,
                # which the early advisory check in withdraw_view cannot.
                if final_amount < Decimal("20"):
                    raise _BelowMinimumWithdrawal()

                from .luma_pilot import allowed, amount_allowed
                if not allowed(request.user) or not amount_allowed(final_amount):
                    raise ValueError('Retiro fuera del ensayo interno habilitado.')
                crypto_currency = CURRENCY_BY_ASSET_NETWORK[(verified_challenge.asset, verified_challenge.network)]
                if crypto_currency != 'usdttrc20':
                    raise ValueError('El ensayo admite únicamente USDT TRC20.')
                required_approvals = 2 if final_amount > Decimal("1000") else 1

                # WITHDRAWAL-ECONOMICS-01 — resolve + snapshot the commercial
                # fee from the CURRENT WithdrawalFeeConfig, once, here, inside
                # the same atomic block as the gross debit. Never recomputed
                # after this point — a later change to WithdrawalFeeConfig
                # has zero retroactive effect on this WithdrawalRequest.
                from .withdrawal_economics import calculate_withdrawal_fee
                fee_rate, fee_amount, net_amount = calculate_withdrawal_fee(final_amount)
                if fee_rate != Decimal('1.50'):
                    raise ValueError('La tarifa de retiro cambió; requiere revisar el acuerdo con Luma.')
                from types import SimpleNamespace
                from .payout_routing import new_withdrawal_adapter
                new_withdrawal_adapter(SimpleNamespace(user=request.user)).estimate(net_amount, crypto_currency)

                debit_tx = debit_wallet(
                    wallet_locked.id,
                    final_amount,
                    WalletTransaction.TX_WITHDRAW,
                    note=(
                        f"Retiro #{crypto_currency.upper()} → "
                        f"{verified_challenge.wallet_address[:16]}… (pendiente)"
                    ),
                    initiated_by=request.user,
                )
                wr = WithdrawalRequest.objects.create(
                    user=request.user,
                    amount_usd=final_amount,
                    crypto_currency=crypto_currency,
                    wallet_address=verified_challenge.wallet_address,
                    status=WithdrawalRequest.STATUS_PENDING,
                    debit_tx=debit_tx,
                    otp_challenge=verified_challenge,
                    required_approvals=required_approvals,
                    fee_rate=fee_rate,
                    fee_amount=fee_amount,
                    net_amount=net_amount,
                )
                mark_challenge_used(verified_challenge)
        except _PendingWithdrawalExists:
            return None, (
                "Ya tienes un retiro pendiente. "
                "Espera a que sea procesado antes de solicitar otro."
            )
        except InsufficientFunds:
            return None, "Balance insuficiente."
        except _BelowMinimumWithdrawal:
            return None, "El monto mínimo de retiro es $20.00 USD."
        except Exception as exc:
            logger.error(
                "[withdraw_otp] failed to create WithdrawalRequest user=%s challenge=%d: %s",
                request.user.username, verified_challenge.id, exc, exc_info=True,
            )
            return None, "Error al procesar la solicitud. Intenta de nuevo."

        logger.info(
            "[withdraw_otp] created wr_id=%d user=%s amount_usd=%s currency=%s required_approvals=%d",
            wr.id, request.user.username, final_amount, crypto_currency, required_approvals,
        )
        log_audit(
            request, EV_WITHDRAW_REQUEST,
            f"Withdrawal #{wr.id} requested — ${final_amount} {crypto_currency.upper()}",
            detail={
                "withdrawal_id":  wr.id,
                "amount_usd":     str(final_amount),
                "currency":       crypto_currency,
                "wallet_address": verified_challenge.wallet_address,
                "debit_tx_id":    debit_tx.id,
                "challenge_id":   verified_challenge.id,
                "required_approvals": required_approvals,
            },
        )
        log_audit(
            request, EV_WITHDRAW_OTP_VERIFIED,
            f"Withdrawal OTP challenge #{verified_challenge.id} verified",
            detail={"challenge_id": verified_challenge.id, "withdrawal_id": wr.id},
        )

        _masked_addr = _mask_wallet(verified_challenge.wallet_address)
        try:
            from .withdrawal_emails import send_withdrawal_status_email, EVENT_REQUESTED
            send_withdrawal_status_email(wr, EVENT_REQUESTED)
        except Exception as mail_exc:
            logger.warning("[withdraw_otp] user confirmation email failed wr=%d: %s", wr.id, mail_exc)

        try:
            from .tasks import send_email_async as _send_email
            _admin_email = settings.ADMINS[0][1] if settings.ADMINS else None
            if _admin_email:
                _send_email.delay(
                    subject=f"[Admin] Nueva solicitud de retiro #{wr.id} — ${final_amount}",
                    message=(
                        f"Usuario:    {request.user.username} ({request.user.email})\n"
                        f"Monto:      ${final_amount} USD\n"
                        f"Moneda:     {crypto_currency.upper()}\n"
                        f"Dirección:  {_masked_addr}\n"
                        f"WR ID:      #{wr.id}\n"
                        f"Aprobaciones requeridas: {required_approvals}\n\n"
                        f"Revisar en el panel de administración."
                    ),
                    recipient_list=[_admin_email],
                )
        except Exception as mail_exc:
            logger.warning("[withdraw_otp] admin notification email failed wr=%d: %s", wr.id, mail_exc)

        # WITHDRAWAL-POLICY-CORRECTION-01 — withdrawals <=$1,000 are
        # AUTO-AUTHORIZED: the user already satisfied KYC + TOTP + email
        # OTP + verified/ACTIVE wallet + cooldown + balance checks above,
        # which IS the authorization — no staff review is required or
        # implied. EV_WITHDRAW_AUTO_AUTHORIZED is the semantic record of
        # that fact, logged once here regardless of what happens next.
        # required_approvals==2 rows are untouched — they stay pending for
        # the existing admin dual-approval flow (admin.py), exactly as before.
        if required_approvals == 1:
            log_audit(
                request, EV_WITHDRAW_AUTO_AUTHORIZED,
                f"Withdrawal #{wr.id} auto-authorized by user controls — ${final_amount}",
                detail={
                    "withdrawal_id": wr.id,
                    "authorization_method": "kyc+totp+email_otp+verified_wallet",
                    "amount_usd": str(final_amount),
                },
            )
            from .payout_orchestrator import (
                submit_withdrawal_to_provider, EstimateFailed, WithdrawalAlreadyClaimed,
            )
            from .payout_routing import new_withdrawal_adapter
            from .payout_state_machine import ActivePayoutAttemptExists
            payout_cb_url = request.build_absolute_uri(
                reverse("simulator:withdraw_payout_callback")
            )
            try:
                # actor=None — this is an operational submission triggered by
                # the user's own already-completed authorization, never a
                # staff approval. See payout_orchestrator's EV_WITHDRAW_APPROVED
                # fallback label ("system (auto-authorized)") for the same
                # discipline applied downstream.
                submit_withdrawal_to_provider(
                    wr, adapter=new_withdrawal_adapter(wr), actor=None,
                    callback_url=payout_cb_url, request=request,
                )
            except (WithdrawalAlreadyClaimed, ActivePayoutAttemptExists) as exc:
                logger.warning(
                    "[withdraw_otp] auto-submit skipped wr=%d — %s", wr.id, exc,
                )
            except EstimateFailed as exc:
                logger.error(
                    "[withdraw_otp] auto-submit estimate failed wr=%d: %s", wr.id, exc,
                )
            except Exception as exc:
                logger.error(
                    "[withdraw_otp] auto-submit failed unexpectedly wr=%d: %s",
                    wr.id, exc, exc_info=True,
                )
            # In every case above, wr already exists and is correctly
            # accounted for (debited atomically at creation) — the user
            # proceeds to withdraw_history normally regardless of the
            # submission outcome; an admin can retry via
            # retry_auto_authorized_payout if the submission never reached
            # the provider (wr.status stays PENDING in that case only).

        return wr, None

    error = None
    resend_msg = None

    if challenge.status == WithdrawalEmailOTPChallenge.STATUS_VERIFIED:
        wr, err = _finalize(challenge)
        if wr is not None:
            request.session.pop("withdraw_otp_challenge_id", None)
            return redirect("simulator:withdraw_history")
        error = err

    elif request.method == "POST":
        if request.POST.get("action") == "resend":
            try:
                _, _code = resend_challenge(challenge)
            except ResendCooldownActive as exc:
                error = f"Espera {exc.retry_after_seconds}s antes de reenviar el código."
            except ChallengeNotVerifiable:
                error = "Este challenge ya no admite reenvío."
            else:
                try:
                    send_withdrawal_otp_email(challenge, _code)
                except Exception as mail_exc:
                    logger.warning(
                        "[withdraw_otp] resend email failed challenge=%d: %s", challenge.id, mail_exc,
                    )
                resend_msg = "Código reenviado — revisa tu email."
        else:
            form = WithdrawOTPVerifyForm(request.POST)
            if form.is_valid() and form.cleaned_data["challenge_id"] == challenge.id:
                code = form.cleaned_data["code"]
                try:
                    verified_challenge = verify_otp_challenge(challenge.id, code, user=request.user)
                except ChallengeNotFound:
                    request.session.pop("withdraw_otp_challenge_id", None)
                    return redirect("simulator:withdraw")
                except ChallengeExpired:
                    error = "El código expiró. Vuelve a iniciar la solicitud de retiro."
                except ChallengeLocked:
                    log_audit(
                        request, EV_WITHDRAW_OTP_LOCKED,
                        f"Withdrawal OTP challenge #{challenge.id} locked (max attempts)",
                        detail={"challenge_id": challenge.id},
                    )
                    error = "Demasiados intentos incorrectos. Vuelve a iniciar la solicitud de retiro."
                except InvalidCode:
                    log_audit(
                        request, EV_WITHDRAW_OTP_FAILED,
                        f"Wrong OTP code for challenge #{challenge.id}",
                        detail={"challenge_id": challenge.id},
                    )
                    error = "Código incorrecto."
                except ChallengeNotVerifiable:
                    error = "Este challenge ya no es válido."
                else:
                    wr, err = _finalize(verified_challenge)
                    if wr is not None:
                        request.session.pop("withdraw_otp_challenge_id", None)
                        return redirect("simulator:withdraw_history")
                    error = err
            else:
                error = "Formulario inválido."

    can_resend_now, resend_wait = can_resend(challenge)
    form = WithdrawOTPVerifyForm(initial={"challenge_id": challenge.id})
    return render(request, "simulator/withdraw_otp_verify.html", {
        "challenge":      challenge,
        "form":           form,
        "error":          error,
        "resend_msg":     resend_msg,
        "can_resend_now": can_resend_now,
        "resend_wait":    resend_wait,
        "active_section": "withdraw",
    })


@login_required
def withdraw_history_view(request):
    wallet, _   = get_or_create_wallet(request.user)
    # WITHDRAWAL-E2E-02G FASE B — prefetch so the template can read each
    # withdrawal's PayoutAttempt (confirmed_amount/tx_hash) without an
    # extra query per row.
    withdrawals = WithdrawalRequest.objects.filter(user=request.user).prefetch_related("payout_attempts")
    return render(request, "simulator/withdraw_history.html", {
        "wallet":         wallet,
        "withdrawals":    withdrawals,
        "active_section": "withdraw_history",
    })


# ─────────────────────────────────────────────
# WITHDRAWAL-SECURITY-EXTENSION-01 — VerifiedWithdrawalWallet registration
# ─────────────────────────────────────────────

@login_required
def withdrawal_wallets_view(request):
    """GET /withdraw/wallets/ — list the user's verified/pending/deactivated wallets."""
    for asset, network in ASSET_NETWORK_BY_CURRENCY.values():
        get_active_wallet(request.user, asset=asset, network=network)  # lazy activation sweep
    wallets = VerifiedWithdrawalWallet.objects.filter(user=request.user).order_by("-created_at")
    return render(request, "simulator/withdrawal_wallets.html", {
        "wallets": wallets,
        "active_section": "withdraw_wallets",
    })


@login_required
@rate_limit("withdraw_wallet_register", limit=5, window=60, by="user")
def withdrawal_wallet_register_view(request):
    """
    GET  /withdraw/wallets/register/  — form: asset + address + TOTP.
    POST — validate TOTP + local address format, create a
           WithdrawalEmailOTPChallenge(purpose=ADDRESS_CHANGE), email the code.
    """
    error = None
    if request.method == "POST":
        form = RegisterWithdrawalWalletForm(request.POST)
        if form.is_valid():
            if not _is_email_verified(request.user):
                error = _EMAIL_GATE_MSG
            elif not _has_accepted_terms(request.user):
                error = _TERMS_GATE_MSG

            if not error:
                from .models import TOTPDevice
                from .two_factor import verify_totp as _verify_totp
                has_device = TOTPDevice.objects.filter(user=request.user, confirmed=True).exists()
                if not has_device:
                    error = "Debes activar 2FA antes de registrar una wallet."
                elif not _verify_totp(request.user, form.cleaned_data["otp_code"]):
                    security_log(
                        "withdrawal_wallet.2fa_failed",
                        username=request.user.username, user_id=request.user.pk,
                    )
                    error = "Código 2FA incorrecto."

            if not error:
                currency_key = form.cleaned_data["asset"]
                address = form.cleaned_data["address"]
                asset, network = ASSET_NETWORK_BY_CURRENCY[currency_key]
                try:
                    challenge, code = create_otp_challenge(
                        request.user,
                        purpose=WithdrawalEmailOTPChallenge.PURPOSE_ADDRESS_CHANGE,
                        asset=asset, network=network, wallet_address=address,
                    )
                except ActiveChallengeExists:
                    error = "Ya tienes una verificación en curso. Complétala o espera a que expire."
                else:
                    try:
                        send_withdrawal_otp_email(challenge, code)
                    except Exception as mail_exc:
                        logger.warning(
                            "[withdraw_wallet] OTP email failed challenge=%d: %s", challenge.id, mail_exc,
                        )
                    log_audit(
                        request, EV_ADDRESS_CHANGE_REQUESTED,
                        f"Address change requested for {asset}/{network}",
                        detail={"challenge_id": challenge.id, "asset": asset, "network": network},
                    )
                    request.session["withdraw_wallet_challenge_id"] = challenge.id
                    return redirect("simulator:withdraw_wallet_otp_verify")
    else:
        form = RegisterWithdrawalWalletForm()

    return render(request, "simulator/withdrawal_wallet_register.html", {
        "form": form, "error": error, "active_section": "withdraw_wallets",
    })


@login_required
@rate_limit("withdraw_wallet_otp_verify", limit=10, window=60, by="user")
def withdrawal_wallet_otp_verify_view(request):
    """
    GET  /withdraw/wallets/otp/  — show the pending address-change challenge + code form.
    POST /withdraw/wallets/otp/  — verify the code; on success, create the
                                    VerifiedWithdrawalWallet (PENDING_COOLDOWN)
                                    from the challenge's frozen payload.
    """
    challenge_id = request.session.get("withdraw_wallet_challenge_id")
    challenge = None
    if challenge_id:
        challenge = WithdrawalEmailOTPChallenge.objects.filter(
            pk=challenge_id, user=request.user,
            purpose=WithdrawalEmailOTPChallenge.PURPOSE_ADDRESS_CHANGE,
        ).first()

    # WITHDRAWAL-OTP-STALE-PENDING-FIX-02 — same normalization as the
    # withdrawal OTP verify view above, for the address-change purpose.
    if challenge is not None:
        expire_if_stale(challenge)

    if challenge is None or challenge.status not in (
        WithdrawalEmailOTPChallenge.STATUS_PENDING, WithdrawalEmailOTPChallenge.STATUS_VERIFIED,
    ):
        request.session.pop("withdraw_wallet_challenge_id", None)
        return redirect("simulator:withdraw_wallet_register")

    def _finalize(verified_challenge):
        try:
            with transaction.atomic():
                vw = create_pending_wallet(
                    request.user,
                    asset=verified_challenge.asset, network=verified_challenge.network,
                    address=verified_challenge.wallet_address, challenge=verified_challenge,
                )
                mark_challenge_used(verified_challenge)
        except AddressChangeAlreadyPending:
            return None, "Ya tienes un cambio de dirección pendiente para esta ruta."
        except Exception as exc:
            logger.error(
                "[withdraw_wallet_otp] failed to create VerifiedWithdrawalWallet user=%s challenge=%d: %s",
                request.user.username, verified_challenge.id, exc, exc_info=True,
            )
            return None, "Error al procesar el registro. Intenta de nuevo."

        log_audit(
            request, EV_ADDRESS_CHANGE_ACTIVATED,
            f"VerifiedWithdrawalWallet #{vw.id} registered, cooldown until {vw.cooldown_until}",
            detail={
                "wallet_id": vw.id, "asset": vw.asset, "network": vw.network,
                "cooldown_until": vw.cooldown_until.isoformat(),
            },
        )
        return vw, None

    error = None
    resend_msg = None

    if challenge.status == WithdrawalEmailOTPChallenge.STATUS_VERIFIED:
        vw, err = _finalize(challenge)
        if vw is not None:
            request.session.pop("withdraw_wallet_challenge_id", None)
            return redirect("simulator:withdraw_wallets")
        error = err

    elif request.method == "POST":
        if request.POST.get("action") == "resend":
            try:
                _, _code = resend_challenge(challenge)
            except ResendCooldownActive as exc:
                error = f"Espera {exc.retry_after_seconds}s antes de reenviar el código."
            except ChallengeNotVerifiable:
                error = "Este challenge ya no admite reenvío."
            else:
                try:
                    send_withdrawal_otp_email(challenge, _code)
                except Exception as mail_exc:
                    logger.warning(
                        "[withdraw_wallet_otp] resend email failed challenge=%d: %s", challenge.id, mail_exc,
                    )
                resend_msg = "Código reenviado — revisa tu email."
        else:
            form = WithdrawOTPVerifyForm(request.POST)
            if form.is_valid() and form.cleaned_data["challenge_id"] == challenge.id:
                code = form.cleaned_data["code"]
                try:
                    verified_challenge = verify_otp_challenge(challenge.id, code, user=request.user)
                except ChallengeNotFound:
                    request.session.pop("withdraw_wallet_challenge_id", None)
                    return redirect("simulator:withdraw_wallet_register")
                except ChallengeExpired:
                    error = "El código expiró. Vuelve a registrar la dirección."
                except ChallengeLocked:
                    log_audit(
                        request, EV_WITHDRAW_OTP_LOCKED,
                        f"Address-change OTP challenge #{challenge.id} locked",
                        detail={"challenge_id": challenge.id},
                    )
                    error = "Demasiados intentos incorrectos. Vuelve a registrar la dirección."
                except InvalidCode:
                    log_audit(
                        request, EV_WITHDRAW_OTP_FAILED,
                        f"Wrong OTP code for address-change challenge #{challenge.id}",
                        detail={"challenge_id": challenge.id},
                    )
                    error = "Código incorrecto."
                except ChallengeNotVerifiable:
                    error = "Este challenge ya no es válido."
                else:
                    vw, err = _finalize(verified_challenge)
                    if vw is not None:
                        request.session.pop("withdraw_wallet_challenge_id", None)
                        return redirect("simulator:withdraw_wallets")
                    error = err
            else:
                error = "Formulario inválido."

    can_resend_now, resend_wait = can_resend(challenge)
    form = WithdrawOTPVerifyForm(initial={"challenge_id": challenge.id})
    return render(request, "simulator/withdraw_otp_verify.html", {
        "challenge":         challenge,
        "form":              form,
        "error":             error,
        "resend_msg":        resend_msg,
        "can_resend_now":    can_resend_now,
        "resend_wait":       resend_wait,
        "active_section":    "withdraw_wallets",
        "is_address_change": True,
    })


@csrf_exempt
@rate_limit("withdraw_callback", limit=30, window=60)
def withdraw_payout_callback(request):
    """
    IPN webhook from NowPayments for payout status updates.
    POST /withdraw/callback/

    NP payout IPN body:
      { "id": batch_id, "status": "...", "withdrawals": [{id, status, ...}] }

    FIX-02A.4 — every event parsed out of a signature-verified body is
    durably persisted (PayoutWebhookEvent) BEFORE correlation is
    attempted — closes the crash window that previously existed between
    "we verified this is a real provider event" and "we finished
    applying it" (a webhook that WOULD have correlated, but whose
    process died mid-request, was previously lost exactly like an
    orphan). HMAC verification always happens first — an invalid
    signature never reaches the durable inbox. Each event is then run
    through the same pipeline (payout_orchestrator.process_webhook_event())
    a durable replay uses — no separate "live" logic to keep in sync.
    One event failing unexpectedly never breaks the rest of the batch
    or the HTTP response — the durable row (if created) stays PENDING
    and the periodic replay task picks it up.
    """
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    from .audit import EV_WITHDRAW_WEBHOOK_ORPHANED, log_audit
    from .payout_orchestrator import (
        Ambiguous, DataIntegrityViolation, Orphan,
        get_or_create_webhook_event, process_webhook_event,
    )
    from .payout_providers import NowPaymentsAdapter

    body = request.body
    sig  = request.headers.get("x-nowpayments-sig", "")
    logger.info("[payout_cb] IPN received body_len=%d sig=%s…", len(body), sig[:16] if sig else "(none)")

    adapter = NowPaymentsAdapter()
    events = adapter.parse_webhook(body, request.headers)
    if events is None:
        logger.warning("[payout_cb] IPN REJECTED — invalid signature or malformed body")
        return JsonResponse({"error": "Invalid signature"}, status=400)

    logger.info("[payout_cb] IPN signature VERIFIED — %d event(s)", len(events))

    for event in events:
        try:
            webhook_event, created = get_or_create_webhook_event(event)

            # BROKER-ECONOMICS-04C.4 — provider-agnostic cost
            # normalization, payout leg. Fully independent of, and
            # fail-open around, payout correlation/processing below —
            # a failure here must never affect payout processing.
            try:
                from .provider_cost_adapters import get_cost_adapter_for_provider
                from .provider_cost_economics import record_provider_cost_revenue
                from .provider_cost_inbox import capture_provider_cost_candidate
                cost_adapter = get_cost_adapter_for_provider(webhook_event.provider)
                if cost_adapter is not None:
                    for candidate in cost_adapter.normalize_payout_cost(webhook_event):
                        cost_record = capture_provider_cost_candidate(candidate)
                        if cost_record is not None:
                            record_provider_cost_revenue(cost_record)
            except Exception:
                logger.warning(
                    "[payout_cb] provider cost normalization failed (non-fatal)", exc_info=True,
                )

            _, target = process_webhook_event(webhook_event.pk, request=request)
            if created and isinstance(target, (Orphan, Ambiguous, DataIntegrityViolation)):
                log_audit(
                    request, EV_WITHDRAW_WEBHOOK_ORPHANED,
                    f"PayoutWebhookEvent #{webhook_event.pk} could not be correlated on "
                    f"first delivery — {type(target).__name__}: {target.reason}",
                    detail={
                        "webhook_event_id": webhook_event.pk, "provider": event.provider,
                        "provider_reference": event.provider_reference,
                        "provider_batch_id": event.provider_batch_id,
                    },
                )
        except Exception:
            logger.exception(
                "[payout_cb] unexpected error processing event provider=%s ref=%s batch=%s",
                event.provider, event.provider_reference, event.provider_batch_id,
            )
            continue

    return JsonResponse({"ok": True})


# ──────────────────────────────────────────────────────────────
# Health check — public liveness probe
# GET /api/health/  →  200 {"status":"ok"}
# No internal details: DB/Redis state is an operational secret.
# ──────────────────────────────────────────────────────────────
def health_check(request):
    return JsonResponse({"status": "ok"})


# ──────────────────────────────────────────────────────────────
# Health detail — staff-only subsystem checks
# GET /api/health/detail/  →  200 {"status":"ok", "db":{...}, "redis":{...},
#                                  "celery_beat":{"status":"fresh"|"stale"|
#                                  "missing", "age_seconds":<num|null>,
#                                  "threshold_seconds":900},
#                                  "backup":{"status":"ok"|"stale"|"missing"|
#                                  "error", "age_seconds":<num|null>,
#                                  "threshold_seconds":129600,
#                                  "last_success_at":<iso|null>},
#                                  "offsite_backup":{"status":"fresh"|"stale"|
#                                  "missing"|"invalid"|"not_configured",
#                                  "age_seconds":<num|null>,
#                                  "threshold_seconds":129600|null,
#                                  "last_verified_at":<iso|null>},
#                                  "media_backup":{"status":"fresh"|"stale"|
#                                  "missing"|"invalid"|"not_configured",
#                                  "age_seconds":<num|null>,
#                                  "threshold_seconds":129600|null,
#                                  "last_success_at":<iso|null>}}
#                          →  503 {"status":"degraded", ...} (db/redis error,
#                             celery_beat "stale", backup "stale"/"error", OR
#                             offsite_backup/media_backup "stale"/"invalid"
#                             (always), OR offsite_backup/media_backup
#                             "missing"/"not_configured" WHEN
#                             settings.APP_ENV == "production" (O.5c-3/
#                             O.5e-3 — a production host must never report
#                             healthy without ever having proven a
#                             recoverable offsite copy exists, Postgres AND
#                             media both; staging/development keep a grace
#                             period, visible in the body but not degrading)
#                             — celery_beat/backup "missing" does NOT
#                             degrade the overall status, see O.4e-3 / O.5a)
#                          →  403 if not staff
# ──────────────────────────────────────────────────────────────
def health_detail_view(request):
    if not (request.user.is_authenticated and request.user.is_staff):
        return JsonResponse({"error": "forbidden"}, status=403)
    if getattr(settings, "TOTP_STAFF_REQUIRED", False) and not totp_session_verified(request):
        from .models import TOTPDevice
        if TOTPDevice.objects.filter(user=request.user, confirmed=True).exists():
            return JsonResponse({"error": "2fa_required"}, status=403)

    results = {}
    ok = True

    # ── Database ──
    try:
        from django.db import connection
        t0 = time.monotonic()
        connection.ensure_connection()
        results["db"] = {"status": "ok", "ms": round((time.monotonic() - t0) * 1000, 1)}
    except Exception as exc:
        results["db"] = {"status": "error", "detail": str(exc)}
        ok = False

    # ── Redis / Channel layer ──
    try:
        import redis as redis_lib
        redis_url = getattr(settings, "REDIS_URL", "") or ""
        if redis_url:
            t0 = time.monotonic()
            r = redis_lib.from_url(redis_url, socket_connect_timeout=2)
            r.ping()
            results["redis"] = {"status": "ok", "ms": round((time.monotonic() - t0) * 1000, 1)}
            results["channel_layer"] = "redis"
        else:
            results["redis"] = {"status": "not_configured"}
            results["channel_layer"] = "in_memory"
    except Exception as exc:
        results["redis"] = {"status": "error", "detail": str(exc)}
        results["channel_layer"] = "error"
        ok = False

    # ── Celery Beat heartbeat (O.4e-3) ──
    # Read-only: inspect_celery_beat_heartbeat_staleness() (O.4e-2) issues
    # a single SELECT against BrokerAuditEvent (PostgreSQL) — never
    # writes, so a GET here can never persist any new audit row (the
    # "stale" catalog event some later block may eventually fire is
    # deliberately not written from this observation-only call site).
    # Independent of Redis by construction (see O.4e-2): a Redis outage is
    # already reflected above by the "redis" block, not by this one.
    #
    # "stale" degrades this endpoint's overall status/HTTP code exactly
    # like a db/redis error would — Beat having stopped ticking is the
    # same class of "a critical subsystem is not functioning" signal.
    # "missing" (no heartbeat ever recorded — e.g. the first ~5 minutes
    # after a fresh deploy, before Beat's first tick lands) is reported
    # but deliberately does NOT flip `ok` — this decision was confirmed
    # explicitly before implementation to avoid false positives against
    # any external monitor polling immediately after a deploy.
    try:
        from .broker_audit import inspect_celery_beat_heartbeat_staleness
        heartbeat = inspect_celery_beat_heartbeat_staleness()
        results["celery_beat"] = {
            "status": heartbeat.status,
            "age_seconds": (
                round(heartbeat.age_seconds, 1) if heartbeat.age_seconds is not None else None
            ),
            "threshold_seconds": heartbeat.stale_after_seconds,
        }
        if heartbeat.status == "stale":
            ok = False
    except Exception as exc:
        results["celery_beat"] = {"status": "error", "detail": str(exc)}
        ok = False

    # ── Backup durability signal (O.5a) ──
    # Read-only: inspect_backup_staleness() reads only a local JSON file
    # (backup_success.json under settings.BACKUP_METADATA_PATH) — no
    # PostgreSQL, Redis, or Celery import anywhere in that module, so a
    # GET here still reports backup freshness even if the "db"/"redis"
    # blocks above are failing (O.5a Fase 0 §8/§12/§13).
    #
    # Frozen decision (confirmed before implementation): "stale" and
    # "error" both degrade the endpoint's overall status/HTTP code exactly
    # like a db/redis error; "missing" does not — O.5b (the scheduler)
    # does not exist yet, so "missing" is the expected state until then,
    # same fresh-deploy-style grace period already established for
    # celery_beat in O.4e-3. "error" is treated as strictly as "stale"
    # per explicit instruction: a backup signal that exists but is
    # corrupt/inconsistent is a real loss of observability, not a
    # softer condition than staleness.
    try:
        from .backup_monitoring import inspect_backup_staleness
        backup = inspect_backup_staleness()
        results["backup"] = {
            "status": backup.status,
            "age_seconds": (
                round(backup.age_seconds, 1) if backup.age_seconds is not None else None
            ),
            "threshold_seconds": backup.stale_after_seconds,
            "last_success_at": (
                backup.last_success_at.isoformat() if backup.last_success_at else None
            ),
        }
        if backup.status in ("stale", "error"):
            ok = False
    except Exception as exc:
        results["backup"] = {"status": "error", "detail": str(exc)}
        ok = False

    # ── Offsite backup durability signal (O.5c-3) ──
    # Read-only: inspect_offsite_backup_staleness() reads only a local
    # JSON file (offsite_success.json under settings.BACKUP_METADATA_PATH)
    # — never executes rclone, pg_restore, or any subprocess, never makes
    # a network call, so a GET here still reports offsite freshness even
    # if R2/Cloudflare is completely unreachable. The strong
    # cryptographic/remote verification already happened once, durably,
    # inside backup_offsite.sh (O.5c-1) — this block never repeats it.
    #
    # Frozen decision (O.5c-3 approval, explicit — confirmed NOT to
    # transfer automatically from the backup/celery_beat "missing"
    # precedent, which is grace-period logic tied to a mechanism not
    # existing yet, not applicable here since O.5c-2's scheduler already
    # exists in code regardless of what any given host has provisioned):
    #   - "fresh"                      → never degrades.
    #   - "stale" / "invalid"          → ALWAYS degrades (only reachable
    #     when settings.OFFSITE_CONFIGURED is True in the first place —
    #     see that setting's own comment for why "not_configured" is
    #     checked before any file is ever read).
    #   - "missing" / "not_configured" → degrades ONLY when
    #     settings.APP_ENV == "production" — a production host must
    #     never be able to report healthy without ever having proven a
    #     recoverable offsite copy exists; staging/development report
    #     the state in the body but it does not flip `ok`.
    try:
        from .offsite_monitoring import inspect_offsite_backup_staleness
        offsite_backup = inspect_offsite_backup_staleness()
        results["offsite_backup"] = {
            "status": offsite_backup.status,
            "age_seconds": (
                round(offsite_backup.age_seconds, 1)
                if offsite_backup.age_seconds is not None else None
            ),
            "threshold_seconds": offsite_backup.stale_after_seconds,
            "last_verified_at": (
                offsite_backup.last_verified_at.isoformat()
                if offsite_backup.last_verified_at else None
            ),
        }
        if offsite_backup.status in ("stale", "invalid"):
            ok = False
        elif (
            offsite_backup.status in ("missing", "not_configured")
            and getattr(settings, "APP_ENV", "") == "production"
        ):
            ok = False
    except Exception as exc:
        results["offsite_backup"] = {"status": "invalid", "detail": str(exc)}
        ok = False

    # ── Media offsite backup durability signal (O.5e-3) ─────────────────
    # Read-only: inspect_media_backup_staleness() reads only a local JSON
    # file (media_backup_success.json under settings.BACKUP_METADATA_PATH)
    # — never executes rclone, tar, or any subprocess, never makes a
    # network call, so a GET here still reports media-backup freshness
    # even if the remote is completely unreachable. The strong
    # cryptographic/remote verification already happened once, durably,
    # inside backup_media_offsite.sh (O.5e-2) — this block never repeats
    # it. Exposes only status/age/threshold/last_success_at — never the
    # archive filename, remote_target, sha256, or any path (those live in
    # media_backup_success.json itself, readable only by staff with shell
    # access, never through this JSON endpoint).
    #
    # Same degradation policy as "offsite_backup" above, byte-for-byte
    # (O.5e-3 approval, confirmed consistent with the existing frozen
    # offsite_backup contract before implementation):
    #   - "fresh"                      → never degrades.
    #   - "stale" / "invalid"          → ALWAYS degrades (only reachable
    #     when settings.OFFSITE_CONFIGURED is True in the first place —
    #     media backup reuses that exact same flag, no parallel one).
    #   - "missing" / "not_configured" → degrades ONLY when
    #     settings.APP_ENV == "production".
    try:
        from .media_monitoring import inspect_media_backup_staleness
        media_backup = inspect_media_backup_staleness()
        results["media_backup"] = {
            "status": media_backup.status,
            "age_seconds": (
                round(media_backup.age_seconds, 1)
                if media_backup.age_seconds is not None else None
            ),
            "threshold_seconds": media_backup.stale_after_seconds,
            "last_success_at": (
                media_backup.last_success_at.isoformat()
                if media_backup.last_success_at else None
            ),
        }
        if media_backup.status in ("stale", "invalid"):
            ok = False
        elif (
            media_backup.status in ("missing", "not_configured")
            and getattr(settings, "APP_ENV", "") == "production"
        ):
            ok = False
    except Exception as exc:
        results["media_backup"] = {"status": "invalid", "detail": str(exc)}
        ok = False

    payload = {"status": "ok" if ok else "degraded", **results}
    return JsonResponse(payload, status=200 if ok else 503)


# ──────────────────────────────────────────────────────────────
# Operational metrics — staff-only
# GET /api/metrics/  →  200 {"status":"ok", accounts:{}, redis:{}, celery:{}, ...}
#                    →  503 if any subsystem is degraded
#                    →  403 if not staff
# ──────────────────────────────────────────────────────────────
def metrics_view(request):
    if not (request.user.is_authenticated and request.user.is_staff):
        return JsonResponse({"error": "forbidden"}, status=403)
    if getattr(settings, "TOTP_STAFF_REQUIRED", False) and not totp_session_verified(request):
        from .models import TOTPDevice
        if TOTPDevice.objects.filter(user=request.user, confirmed=True).exists():
            return JsonResponse({"error": "2fa_required"}, status=403)

    import time as _t
    from datetime import timedelta

    t_start = _t.monotonic()
    result: dict = {"ts": _t.time(), "status": "ok"}
    degraded = False

    # ── DB counters ───────────────────────────────────────────────────────────
    try:
        result["accounts"] = {
            "total": TradingAccount.objects.count(),
            "active": TradingAccount.objects.filter(status="Activo").count(),
        }
        from .models import Deposit, WithdrawalRequest
        result["positions"] = {
            "open": Position.objects.count(),
        }
        result["deposits"] = {
            "pending": Deposit.objects.filter(credited=False).count(),
            "credited_24h": Deposit.objects.filter(
                credited=True,
                created_at__gte=timezone.now() - timedelta(hours=24),
            ).count(),
        }
        result["withdrawals"] = {
            "pending": WithdrawalRequest.objects.filter(status="pending").count(),
            "processing": WithdrawalRequest.objects.filter(status="processing").count(),
        }
    except Exception as exc:
        result["db_metrics"] = {"error": str(exc)}
        degraded = True

    # ── Redis stats + WS counter + failure ring buffer ────────────────────────
    try:
        import redis as redis_lib
        redis_url = getattr(settings, "REDIS_URL", "") or "redis://127.0.0.1:6379/0"
        t0 = _t.monotonic()
        r = redis_lib.from_url(redis_url, socket_connect_timeout=2)
        r.ping()
        info = r.info()
        ws_count = int(r.get("trx:metrics:ws_connections") or 0)
        raw_failures = r.lrange("trx:metrics:task_failures", 0, 9)
        failure_total = r.llen("trx:metrics:task_failures")
        result["redis"] = {
            "status": "ok",
            "ping_ms": round((_t.monotonic() - t0) * 1000, 1),
            "memory_mb": round(info.get("used_memory", 0) / 1_048_576, 2),
            "peak_memory_mb": round(info.get("used_memory_peak", 0) / 1_048_576, 2),
            "connected_clients": info.get("connected_clients", 0),
            "uptime_days": info.get("uptime_in_days", 0),
            "keyspace_hits": info.get("keyspace_hits", 0),
            "keyspace_misses": info.get("keyspace_misses", 0),
        }
        result["websockets"] = {"active_connections": max(0, ws_count)}
        result["task_failures"] = {
            "stored_total": failure_total,
            "last_10": [json.loads(e) for e in raw_failures],
        }
    except Exception as exc:
        result["redis"] = {"status": "error", "detail": str(exc)}
        degraded = True

    # ── Celery worker inspection ──────────────────────────────────────────────
    # Uses a single ping broadcast (fast) — avoids 3 × timeout serial calls.
    try:
        from trx_simulator.celery import app as celery_app
        insp = celery_app.control.inspect(timeout=1.0)
        ping_resp = insp.ping() or {}
        workers   = list(ping_resp.keys())
        active    = insp.active()   or {} if workers else {}
        active_tasks = sum(len(v) for v in active.values()) if workers else 0
        result["celery"] = {
            "workers_online": len(workers),
            "worker_names": workers,
            "active_tasks": active_tasks,
        }
        if not workers:
            result["celery"]["warning"] = "no workers online"
    except Exception as exc:
        result["celery"] = {"error": str(exc)}
        degraded = True

    # ── Stress peaks ──────────────────────────────────────────────────────────
    try:
        from .observability import get_peaks
        redis_url = getattr(settings, "REDIS_URL", "") or "redis://127.0.0.1:6379/0"
        result["peaks"] = get_peaks(redis_url)
    except Exception as exc:
        result["peaks"] = {"error": str(exc)}

    result["elapsed_ms"] = round((_t.monotonic() - t_start) * 1000, 1)
    result["status"] = "degraded" if degraded else "ok"
    return JsonResponse(result, status=200 if not degraded else 503)


# ──────────────────────────────────────────────────────────────
# Broker monitoring — staff-only operational dashboard
# GET /api/broker/monitoring/  →  200 {"alerts":{}, "pnl":{}, "exposure":{}, ...}
#                              →  503 if any section failed
#                              →  403 if not staff
# ──────────────────────────────────────────────────────────────
def broker_monitoring_view(request):
    if not (request.user.is_authenticated and request.user.is_staff):
        return JsonResponse({"error": "forbidden"}, status=403)
    if getattr(settings, "TOTP_STAFF_REQUIRED", False) and not totp_session_verified(request):
        from .models import TOTPDevice
        if TOTPDevice.objects.filter(user=request.user, confirmed=True).exists():
            return JsonResponse({"error": "2fa_required"}, status=403)

    from .broker_monitoring import full_report
    report = full_report(account_scope=request.GET.get("account_scope", "real"))
    has_errors = bool(report.get("errors"))
    return JsonResponse(report, status=503 if has_errors else 200)


# ──────────────────────────────────────────────────────────────
# Equity snapshots — staff-only time-series query
#
# GET /api/broker/snapshots/?type=broker
# GET /api/broker/snapshots/?type=account&account_id=<id>
#
# Optional: &since=<ISO8601>&until=<ISO8601>&limit=<1-10080>
# Defaults:  since = now-24h,  until = now,  limit = 1440
# ──────────────────────────────────────────────────────────────
def snapshots_view(request):
    if not (request.user.is_authenticated and request.user.is_staff):
        return JsonResponse({"error": "forbidden"}, status=403)
    if getattr(settings, "TOTP_STAFF_REQUIRED", False) and not totp_session_verified(request):
        from .models import TOTPDevice
        if TOTPDevice.objects.filter(user=request.user, confirmed=True).exists():
            return JsonResponse({"error": "2fa_required"}, status=403)

    from django.utils.dateparse import parse_datetime
    from .snapshots import query_broker_snapshots, query_account_snapshots

    snap_type  = request.GET.get("type", "broker")
    limit      = min(max(int(request.GET.get("limit", 1440)), 1), 10080)
    now        = timezone.now()
    default_since = now - timezone.timedelta(hours=24)

    raw_since = request.GET.get("since", "")
    raw_until = request.GET.get("until", "")
    since = parse_datetime(raw_since) if raw_since else default_since
    until = parse_datetime(raw_until) if raw_until else now
    if since is None or until is None:
        return JsonResponse({"error": "invalid since/until — use ISO 8601"}, status=400)
    if since >= until:
        return JsonResponse({"error": "since must be before until"}, status=400)

    if snap_type == "broker":
        data = query_broker_snapshots(since, until, limit)
        return JsonResponse({
            "type": "broker", "since": since.isoformat(), "until": until.isoformat(),
            "count": len(data), "limit": limit, "data": data,
        })

    elif snap_type == "account":
        try:
            account_id = int(request.GET.get("account_id", ""))
        except (TypeError, ValueError):
            return JsonResponse({"error": "account_id is required for type=account"}, status=400)
        data = query_account_snapshots(account_id, since, until, limit)
        return JsonResponse({
            "type": "account", "account_id": account_id,
            "since": since.isoformat(), "until": until.isoformat(),
            "count": len(data), "limit": limit, "data": data,
        })

    return JsonResponse({"error": "type must be 'broker' or 'account'"}, status=400)


# ──────────────────────────────────────────────────────────────
# Admin Operational Panel — staff-only HTML dashboard
#
# GET /staff/ops/
# Read-only aggregation of operational state.
# The risk fragment refreshes independently of the rest of the page.
# ──────────────────────────────────────────────────────────────
@staff_require_2fa
def ops_panel_view(request):
    if request.method == "GET" and request.GET.get("fragment") == "risk":
        from .broker_monitoring import full_report
        from .reporting_scope import ACCOUNT_SCOPES
        scope = request.GET.get("account_scope")
        if scope not in ACCOUNT_SCOPES:
            return HttpResponse(status=400)
        response = render(request, "simulator/risk_feed.html", {
            "account_scope": scope, "scope_label": ACCOUNT_SCOPES[scope],
            "broker_report": full_report(account_scope=scope, polling=True),
        })
        response["Cache-Control"] = "private, no-store"
        return response
    log_audit(request, EV_ADMIN_VIEW, "Staff accessed ops panel")

    import subprocess
    import os as _os
    import json as _json

    ctx: dict = {}

    # ── Version / uptime ───────────────────────────────────────────────────────
    try:
        git_ver = subprocess.check_output(
            ["git", "describe", "--tags", "--always"],
            stderr=subprocess.DEVNULL,
            cwd=_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
        ).decode().strip()
    except Exception:
        git_ver = "unknown"
    ctx["git_version"] = git_ver
    ctx["server_time"] = timezone.now()

    # ── Last successful snapshot ──────────────────────────────────────────────
    try:
        from .models import BrokerEquitySnapshot
        last_snap = BrokerEquitySnapshot.objects.order_by("-taken_at").first()
        ctx["last_snapshot"] = last_snap
    except Exception:
        ctx["last_snapshot"] = None

    # ── Redis health + WS counter + queue lag ─────────────────────────────────
    redis_info: dict = {}
    try:
        import redis as _redis_lib
        from django.conf import settings as _s
        _redis_url = getattr(_s, "REDIS_URL", "") or "redis://127.0.0.1:6379/0"
        r = _redis_lib.from_url(_redis_url, socket_connect_timeout=2)
        r.ping()
        info = r.info("memory")
        redis_info["status"]         = "ok"
        redis_info["used_memory_mb"] = round(info["used_memory"] / 1024 / 1024, 1)
        redis_info["maxmemory_mb"]   = round(info.get("maxmemory", 0) / 1024 / 1024, 1)
        redis_info["ws_connections"] = int(r.get("trx:metrics:ws_connections") or 0)
        celery_queue_len             = r.llen("celery")
        redis_info["celery_queue"]   = celery_queue_len
        # Track peaks inline (queue depth + memory)
        try:
            from .observability import peak_update as _pu
            _pu(_redis_url, "celery_queue_lag", float(celery_queue_len))
            _pu(_redis_url, "redis_memory_mb", redis_info["used_memory_mb"])
        except Exception:
            pass
        # Recent task failures
        raw_failures = r.lrange("trx:metrics:task_failures", 0, 9)
        redis_info["task_failures"] = []
        for raw in raw_failures:
            try:
                redis_info["task_failures"].append(_json.loads(raw))
            except Exception:
                pass
    except Exception as exc:
        redis_info["status"] = "error"
        redis_info["error"]  = str(exc)
    ctx["redis"] = redis_info

    # ── Stress peaks ──────────────────────────────────────────────────────────
    try:
        from django.conf import settings as _sp
        from .observability import get_peaks
        ctx["peaks"] = get_peaks(getattr(_sp, "REDIS_URL", "") or "redis://127.0.0.1:6379/0")
    except Exception:
        ctx["peaks"] = {}

    # ── Broker monitoring (exposure + margins) ────────────────────────────────
    try:
        from .broker_monitoring import full_report
        from .reporting_scope import ACCOUNT_SCOPES, normalize_scope
        ctx["account_scope"] = normalize_scope(request.GET.get("account_scope"))
        ctx["account_scopes"] = ACCOUNT_SCOPES.items()
        ctx["scope_label"] = ACCOUNT_SCOPES[ctx["account_scope"]]
        ctx["broker_report"] = full_report(account_scope=ctx["account_scope"])
    except Exception as exc:
        ctx["broker_report"] = {"error": str(exc)}

    # ── Scoped account list (read-only): every account of the selected scope,
    # with or without open positions. SELECT only; no writes, no engine calls.
    try:
        from django.db.models import Count
        from .reporting_scope import normalize_scope as _norm_scope, scope_accounts as _scope_accounts
        _scope = _norm_scope(request.GET.get("account_scope"))
        _acc_qs = _scope_accounts(TradingAccount.objects.all(), _scope)
        ctx["scoped_accounts_total"] = _acc_qs.count()
        _acc_rows = list(
            _acc_qs.select_related("user")
            .order_by("user__username", "pk")
            .values("pk", "user__username", "account_type", "balance", "currency", "created_at")[:300]
        )
        _ids = [r["pk"] for r in _acc_rows]
        _open = dict(Position.objects.filter(account_id__in=_ids)
                     .values_list("account_id").annotate(n=Count("id")))
        _trd = dict(Trade.objects.filter(account_id__in=_ids)
                    .values_list("account_id").annotate(n=Count("id")))
        for r in _acc_rows:
            r["open_positions"] = _open.get(r["pk"], 0)
            r["trades_count"] = _trd.get(r["pk"], 0)
        try:
            from .ops_book_flow import build_book_flow as _bbf, book_label as _bl
            _flow = _bbf(_acc_qs.values("pk"), visible_ids=_ids, unassigned=_scope == "unassigned")
            _cur = _flow.pop("current_by_account")
            for r in _acc_rows:
                _b = _cur.get(r["pk"])
                r["book"] = _bl(_b) if _b else "Libro B (por defecto)"
            ctx["book_flow"] = _flow
        except Exception as exc:
            for r in _acc_rows:
                r.setdefault("book", "—")
            ctx["book_flow"] = None
            ctx["book_flow_error"] = str(exc)
        ctx["scoped_accounts"] = _acc_rows
    except Exception as exc:
        ctx["scoped_accounts"] = []
        ctx["scoped_accounts_total"] = 0
        ctx["scoped_accounts_error"] = str(exc)

    # Same predicates for the overview, recent rows and paginated Admin history.
    from .ops_history import ops_context
    ctx.update(ops_context(request, ctx["account_scope"], ctx["server_time"]))

    # ── Recent audit events ───────────────────────────────────────────────────
    try:
        from .models import AuditLog
        ctx["recent_audit"] = list(
            AuditLog.objects
            .order_by("-created_at")
            .values("created_at", "event_type", "action", "ip", "user__username", "request_id")[:20]
        )
        ctx["recent_security"] = list(
            AuditLog.objects
            .filter(event_type__startswith="auth.")
            .order_by("-created_at")
            .values("created_at", "event_type", "action", "ip", "detail")[:10]
        )
    except Exception as exc:
        ctx["recent_audit"] = []
        ctx["recent_security"] = []

    ctx["active_section"] = "ops_panel"
    response = render(request, "simulator/ops_panel.html", ctx)
    response["Cache-Control"] = "private, no-store"
    return response


# ──────────────────────────────────────────────────────────────
# 2FA — TOTP Setup + Verify views
# ──────────────────────────────────────────────────────────────

@login_required
def totp_setup_view(request):
    """
    GET  /account/2fa/setup/  — generate secret, show QR code
    POST /account/2fa/setup/  — confirm code → activate device
    """
    from .models import TOTPDevice
    from .two_factor import (
        generate_totp_secret, get_totp_uri, verify_totp_code,
        generate_qr_png, _encrypt_secret, mark_session_verified,
    )
    from .audit import log_audit, EV_ADMIN_ACTION

    # Already has confirmed device?
    existing = TOTPDevice.objects.filter(user=request.user, confirmed=True).first()
    error = None

    if request.method == "POST":
        code   = request.POST.get("code", "").strip()
        secret = request.POST.get("secret", "").strip()

        if not secret or not code:
            error = "Código o secreto inválido."
        elif verify_totp_code(secret, code):
            # AUDIT-04a — snapshot before update_or_create() silently
            # overwrites an already-confirmed device's secret on a re-enable.
            # No lock needed here: two concurrent enables are two distinct
            # legitimate attempts, not a duplication bug — OneToOneField
            # already guarantees exactly one TOTPDevice row regardless.
            _existing_before = TOTPDevice.objects.filter(user=request.user).first()
            _had_existing = bool(_existing_before and _existing_before.confirmed)
            _previous_confirmed_at = _existing_before.confirmed_at if _existing_before else None

            # Save or update device
            TOTPDevice.objects.update_or_create(
                user=request.user,
                defaults={
                    "secret":       _encrypt_secret(secret),
                    "confirmed":    True,
                    "confirmed_at": timezone.now(),
                },
            )
            mark_session_verified(request)
            security_log("auth.2fa_enabled", level="info", username=request.user.username, user_id=request.user.pk)
            log_audit(request, EV_ADMIN_ACTION, f"2FA enabled for user {request.user.username}")
            from . import broker_audit as _audit
            _audit.record_auth_event(
                event_type=_audit.EV_2FA_ENABLED,
                user=request.user,
                source_module="simulator.views",
                description=f"2FA enabled for user #{request.user.pk}",
                metadata={
                    "had_existing_device": _had_existing,
                    "previous_confirmed_at": (
                        _previous_confirmed_at.isoformat() if _previous_confirmed_at else None
                    ),
                },
            )
            return redirect("simulator:home")
        else:
            error = "Código incorrecto. Intenta de nuevo."

    # GET — generate fresh secret for setup
    raw_secret = generate_totp_secret()
    uri        = get_totp_uri(raw_secret, request.user.username)
    import base64 as _b64
    qr_b64 = _b64.b64encode(generate_qr_png(uri)).decode()

    return render(request, "simulator/totp_setup.html", {
        "existing": existing,
        "raw_secret": raw_secret,
        "qr_b64": qr_b64,
        "error": error,
    })


@login_required
def totp_verify_view(request):
    """
    GET  /account/2fa/verify/  — show code entry form
    POST /account/2fa/verify/  — verify code → set session flag
    """
    from .models import TOTPDevice
    from .two_factor import verify_totp_code, mark_session_verified, totp_session_verified

    # Already verified this session?
    if totp_session_verified(request):
        next_url = request.session.pop("2fa_next", None) or "simulator:home"
        return redirect(next_url)

    device = TOTPDevice.objects.filter(user=request.user, confirmed=True).first()
    if not device:
        # No device configured — pass through
        return redirect("simulator:home")

    error = None

    if request.method == "POST":
        from . import broker_audit as _audit
        from .ratelimit import rate_check, rate_peek

        user_key = f"2fa_verify_fail:u{request.user.pk}"

        # O.4d-2 — enforcement. Pre-check with rate_peek() (never
        # increments) BEFORE verify_totp_code() is ever called: an
        # identity already at/over the threshold must not get another
        # verification attempt, and must not increment the counter
        # again. The EV_AUTH_RATE_LIMITED event for this activation was
        # already emitted by the failing attempt that reached the
        # threshold (below) — never re-emit it here, that would flood
        # on every repeat 429 within the same window (see O.4d-1's
        # EV_AUTH_RATE_LIMITED docstring in broker_audit.py).
        if rate_peek(user_key) >= _audit.AUDIT04A_2FA_VERIFY_FAIL_THRESHOLD:
            return render(
                request,
                "simulator/totp_verify.html",
                {"error": "Demasiados intentos. Espera unos minutos e inténtalo de nuevo."},
                status=429,
            )

        code = request.POST.get("code", "").strip()
        if verify_totp_code(device.secret, code):
            mark_session_verified(request)
            security_log("auth.2fa_verified", level="info", username=request.user.username, user_id=request.user.pk)
            next_url = request.session.pop("2fa_next", None) or "simulator:home"
            return redirect(next_url)
        else:
            error = "Código incorrecto."
            security_log("auth.2fa_failed", username=request.user.username, user_id=request.user.pk)
            # AUDIT-04a — BrokerAuditEvent is reserved for institutional
            # events, not a mirror of every brute-force guess (those stay
            # in security_log() above, unchanged). Only record when a
            # configurable threshold of consecutive failures is crossed,
            # using the existing Redis counter in ratelimit.py.
            # rate_check() is fail-open on Redis failure ((True, 0)), so
            # the threshold simply never fires in that case — same
            # accepted behavior as every other rate_check() caller.
            _, _fail_count = rate_check(
                user_key,
                limit=_audit.AUDIT04A_2FA_VERIFY_FAIL_THRESHOLD,
                window=_audit.AUDIT04A_2FA_VERIFY_FAIL_WINDOW_SECONDS,
            )
            if _fail_count == _audit.AUDIT04A_2FA_VERIFY_FAIL_THRESHOLD:
                _audit.record_auth_event(
                    event_type=_audit.EV_2FA_VERIFY_FAILED,
                    severity=_audit.Severity.WARNING,
                    user=request.user,
                    source_module="simulator.views",
                    description=f"2FA verification failed {_fail_count} times for user #{request.user.pk}",
                    metadata={
                        "consecutive_failures": _fail_count,
                        "window_seconds": _audit.AUDIT04A_2FA_VERIFY_FAIL_WINDOW_SECONDS,
                    },
                )
                # O.4d-2 — this is the request that CAUSES the next
                # attempt to be blocked, so the shared cross-surface
                # rate-limit event fires here (increment side), exactly
                # once per block-window-activation — same convention as
                # O.4d-1's admin login.
                _audit.record_auth_event(
                    event_type=_audit.EV_AUTH_RATE_LIMITED,
                    severity=_audit.Severity.WARNING,
                    user=request.user,
                    source_module="simulator.views",
                    description=f"TOTP verification rate-limited for user #{request.user.pk}",
                    metadata={
                        "surface": "totp_verify",
                        "dimension": "user",
                        "attempt_count": _fail_count,
                        "threshold": _audit.AUDIT04A_2FA_VERIFY_FAIL_THRESHOLD,
                        "window_seconds": _audit.AUDIT04A_2FA_VERIFY_FAIL_WINDOW_SECONDS,
                    },
                )

    return render(request, "simulator/totp_verify.html", {"error": error})


@login_required
def totp_disable_view(request):
    """
    POST /account/2fa/disable/  — disable 2FA after code confirmation
    """
    from .models import TOTPDevice
    from .two_factor import verify_totp_code
    from .audit import log_audit, EV_ADMIN_ACTION

    if request.method != "POST":
        return redirect("simulator:home")

    # AUDIT-04a — locked: device.delete() destroys the only record
    # TOTPDevice ever held (confirmed_at). Two concurrent disables (or a
    # disable racing the disable_2fa emergency command) must not both
    # succeed and both write an event for what is really one fact.
    with transaction.atomic():
        device = TOTPDevice.objects.select_for_update().filter(
            user=request.user, confirmed=True
        ).first()
        if not device:
            return redirect("simulator:home")

        code = request.POST.get("code", "").strip()
        if not verify_totp_code(device.secret, code):
            return render(request, "simulator/totp_setup.html", {
                "existing": device,
                "error": "Código incorrecto — 2FA no desactivado.",
            })

        was_confirmed_at = device.confirmed_at  # snapshot BEFORE delete
        device.delete()
        request.session.pop("2fa_verified", None)
        security_log("auth.2fa_disabled", level="warning", username=request.user.username, user_id=request.user.pk)
        log_audit(request, EV_ADMIN_ACTION, f"2FA disabled for user {request.user.username}")
        from . import broker_audit as _audit
        _audit.record_auth_event(
            event_type=_audit.EV_2FA_DISABLED,
            severity=_audit.Severity.WARNING,
            user=request.user,
            source_module="simulator.views",
            description=f"2FA disabled for user #{request.user.pk}",
            metadata={
                "was_confirmed_at": was_confirmed_at.isoformat() if was_confirmed_at else None,
            },
        )
        return redirect("simulator:home")


# ─────────────────────────────────────────────
# Broker Ecosystem Modules
# ─────────────────────────────────────────────

@login_required
def calendar_view(request):
    now     = timezone.now()
    upcoming = CalendarEvent.objects.filter(published=True, event_date__gte=now).order_by('event_date')
    past     = CalendarEvent.objects.filter(published=True, event_date__lt=now).order_by('-event_date')[:30]
    return render(request, 'simulator/calendar.html', {
        'upcoming': upcoming,
        'past':     past,
        'active_section': 'calendar',
    })


_IB_PORTAL_HISTORY_PAGE_SIZE = 20


# IB-PORTAL-UX-10A — whitelisted period selector for the Associates
# performance dashboard (Performance Overview tabs, financial cards,
# top-4-card deltas). Independent from _DASHBOARD_PERIODS (home_view's
# own selector) — separate instance, no shared state, so a change here
# can never affect /home/. Default is 'month' to match the reference's
# "vs last month" framing for the top-4 cards.
_IB_PERIODS = (
    ('7d', '7D'),
    ('30d', '30D'),
    ('month', 'This Month'),
    ('3m', '3M'),
    ('6m', '6M'),
    ('1y', '1Y'),
    ('all', 'All'),
)
_IB_PERIOD_KEYS = frozenset(k for k, _ in _IB_PERIODS)
_IB_PERIOD_LABELS = dict(_IB_PERIODS)
_IB_DEFAULT_PERIOD = 'month'


def _ib_period_start(period, now):
    """Same single-interpretation-per-period discipline as
    _dashboard_period_start() (DASHBOARD-UX-01B) — no 'today' variant
    needed here, this dashboard has no daily-drill-down widget."""
    if period == '7d':
        return now - timezone.timedelta(days=7)
    if period == '30d':
        return now - timezone.timedelta(days=30)
    if period == 'month':
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if period == '3m':
        return now - timezone.timedelta(days=90)
    if period == '6m':
        return now - timezone.timedelta(days=180)
    if period == '1y':
        return now - timezone.timedelta(days=365)
    return None  # 'all'


def _ib_total_with_delta(qs, date_field, period_start):
    """
    Top-4-card semantic: a CUMULATIVE total 'as of now' plus its growth
    vs. the same cumulative total 'as of period_start' — matches the
    reference's "8 Registered ↑+14% vs last month" framing (a running
    total's growth rate, not a count of new rows in the period).
    period_start=None ('all') or a zero prior baseline both return
    delta=None — never a fabricated/undefined percentage.
    """
    current_total = qs.count()
    if period_start is None:
        return current_total, None
    prev_total = qs.filter(**{f'{date_field}__lt': period_start}).count()
    if prev_total == 0:
        return current_total, None
    return current_total, round((current_total - prev_total) / prev_total * 100, 1)


def _ib_safe_pct(numerator, denominator):
    """Zero-denominator-guarded percentage — returns None (never a
    fabricated number, never a ZeroDivisionError) when denominator<=0."""
    if not denominator:
        return None
    return round(numerator / denominator * 100, 1)


def _ib_daily_series(qs, date_field, period_start, value_expr=None):
    """
    Day-bucketed real aggregate for the Performance Overview chart —
    IB acquisition/performance analytics, NOT AccountEquitySnapshot
    (that model is trader equity, a different domain entirely; see
    DASHBOARD-UX-01A.1's own finding on this model's deferred fields —
    irrelevant here since this function never reads it). Returns a list
    of {'time': 'YYYY-MM-DD', 'value': float} points, one per day that
    actually has real activity — no synthetic zero-padding for empty
    days (mirrors DASHBOARD-UX-01B's equity-curve convention of never
    inventing a data point).
    """
    filters = {}
    if period_start is not None:
        filters[f'{date_field}__gte'] = period_start
    rows = (
        qs.filter(**filters)
        .annotate(day=TruncDate(date_field))
        .values('day')
        .annotate(value=value_expr if value_expr is not None else Count('id'))
        .order_by('day')
    )
    return [{'time': r['day'].isoformat(), 'value': float(r['value'] or 0)} for r in rows]


@login_required
def associates_view(request):
    """
    IB-PORTAL-08B (commission/lot/rate figures) + IB-PORTAL-UX-10A
    (acquisition/performance dashboard). Reads exclusively from real IB
    SSOTs throughout:
      - Commission/lots/rate: the same, unmodified helpers
        simulator/ib_admin_ops.py already uses for the Risk Desk
        (ib_commission_summary/ib_lot_totals/ib_effective_rate/
        ib_obligation_status_label) — never Referral.estimated_commission
        (dead field, confirmed unused by the real settlement pipeline by
        IB-PORTAL-08A).
      - Registered/Demo/Live/FTD/funnel/performance-series/financial
        cards: real aggregates added by IB-PORTAL-UX-10A, every one
        scoped via the referred_user OneToOneField join
        (user__referral_attribution__referral=ref /
        account__user__referral_attribution__referral=ref) — structurally
        impossible for one IB's query to return another IB's traders,
        since ReferralAttribution.referred_user is OneToOne (see
        IB-PORTAL-UX-10A audit section R).
    Strictly scoped to request.user's own Referral throughout — no ID is
    ever accepted from GET/POST to change scope (IDOR-safe by
    construction).
    """
    ref, _ = Referral.objects.get_or_create(
        user=request.user,
        defaults={'code': _secrets.token_urlsafe(8)},
    )
    referral_url = request.build_absolute_uri(
        reverse('simulator:referral_click', args=[ref.code])
    )

    from .ib_admin_ops import (
        ib_commission_summary, ib_effective_rate, ib_lot_totals, ib_obligation_status_label,
    )

    lot_totals = ib_lot_totals(ref)
    current_rule, _rate_source = ib_effective_rate(ref, IBCommissionRule.RULE_PER_LOT)
    commission_summary = ib_commission_summary(ref)

    history_qs = (
        IBCommissionObligation.objects.filter(referral=ref)
        .select_related("attribution__referred_user", "treasury_operation")
        .order_by("-created_at")
    )
    paginator = Paginator(history_qs, _IB_PORTAL_HISTORY_PAGE_SIZE)
    history_page = paginator.get_page(request.GET.get("page", 1))

    history_rows = [
        {
            "obligation": ob,
            # PII discipline (IB-PORTAL-08B section 7): username only —
            # never email/KYC/wallet/balance.
            "trader_label": ob.attribution.referred_user.username if ob.attribution_id else None,
            # Lots: read directly from the already-certified snapshot
            # (basis_quantity is set only by generate_per_lot_obligation()
            # from the source LotExecutionEvent.qty — never divided/
            # derived here). None for non-PER_LOT rows -> template shows "—".
            "lots": ob.basis_quantity,
            "rate_label": (
                f"${ob.applied_fixed_rate}/lot" if ob.applied_fixed_rate is not None
                else (f"{ob.applied_percentage_rate}%" if ob.applied_percentage_rate is not None else None)
            ),
            "status_label": ib_obligation_status_label(ob),
        }
        for ob in history_page.object_list
    ]

    # ── IB-PORTAL-UX-10A — period selector (whitelisted) ────────────────
    period = request.GET.get('period', _IB_DEFAULT_PERIOD)
    if period not in _IB_PERIOD_KEYS:
        period = _IB_DEFAULT_PERIOD
    now = timezone.now()
    period_start = _ib_period_start(period, now)

    # ── Base querysets — every one scoped via the OneToOne attribution
    # join, never a client-suppliable id. Reused for top-4 cards, funnel
    # (all-time), performance series, and financial cards. ──
    registered_qs = ReferralAttribution.objects.filter(referral=ref)
    demo_qs = TradingAccount.objects.filter(
        user__referral_attribution__referral=ref, account_type='DEMO',
    )
    live_qs = TradingAccount.objects.filter(
        user__referral_attribution__referral=ref,
        account_type__in=TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES,
    )
    # FTD — grouped by user (MIN(credited_at) per attributed user with at
    # least one real, credited, non-challenge deposit). .count() on this
    # annotated/grouped queryset counts distinct users reaching the
    # event, not raw deposit rows.
    ftd_qs = (
        Deposit.objects.filter(
            user__referral_attribution__referral=ref, credited=True, challenge_product__isnull=True,
        )
        .values('user_id')
        .annotate(first_dep=Min('credited_at'))
    )

    # ── Top 4 cards: cumulative total + growth vs period_start ──────────
    registered_total, registered_delta = _ib_total_with_delta(registered_qs, 'attributed_at', period_start)
    demo_total, demo_delta = _ib_total_with_delta(demo_qs, 'created_at', period_start)
    live_total, live_delta = _ib_total_with_delta(live_qs, 'created_at', period_start)
    ftd_total = ftd_qs.count()
    if period_start is not None:
        ftd_prev_total = ftd_qs.filter(first_dep__lt=period_start).count()
        ftd_delta = round((ftd_total - ftd_prev_total) / ftd_prev_total * 100, 1) if ftd_prev_total else None
    else:
        ftd_delta = None

    top_cards = {
        'registered': {'value': registered_total, 'delta': registered_delta},
        'demo':       {'value': demo_total, 'delta': demo_delta},
        'live':       {'value': live_total, 'delta': live_delta},
        'ftd':        {'value': ftd_total, 'delta': ftd_delta},
    }

    # ── Funnel — ALWAYS all-time (never period-filtered). Referral.clicks
    # is a single incrementing counter with no per-click timestamp (see
    # referral_click_view()) — there is no real data to compute a
    # period-scoped click count, so the whole funnel stays all-time
    # rather than mixing an all-time stage with period-scoped ones. ──
    # Reuses the already-fetched cumulative totals from the top-4 cards
    # above (registered_total/demo_total/live_total are unfiltered
    # qs.count() results, i.e. all-time) — never re-queries the same
    # count twice.
    funnel_clicks = ref.clicks
    funnel_registered = registered_total
    funnel_demo = demo_total
    funnel_live = live_total
    funnel_ftd = ftd_total
    funnel_stages = [
        {'label': 'Clicks', 'value': funnel_clicks, 'pct': _ib_safe_pct(funnel_clicks, funnel_clicks)},
        {'label': 'Registered', 'value': funnel_registered, 'pct': _ib_safe_pct(funnel_registered, funnel_clicks)},
        {'label': 'Demo Accounts', 'value': funnel_demo, 'pct': _ib_safe_pct(funnel_demo, funnel_clicks)},
        {'label': 'Live Accounts', 'value': funnel_live, 'pct': _ib_safe_pct(funnel_live, funnel_clicks)},
        {'label': 'First-Time Deposit', 'value': funnel_ftd, 'pct': _ib_safe_pct(funnel_ftd, funnel_clicks)},
    ]

    # ── Conversion Rates donuts — same all-time basis as the funnel, for
    # internal consistency (a period-scoped donut next to an all-time
    # funnel would silently disagree with it). Zero-denominator-guarded. ──
    conversion_rates = {
        'registration': {'pct': _ib_safe_pct(funnel_registered, funnel_clicks), 'num': funnel_registered, 'den': funnel_clicks},
        'live':         {'pct': _ib_safe_pct(funnel_live, funnel_registered), 'num': funnel_live, 'den': funnel_registered},
        'ftd':          {'pct': _ib_safe_pct(funnel_ftd, funnel_live), 'num': funnel_ftd, 'den': funnel_live},
    }

    # ── Performance Overview — day-bucketed real series, period-scoped. ──
    performance_series = {
        'registered': _ib_daily_series(registered_qs, 'attributed_at', period_start),
        'demo': _ib_daily_series(demo_qs, 'created_at', period_start),
        'live': _ib_daily_series(live_qs, 'created_at', period_start),
        'deposits': _ib_daily_series(
            Deposit.objects.filter(
                user__referral_attribution__referral=ref, credited=True, challenge_product__isnull=True,
            ),
            'credited_at', period_start, value_expr=Sum('amount_usd'),
        ),
    }
    performance_series_json = json.dumps(performance_series)

    # ── Financial / Activity cards — period-scoped, attributed traders
    # only. Withdrawals mirror DASHBOARD-UX-01B's own definition exactly
    # (status=COMPLETED, the only state where funds actually left).
    # Traded Volume reuses the LotExecutionEvent.qty SSOT (same field,
    # same join pattern as ib_lot_totals()/_lot_sum_subquery() in
    # ib_admin_ops.py) — just my own period window, not a new formula. ──
    ib_deposits_qs = Deposit.objects.filter(
        user__referral_attribution__referral=ref, credited=True, challenge_product__isnull=True,
    )
    ib_withdrawals_qs = WithdrawalRequest.objects.filter(
        user__referral_attribution__referral=ref, status=WithdrawalRequest.STATUS_COMPLETED,
    )
    ib_lots_qs = LotExecutionEvent.objects.filter(
        account__user__referral_attribution__referral=ref,
    )
    if period_start is not None:
        ib_deposits_qs = ib_deposits_qs.filter(credited_at__gte=period_start)
        ib_withdrawals_qs = ib_withdrawals_qs.filter(created_at__gte=period_start)
        ib_lots_qs = ib_lots_qs.filter(created_at__gte=period_start)
    ib_deposits_total = ib_deposits_qs.aggregate(total=Sum('amount_usd'))['total'] or Decimal('0.00')
    ib_withdrawals_total = ib_withdrawals_qs.aggregate(total=Sum('amount_usd'))['total'] or Decimal('0.00')
    ib_traded_volume = ib_lots_qs.aggregate(total=Sum('qty'))['total'] or Decimal('0')

    return render(request, 'simulator/associates.html', {
        'referral':     ref,
        'referral_url': referral_url,
        'active_section': 'associates',
        'is_frozen': ref.risk_status == Referral.RISK_FROZEN,
        'lot_totals': lot_totals,
        'current_rate': current_rule.fixed_amount if current_rule else None,
        'commission_summary': commission_summary,
        'history_page': history_page,
        'history_rows': history_rows,
        # IB-PORTAL-UX-10A — Associates performance dashboard
        'period': period,
        'period_label': _IB_PERIOD_LABELS[period],
        'period_choices': _IB_PERIODS,
        'top_cards': top_cards,
        'funnel_stages': funnel_stages,
        'conversion_rates': conversion_rates,
        'performance_series_json': performance_series_json,
        'has_performance_data': any(performance_series.values()),
        'ib_deposits_total': ib_deposits_total,
        'ib_withdrawals_total': ib_withdrawals_total,
        'ib_traded_volume': ib_traded_volume,
    })


# ─────────────────────────────────────────────────────────────────────────
# IB-PORTAL-UX-10B — Clients. Separate page from the Associates dashboard
# (10A), per the Owner's explicit architecture directive: /associates/
# stays the dashboard, /associates/clients/ is its own view/template, and
# /associates/program/ is reserved (not implemented) for a future
# IB-PORTAL-UX-10C. This view reuses the same real SSOTs as 10A — never a
# second commission/attribution calculation — and the exact same
# OneToOneField join discipline for cross-IB isolation
# (user__referral_attribution__referral=ref /
# account__user__referral_attribution__referral=ref), extended here to
# one additional real field: IBCommissionObligation.attribution, grouped
# per client instead of summed for the whole IB.
#
# Client Status (Owner decision J.1, locked): a purely derived label from
# two real, already-certified facts — never a new model field:
#   Registered — no Live account yet (Live = TradingAccount.
#                WITHDRAWABLE_ACCOUNT_TYPES, same SSOT as 10A).
#   Active     — has a Live account AND at least one LotExecutionEvent in
#                the last 30 days.
#   Dormant    — has a Live account but no LotExecutionEvent in the last
#                30 days.
# Deliberately NOT User.is_active (Owner decision J.1) — that flag is
# account-enabled/disabled, not a commercial trading-activity signal.
# ─────────────────────────────────────────────────────────────────────────

_IB_CLIENTS_PAGE_SIZE = 20
_IB_CLIENTS_STATUS_CHOICES = (
    ('all', 'All'),
    ('registered', 'Registered'),
    ('active', 'Active'),
    ('dormant', 'Dormant'),
)
_IB_CLIENTS_STATUS_KEYS = frozenset(k for k, _ in _IB_CLIENTS_STATUS_CHOICES)
_IB_CLIENTS_ACTIVITY_WINDOW_DAYS = 30


@login_required
def associates_clients_view(request):
    """
    IB-PORTAL-UX-10B. Lists the traders attributed to request.user's own
    Referral — one annotated, paginated query, no N+1 — mirroring the
    exact correlated-subquery discipline simulator/ib_admin_ops.py's own
    ib_directory_queryset() already established for the (unrelated,
    staff-only) IB directory, one level down: there it annotates a list
    of Referral rows; here it annotates a list of this ONE IB's own
    ReferralAttribution rows. ib_admin_ops.py itself is never imported or
    modified here — this is the same PATTERN, reimplemented locally,
    never the same protected staff module.

    PII discipline (identical to associates_view()'s own, IB-PORTAL-08B
    section 7): username only, never email/KYC/wallet/balance/individual
    trades. A client's actual account balance/equity is the client's own
    money, not the IB's business data — never queried or displayed here.

    Cross-IB isolation: every annotation and the search filter are all
    applied to a queryset already scoped by `referral=ref` — a client
    belonging to another IB can never appear, regardless of search/filter
    input (IDOR-safe by construction, same as associates_view()).
    """
    ref, _ = Referral.objects.get_or_create(
        user=request.user,
        defaults={'code': _secrets.token_urlsafe(8)},
    )

    # ── Joined period filter (Owner decision J.2) — reuses the exact
    # same whitelist/resolver as the Associates dashboard (10A), imported
    # as constants only, never shared mutable state. Default 'all': a
    # client list should show every client by default, unlike the
    # dashboard's growth-vs-period cards. ──
    period = request.GET.get('period', 'all')
    if period not in _IB_PERIOD_KEYS:
        period = 'all'
    now = timezone.now()
    period_start = _ib_period_start(period, now)

    status_filter = request.GET.get('status', 'all')
    if status_filter not in _IB_CLIENTS_STATUS_KEYS:
        status_filter = 'all'

    search_q = request.GET.get('q', '').strip()

    activity_since = now - timezone.timedelta(days=_IB_CLIENTS_ACTIVITY_WINDOW_DAYS)

    live_accounts_sq = TradingAccount.objects.filter(
        user=OuterRef('referred_user'), account_type__in=TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES,
    )
    demo_accounts_sq = TradingAccount.objects.filter(
        user=OuterRef('referred_user'), account_type='DEMO',
    )
    recent_lots_sq = LotExecutionEvent.objects.filter(
        account__user=OuterRef('referred_user'), created_at__gte=activity_since,
    )
    ftd_deposits_sq = Deposit.objects.filter(
        user=OuterRef('referred_user'), credited=True, challenge_product__isnull=True,
    )
    deposits_sum_sq = (
        Deposit.objects.filter(
            user=OuterRef('referred_user'), credited=True, challenge_product__isnull=True,
        )
        .order_by().values('user').annotate(total=Sum('amount_usd')).values('total')
    )
    withdrawals_sum_sq = (
        WithdrawalRequest.objects.filter(
            user=OuterRef('referred_user'), status=WithdrawalRequest.STATUS_COMPLETED,
        )
        .order_by().values('user').annotate(total=Sum('amount_usd')).values('total')
    )
    lots_sum_sq = (
        LotExecutionEvent.objects.filter(account__user=OuterRef('referred_user'))
        .order_by().values('account__user').annotate(total=Sum('qty')).values('total')
    )
    commission_sum_sq = (
        IBCommissionObligation.objects.filter(attribution=OuterRef('pk'))
        .order_by().values('attribution').annotate(total=Sum('calculated_amount')).values('total')
    )
    ftd_date_sq = ftd_deposits_sq.order_by('credited_at').values('credited_at')[:1]

    _money = DecimalField(max_digits=18, decimal_places=2)
    _lots = DecimalField(max_digits=18, decimal_places=6)

    clients_qs = (
        ReferralAttribution.objects.filter(referral=ref)
        .select_related('referred_user')
        .annotate(
            has_live=Exists(live_accounts_sq),
            has_demo=Exists(demo_accounts_sq),
            has_ftd=Exists(ftd_deposits_sq),
            ftd_date=Subquery(ftd_date_sq),
            recently_active=Exists(recent_lots_sq),
            deposits_total=Coalesce(Subquery(deposits_sum_sq, output_field=_money), Decimal('0.00')),
            withdrawals_total=Coalesce(Subquery(withdrawals_sum_sq, output_field=_money), Decimal('0.00')),
            traded_volume=Coalesce(Subquery(lots_sum_sq, output_field=_lots), Decimal('0')),
            commission_total=Coalesce(Subquery(commission_sum_sq, output_field=_money), Decimal('0.00')),
        )
    )

    if period_start is not None:
        clients_qs = clients_qs.filter(attributed_at__gte=period_start)
    if search_q:
        clients_qs = clients_qs.filter(referred_user__username__icontains=search_q)
    if status_filter == 'registered':
        clients_qs = clients_qs.filter(has_live=False)
    elif status_filter == 'active':
        clients_qs = clients_qs.filter(has_live=True, recently_active=True)
    elif status_filter == 'dormant':
        clients_qs = clients_qs.filter(has_live=True, recently_active=False)

    clients_qs = clients_qs.order_by('-attributed_at')

    paginator = Paginator(clients_qs, _IB_CLIENTS_PAGE_SIZE)
    page = paginator.get_page(request.GET.get('page', 1))

    client_rows = []
    for row in page.object_list:
        if not row.has_live:
            status_label = 'Registered'
        elif row.recently_active:
            status_label = 'Active'
        else:
            status_label = 'Dormant'
        client_rows.append({
            'attribution': row,
            'username': row.referred_user.username,
            'joined_at': row.attributed_at,
            'has_demo': row.has_demo,
            'has_live': row.has_live,
            'ftd_date': row.ftd_date,
            'deposits_total': row.deposits_total,
            'traded_volume': row.traded_volume,
            'commission_total': row.commission_total,
            'status_label': status_label,
        })

    return render(request, 'simulator/associates_clients.html', {
        'referral': ref,
        'active_section': 'associates_clients',
        'is_frozen': ref.risk_status == Referral.RISK_FROZEN,
        'period': period,
        'period_label': _IB_PERIOD_LABELS.get(period, 'All'),
        'period_choices': _IB_PERIODS,
        'status_filter': status_filter,
        'status_choices': _IB_CLIENTS_STATUS_CHOICES,
        'search_q': search_q,
        'client_rows': client_rows,
        'page': page,
        'total_clients': paginator.count,
    })


# ─────────────────────────────────────────────────────────────────────────
# IB-PORTAL-UX-10C — Affiliate Program (read-only). Third and final page
# of the Associates module authorized so far (Dashboard=10A, Clients=10B,
# Programa=10C) — separate view/template, per the same architecture
# directive as 10B. Reuses ib_admin_ops.ib_effective_rate() completely
# unmodified — never a second rule-resolution implementation here. No
# rate/rule is ever edited from this page (staff/admin-only, unchanged).
#
# Compensation types shown (IB-PORTAL-UX-10C audit, section C): PER_LOT,
# TRADING_COMMISSION_REVENUE_SHARE, SPREAD_REVENUE_SHARE. CPA_BONUS is
# deliberately EXCLUDED — the audit confirmed it has a rule_type and DB
# constraints but no generate_*_obligation()/sweep_* anywhere in
# ib_commission.py/ib_commission_triggers.py, i.e. it cannot actually
# produce an obligation today. Never presented as an active program
# component, per explicit Owner instruction.
#
# A rule_type with no currently-effective rule (ib_effective_rate()
# returns (None, ...)) is rendered as "Not configured" — never a
# fabricated $0/0% standing in for "no rule". Sub-IB is a fixed, honest
# empty state (10C audit section H: zero parent/child/upline schema
# exists anywhere today) — never invented levels/percentages.
# ─────────────────────────────────────────────────────────────────────────

_IB_PROGRAM_COMPENSATION_TYPES = (
    (IBCommissionRule.RULE_PER_LOT, 'Per Lot', 'fixed', '$ / lot'),
    (IBCommissionRule.RULE_TRADING_COMMISSION_REVENUE_SHARE, 'Trading Commission Revenue Share', 'percentage', '%'),
    (IBCommissionRule.RULE_SPREAD_REVENUE_SHARE, 'Spread Revenue Share', 'percentage', '%'),
)


def _human_decimal(value):
    """
    IB-PORTAL-UX-10C Owner Visual Review FIX-02 — display-only trailing-
    zero stripping for a percentage rate (20.000 -> "20", 12.500 ->
    "12.5", 12.250 -> "12.25", 33.333 -> "33.333", nothing lost). Never
    touches the underlying Decimal — this returns a new str, the
    IBCommissionRule.percentage field/value passed in is untouched by
    construction (Decimal formatting is non-mutating). Deliberately NOT
    floatformat:"-2": that filter only omits the decimal part entirely
    for a whole number and otherwise pads to a fixed width (confirmed
    empirically: floatformat:"-2" on Decimal('12.500') renders "12.50",
    not the desired "12.5") — this strips every trailing zero, never
    just up to a fixed precision.
    """
    s = format(value, 'f')
    if '.' in s:
        s = s.rstrip('0').rstrip('.')
    return s


@login_required
@require_GET
def associates_program_view(request):
    """
    IB-PORTAL-UX-10C. Strictly scoped to request.user's own Referral,
    exactly like associates_view()/associates_clients_view() — no ID is
    ever accepted from GET/POST to change scope (IDOR-safe by
    construction). Read-only: no POST handling, no mutation path exists
    on this view at all.
    """
    ref, _ = Referral.objects.get_or_create(
        user=request.user,
        defaults={'code': _secrets.token_urlsafe(8)},
    )

    from .ib_admin_ops import ib_effective_rate

    components = []
    for rule_type, label, unit, unit_label in _IB_PROGRAM_COMPENSATION_TYPES:
        rule, source = ib_effective_rate(ref, rule_type)
        if rule is not None:
            raw_value = rule.fixed_amount if unit == 'fixed' else rule.percentage
            components.append({
                'rule_type': rule_type,
                'label': label,
                'unit': unit,
                'unit_label': unit_label,
                'active': True,
                'value': raw_value,  # untouched Decimal — used by tests/any future calculation
                'value_display': _human_decimal(raw_value) if unit == 'percentage' else None,
                'source': source,  # 'per-IB' or 'global'
                'effective_from': rule.effective_from,
                'effective_until': rule.effective_until,
            })
        else:
            # rule is None for "no rule resolves" AND for "ambiguous" —
            # both cases are shown identically as Not Configured to the
            # IB (an internal resolution ambiguity is a staff/Risk Desk
            # concern, never surfaced here); never a fabricated rate.
            components.append({
                'rule_type': rule_type, 'label': label, 'unit': unit,
                'unit_label': unit_label, 'active': False,
            })

    from .models import IBNetworkLink
    from .ib_percentage import resolve_percentage_plan
    from django.core.exceptions import ValidationError as PlanValidationError
    network_plan_error = False
    try:
        network_plan = resolve_percentage_plan(ref)
    except PlanValidationError:
        network_plan, network_plan_error = None, True
    network_rule, _ = ib_effective_rate(ref, IBCommissionRule.RULE_SUB_IB_PER_LOT)
    network_children = Paginator(IBNetworkLink.objects.filter(parent=ref).select_related('child__user').order_by('pk'), 25).get_page(request.GET.get('network_page'))
    network_parent = IBNetworkLink.objects.filter(child=ref).select_related('parent').first()
    active_component_count = sum(1 for c in components if c['active'])
    return render(request, 'simulator/associates_program.html', {
        'referral': ref,
        'active_section': 'associates_program',
        'is_frozen': ref.risk_status == Referral.RISK_FROZEN,
        'components': components,
        'has_active_component': active_component_count > 0,
        'active_component_count': active_component_count,
        'network_rule': network_rule,
        'network_plan': network_plan,
        'network_plan_error': network_plan_error,
        'network_children': network_children,
        'network_parent': network_parent,
    })


def referral_click_view(request, code):
    from django.db.models import F

    from .referral_attribution import record_referral_click

    response = redirect('simulator:register')
    try:
        updated = Referral.objects.filter(code=code).update(clicks=F('clicks') + 1)
        if updated:
            # IB-ATTRIBUTION-FOUNDATION-01 — only write an attribution
            # signal for a code that genuinely exists; first-valid-
            # referral-wins is enforced inside record_referral_click().
            record_referral_click(request, response, code)
    except Exception:
        logger.exception("[referral_click_view] unexpected error for code=%s", code)
    return response


@login_required
def bonuses_view(request):
    now     = timezone.now()
    bonuses = Bonus.objects.filter(active=True).order_by('-created_at')
    live    = [b for b in bonuses if not b.is_expired]
    expired = Bonus.objects.filter(active=False).order_by('-created_at')[:6]
    return render(request, 'simulator/bonuses.html', {
        'bonuses':  live,
        'expired':  expired,
        'active_section': 'bonuses',
    })


@login_required
def documents_view(request):
    docs = BrokerDocument.objects.filter(public=True)
    by_category = {}
    for cat_key, cat_label in BrokerDocument.CATEGORIES:
        cat_docs = [d for d in docs if d.category == cat_key]
        if cat_docs:
            by_category[cat_label] = cat_docs
    return render(request, 'simulator/documents.html', {
        'by_category': by_category,
        'total':       docs.count(),
        'active_section': 'documents',
    })


@login_required
def experts_view(request):
    eas = ExpertAdvisor.objects.filter(active=True).order_by('category', 'name')
    by_category = {}
    for cat_key, cat_label in ExpertAdvisor.EA_CATEGORIES:
        cat_eas = [e for e in eas if e.category == cat_key]
        if cat_eas:
            by_category[cat_label] = cat_eas
    return render(request, 'simulator/experts.html', {
        'by_category': by_category,
        'total':       eas.count(),
        'active_section': 'experts',
    })


# ─────────────────────────────────────────────────────────────────────────────
# ─────────────────────────────────────────────────────────────────────────────
# User Profile
# ─────────────────────────────────────────────────────────────────────────────

@login_required
def profile_view(request):
    """GET /profile/ — view and edit basic profile (first/last name)."""
    saved = False
    if request.method == "POST":
        form = UserProfileForm(request.POST, instance=request.user)
        if form.is_valid():
            form.save()
            return redirect("simulator:profile")
    else:
        form = UserProfileForm(instance=request.user)
        saved = request.GET.get("saved") == "1"

    try:
        kyc_status = request.user.kyc_profile.status
    except KYCProfile.DoesNotExist:
        kyc_status = KYCProfile.STATUS_NOT_STARTED

    from .models import TOTPDevice as _TOTPDevice
    totp_enabled = _TOTPDevice.objects.filter(user=request.user, confirmed=True).exists()

    return render(request, "simulator/profile.html", {
        "form":           form,
        "kyc_status":     kyc_status,
        "email_verified": _is_email_verified(request.user),
        "totp_enabled":   totp_enabled,
        "active_section": "profile",
    })


# KYC — Know Your Customer verification
# ─────────────────────────────────────────────────────────────────────────────

@login_required
@never_cache
def kyc_view(request):
    from . import aml
    if request.GET.get("paso") == "cumplimiento":
        return aml.submit(request)
    # Keep both uploads on the KYC endpoint with its existing body-size limit.
    if request.GET.get("paso") == "domicilio":
        from .residence import submit_proof
        return submit_proof(request)

    kyc, _ = KYCProfile.objects.get_or_create(user=request.user)

    editable = kyc.status in (KYCProfile.STATUS_NOT_STARTED, KYCProfile.STATUS_REJECTED)
    form     = None

    if editable:
        if request.method == "POST":
            # AUDIT-03 — locked re-read, same discipline as admin.py's
            # approve_kyc()/reject_kyc(): a double-submit from the same user
            # (two tabs, double-click) must not fire two audit events, and
            # must not let the second request act on a stale in-memory
            # status read before either request acquired the lock.
            with transaction.atomic():
                kyc = KYCProfile.objects.select_for_update().get(pk=kyc.pk)
                if kyc.status not in (KYCProfile.STATUS_NOT_STARTED, KYCProfile.STATUS_REJECTED):
                    return redirect("simulator:kyc")  # lost the race — nothing to do

                was_rejected = (kyc.status == KYCProfile.STATUS_REJECTED)
                form = KYCProfileForm(request.POST, request.FILES, instance=kyc)
                if form.is_valid():
                    kyc            = form.save(commit=False)
                    kyc.status     = KYCProfile.STATUS_PENDING
                    kyc.submitted_at = timezone.now()
                    kyc.reviewed_at  = None
                    kyc.reviewed_by  = None
                    kyc.rejection_reason = ""
                    kyc.save()
                    # AUDIT-03 — only on the REJECTED -> PENDING transition;
                    # the first-ever submission (NOT_STARTED -> PENDING) has
                    # nothing to preserve, no event needed. Written AFTER
                    # kyc.save(), inside the same transaction — the earlier
                    # compliance.kyc_rejected event already recorded who
                    # rejected it, when, and why, permanently; this event
                    # only needs to record that the wipe-triggering
                    # transition happened, and to whom.
                    if was_rejected:
                        from . import broker_audit as _audit
                        _audit.record_compliance_event(
                            event_type=_audit.EV_KYC_RESUBMITTED,
                            severity=_audit.Severity.INFO,
                            actor_type=_audit.ActorType.TRADER,
                            user=request.user,
                            source_module="simulator.views",
                            description=f"KYC profile #{kyc.pk} resubmitted after rejection",
                            metadata={
                                "kyc_profile_id": kyc.pk,
                                "status_before": "rejected",
                                "status_after": "pending",
                            },
                        )
                    return redirect("simulator:kyc")
        else:
            form = KYCProfileForm(instance=kyc)

    from .residence import residence_context
    return render(request, "simulator/kyc.html", {
        **residence_context(kyc),
        **aml.customer_context(request, kyc),
        "countries": aml.options(aml.COUNTRIES, aml.language(request)),
        "selected_country": aml.country_code(form["country"].value()) if form else "",
        "kyc":            kyc,
        "form":           form,
        "editable":       editable,
        "active_section": "kyc",
    })


# ===================================================
# INTERNAL CHALLENGE STATUS API  (Phase 5G)
# ===================================================

def _check_status_token(request) -> bool:
    """Return True if the request carries a valid CHALLENGE_STATUS_API_TOKEN."""
    configured = getattr(settings, "CHALLENGE_STATUS_API_TOKEN", "").strip()
    if not configured:
        return False
    auth = request.META.get("HTTP_AUTHORIZATION", "")
    if not auth.startswith("Bearer "):
        return False
    provided = auth[len("Bearer "):].strip()
    import hmac as _hmac_tok
    return _hmac_tok.compare_digest(configured, provided)


def _enrollment_snapshot(enrollment) -> dict:
    """
    Build the read-only status payload for *enrollment*.

    Uses challenge_engine internal helpers (pure DB reads, no side effects).
    The active account depends on enrollment status:
      PHASE_1  → phase1_account
      PHASE_2  → phase2_account
      FUNDED   → funded_account
      FAILED   → last non-null account in phase order
    """
    from simulator.challenge_engine import (
        _trading_days,
        _realized_dd_pct,
        _daily_realized_dd_pct,
        _days_elapsed,
        _profit_pct,
        _phase_rules,
    )

    st       = enrollment.status
    product  = enrollment.product
    CE       = ChallengeEnrollment

    # --- resolve active account ------------------------------------------------
    if st == CE.ST_PHASE_1:
        account = enrollment.phase1_account
    elif st == CE.ST_PHASE_2:
        account = enrollment.phase2_account
    elif st == CE.ST_FUNDED:
        account = enrollment.funded_account
    else:  # FAILED / WITHDRAWN — use last known account
        account = (
            enrollment.phase2_account
            or enrollment.phase1_account
        )

    # --- is_passing / fail_reason ----------------------------------------------
    if st == CE.ST_FUNDED:
        is_passing  = True
        fail_reason = None
    elif st == CE.ST_FAILED:
        is_passing  = False
        fail_reason = enrollment.failure_reason
    else:
        is_passing  = True   # still active — optimistic until rules say otherwise
        fail_reason = None

    # --- evaluation_status (mirrors engine constants without calling evaluator) -
    if st in (CE.ST_PHASE_1, CE.ST_PHASE_2):
        evaluation_status = "IN_PROGRESS"
    elif st == CE.ST_FUNDED:
        evaluation_status = "PASSED"
    else:
        evaluation_status = "FAILED"

    # --- account-level metrics (all None-safe) ---------------------------------
    if account:
        rules              = _phase_rules(enrollment)
        balance            = float(account.balance)
        equity             = float(account.equity)
        account_size       = float(account.initial_balance or account.balance)
        profit_prog_pct    = float(_profit_pct(account))
        daily_dd_pct       = float(_daily_realized_dd_pct(account))
        max_dd_pct         = float(_realized_dd_pct(account))
        trading_days_done  = _trading_days(account)
        days_elapsed       = _days_elapsed(account)

        profit_target_pct_val  = float(rules.get("profit_target_pct", 0))
        max_drawdown_limit_pct = float(rules.get("max_drawdown_pct", 0))
        daily_loss_limit_pct   = float(rules.get("max_daily_loss_pct", 0))
        min_trading_days_req   = int(rules.get("min_trading_days", 0))
        max_duration_days      = int(rules.get("max_duration_days", 0))
        days_remaining         = max(0, max_duration_days - days_elapsed)
    else:
        balance = equity = account_size = profit_prog_pct = None
        daily_dd_pct = max_dd_pct = None
        trading_days_done = days_elapsed = 0
        profit_target_pct_val = max_drawdown_limit_pct = daily_loss_limit_pct = None
        min_trading_days_req = max_duration_days = days_remaining = None

    # --- URLs ------------------------------------------------------------------
    account_id = account.pk if account else None
    login_url   = "/login/"
    trading_url = f"/dashboard/{account_id}/" if account_id else "/dashboard/"

    return {
        "ok":                          True,
        "external_event_id":           enrollment.external_event_id,
        "product_external_code":       product.external_code,
        "product_name":                product.name,
        "enrollment_id":               enrollment.pk,
        "account_id":                  account_id,
        "account_type":                account.account_type if account else None,
        "phase":                       account.phase if account else None,
        "status":                      st,
        "balance":                     balance,
        "equity":                      equity,
        "account_size":                account_size,
        "profit_target_pct":           profit_target_pct_val,
        "profit_target_progress_pct":  profit_prog_pct,
        "daily_drawdown_pct":          daily_dd_pct,
        "max_drawdown_limit_pct":      max_drawdown_limit_pct,
        "max_drawdown_pct":            max_dd_pct,
        "daily_loss_limit_pct":        daily_loss_limit_pct,
        "min_trading_days_current":    trading_days_done,
        "min_trading_days_required":   min_trading_days_req,
        "days_remaining":              days_remaining,
        "evaluation_status":           evaluation_status,
        "is_passing":                  is_passing,
        "fail_reason":                 fail_reason,
        "failed_at_phase":             enrollment.failed_at_phase,
        "login_url":                   login_url,
        "trading_url":                 trading_url,
    }


@csrf_exempt
def challenge_status_view(request, external_event_id: str):
    """
    GET /api/internal/challenge/status/<external_event_id>/

    Read-only endpoint consumed by Vital Trader to display challenge progress.
    Requires: Authorization: Bearer <CHALLENGE_STATUS_API_TOKEN>
    """
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    if not _check_status_token(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)

    enrollment = (
        ChallengeEnrollment.objects
        .select_related("product", "user", "phase1_account", "phase2_account", "funded_account")
        .filter(external_event_id=external_event_id)
        .first()
    )
    if enrollment is None:
        return JsonResponse({"error": "Enrollment not found"}, status=404)

    return JsonResponse(_enrollment_snapshot(enrollment))


# ── Email verification ────────────────────────────────────────────────────────

def verify_email_view(request, token: str):
    """
    GET /verify-email/<token>/
    Validates the signed token, marks EmailVerification.verified=True.
    Does not require login — link is opened from the user's email client.
    """
    from .email_verification import verify_email_token as _check_token

    user_pk = _check_token(token)
    context: dict = {}

    if user_pk is None:
        context["success"] = False
        context["message"] = "El enlace de verificación es inválido o ha expirado."
    else:
        try:
            from django.contrib.auth import get_user_model as _gum
            _User = _gum()
            user = _User.objects.get(pk=user_pk)
            ev, _ = EmailVerification.objects.get_or_create(user=user)
            if not ev.verified:
                ev.verified    = True
                ev.verified_at = timezone.now()
                ev.save(update_fields=["verified", "verified_at"])
                logger.info("[email_verify] user=%s email verified", user.username)
            context["success"] = True
            context["message"] = "¡Tu email ha sido verificado exitosamente!"
        except Exception as exc:
            logger.error("[email_verify] error: %s", exc)
            context["success"] = False
            context["message"] = "No se pudo completar la verificación. Intenta de nuevo."

    return render(request, "simulator/email_verify.html", context)


@login_required
def accept_terms_view(request):
    """
    GET  /legal/accept/        — show terms + risk disclaimer checkboxes.
    POST /legal/accept/        — validate, persist TermsAcceptance, redirect.

    Supports ?next=<path> to return user to their original destination.
    """
    _next = request.GET.get("next") or request.POST.get("next") or ""
    if _next and not _next.startswith("/"):
        _next = ""  # reject absolute URLs / off-site redirects

    # If already accepted, fast-forward
    if _has_accepted_terms(request.user):
        return redirect(_next or reverse("simulator:home"))

    error = None
    if request.method == "POST":
        required = ["accept_terms", "accept_risk", "accept_withdrawal_policy", "understand_risk"]
        if not all(request.POST.get(f) for f in required):
            error = "Debes marcar todas las casillas para continuar."
        else:
            TermsAcceptance.objects.get_or_create(
                user=request.user,
                terms_version=TERMS_VERSION,
                risk_disclaimer_version=RISK_DISCLOSURE_VERSION,
                defaults={
                    "ip_address": get_client_ip(request),
                    "user_agent": request.META.get("HTTP_USER_AGENT", "")[:512],
                },
            )
            logger.info("[accept_terms] user=%s terms=%s risk=%s",
                        request.user.username, TERMS_VERSION, RISK_DISCLOSURE_VERSION)
            return redirect(_next or reverse("simulator:home"))

    return render(request, "simulator/terms_accept.html", {
        "error":          error,
        "next":           _next,
        "terms_version":  TERMS_VERSION,
        "risk_version":   RISK_DISCLOSURE_VERSION,
        "active_section": "legal",
    })


@login_required
def resend_verification_view(request):
    """POST /resend-verification/ — re-queues the verification email."""
    if request.method != "POST":
        return redirect("simulator:home")

    try:
        ev = request.user.email_verification
        if ev.verified:
            return redirect("simulator:home")
    except EmailVerification.DoesNotExist:
        EmailVerification.objects.create(user=request.user, verified=False)

    try:
        from .email_verification import make_email_token as _make_token
        from .tasks import send_email_async as _send_async
        _token = _make_token(request.user.pk)
        _verify_url = (
            settings.SITE_URL + reverse("simulator:verify_email", args=[_token])
        )
        _send_async.delay(
            subject="Verifica tu email — TRX Simulator",
            message=(
                f"Hola {request.user.username},\n\n"
                f"Verifica tu email visitando:\n{_verify_url}\n\n"
                "El enlace expira en 48 horas."
            ),
            recipient_list=[request.user.email],
        )
        logger.info("[resend_verification] sent to user=%s", request.user.username)
    except Exception as exc:
        logger.warning("[resend_verification] email failed user=%s: %s",
                       request.user.username, exc)

    return redirect("simulator:home")


# ─────────────────────────────────────────────────────────────────────────────
# Support Tickets
# ─────────────────────────────────────────────────────────────────────────────

def _create_support_ticket(user, *, category, subject, message):
    """
    Shared validation + creation logic for a new SupportTicket.

    CUSTOMER-SUPPORT-01C.1 — extracted from support_view() so the widget's
    new-ticket endpoint (support_widget_new_view) reuses the EXACT same
    validation/creation/email rules rather than a second implementation
    ("No duplicar implementación si helper/service puede reutilizarse
    safely"). Behavior is unchanged from the original inline version.

    Returns (ticket, error) — exactly one of the two is not None.
    """
    valid_categories = {c for c, _ in SupportTicket.CATEGORY_CHOICES}
    if not category or category not in valid_categories:
        return None, "Selecciona una categoría válida."
    if not subject:
        return None, "El asunto es obligatorio."
    if len(subject) > 200:
        return None, "El asunto no puede superar los 200 caracteres."
    if not message:
        return None, "El mensaje es obligatorio."

    ticket = SupportTicket.objects.create(
        user     = user,
        category = category,
        subject  = subject,
        message  = message,
        status   = SupportTicket.STATUS_OPEN,
        priority = SupportTicket.PRIORITY_NORMAL,
    )
    logger.info("[support] ticket created user=%s subject=%r", user.username, subject)
    try:
        from .support_emails import send_support_ticket_created_email
        send_support_ticket_created_email(ticket)
    except Exception as mail_exc:
        logger.warning("[support] user email failed ticket=%d: %s", ticket.id, mail_exc)
    try:
        from .support_emails import send_support_ticket_admin_email
        send_support_ticket_admin_email(ticket)
    except Exception as mail_exc:
        logger.warning("[support] admin email failed ticket=%d: %s", ticket.id, mail_exc)
    return ticket, None


@login_required
def support_view(request):
    success = False
    error   = None

    if request.method == "POST":
        category = request.POST.get("category", "").strip()
        subject  = request.POST.get("subject",  "").strip()
        message  = request.POST.get("message",  "").strip()
        ticket, error = _create_support_ticket(request.user, category=category, subject=subject, message=message)
        success = ticket is not None

    recent_tickets = list(
        SupportTicket.objects
        .filter(user=request.user)
        .order_by("-created_at")[:10]
    )
    # CUSTOMER-SUPPORT-01C — "Respuesta disponible" now reflects a real,
    # readable staff reply (a CUSTOMER_VISIBLE SupportMessage authored
    # by someone other than the ticket's own owner), not the legacy
    # admin_note field the 01B Support Panel never writes to. Small,
    # bounded (<=10 tickets) per-ticket query — acceptable for this list
    # size; not worth a more complex annotate()/Exists() for V1.
    for t in recent_tickets:
        t.has_staff_reply = t.messages.filter(
            visibility=SupportMessage.VISIBILITY_CUSTOMER,
        ).exclude(author_id=request.user.pk).exists()

    return render(request, "simulator/support.html", {
        "tickets":        recent_tickets,
        "category_choices": SupportTicket.CATEGORY_CHOICES,
        "success":        success,
        "error":          error,
        "active_section": "support",
    })


# ── CUSTOMER-SUPPORT-01C — customer ticket detail / reply / close / reopen ──
#
# Every route here resolves the ticket via get_object_or_404(SupportTicket,
# pk=pk, user=request.user) — own ticket -> 200, foreign ticket -> 404
# (never 403; matches secure_media.py's own IDOR-hardening rationale: an
# authenticated user probing ids cannot distinguish "exists but not
# yours" from "does not exist"). No route trusts a ticket id from POST
# body — only from the URL, resolved through this same ownership filter.
#
# All status mutation goes through support_status.apply_transition() —
# no ad-hoc ticket.status assignment anywhere below.

def _build_customer_thread(ticket):
    """
    Shared thread-building — used by both the full customer detail page
    and the widget fragments (CUSTOMER-SUPPORT-01C.1), so the
    CUSTOMER_VISIBLE-only query lives in exactly one place. Query-level
    exclusion of INTERNAL rows — never fetched, never placed in any
    context, never a "fetch all then hide" pattern.
    """
    thread = [{
        "kind": "original",
        "author_username": ticket.user.username,
        "author_role": SupportMessage.ROLE_CLIENT,
        "body": ticket.message,
        "created_at": ticket.created_at,
    }]
    for m in ticket.messages.filter(
        visibility=SupportMessage.VISIBILITY_CUSTOMER,
    ).select_related("author").order_by("created_at"):
        thread.append({
            "kind": "message",
            "author_username": m.author.username,
            "author_role": m.author_role,
            "body": m.body,
            "created_at": m.created_at,
        })
    return thread


def _apply_customer_reply(ticket, user, body):
    """
    Shared reply logic — used by both support_ticket_reply_view() (full
    page) and support_widget_reply_view() (CUSTOMER-SUPPORT-01C.1), so
    there is exactly one implementation of "what a customer reply does
    to a ticket's status." Behavior identical to the original inline
    version in support_ticket_reply_view().
    """
    from .support_status import apply_transition

    current = ticket.status
    if current in (SupportTicket.STATUS_RESOLVED, SupportTicket.STATUS_CLOSED):
        apply_transition(ticket, SupportTicket.STATUS_OPEN, actor=user)
    elif current in (SupportTicket.STATUS_OPEN, SupportTicket.STATUS_PENDING, SupportTicket.STATUS_PENDING_CUSTOMER):
        apply_transition(ticket, SupportTicket.STATUS_PENDING_SUPPORT, actor=user)
    # PENDING_SUPPORT: already exactly where a customer reply should
    # leave it — no-op, no transition call needed.
    # ESCALATED: status untouched, message still created below — an
    # Ops-owned ticket's status is untouched by any reply, staff or
    # client (same rule 01B's staff reply path already follows).

    return SupportMessage.objects.create(
        ticket=ticket, author=user, author_role=SupportMessage.ROLE_CLIENT,
        body=body, visibility=SupportMessage.VISIBILITY_CUSTOMER,
    )


@login_required
def support_ticket_detail_view(request, pk):
    from .support_status import legal_next_statuses

    ticket = get_object_or_404(SupportTicket, pk=pk, user=request.user)
    thread = _build_customer_thread(ticket)
    next_statuses = legal_next_statuses(ticket, request.user)

    return render(request, "simulator/support_ticket_detail.html", {
        "ticket": ticket,
        "thread": thread,
        "can_close": SupportTicket.STATUS_CLOSED in next_statuses,
        "can_reopen": SupportTicket.STATUS_OPEN in next_statuses,
        "active_section": "support",
    })


@login_required
@require_POST
def support_ticket_reply_view(request, pk):
    ticket = get_object_or_404(SupportTicket, pk=pk, user=request.user)
    body = request.POST.get("body", "").strip()
    if not body:
        messages.error(request, "El mensaje no puede estar vacío.")
        return redirect("simulator:support_ticket_detail", pk=ticket.pk)

    _apply_customer_reply(ticket, request.user, body)
    return redirect("simulator:support_ticket_detail", pk=ticket.pk)


@login_required
@require_POST
def support_ticket_close_view(request, pk):
    from .support_status import apply_transition, IllegalTransition

    ticket = get_object_or_404(SupportTicket, pk=pk, user=request.user)
    try:
        apply_transition(ticket, SupportTicket.STATUS_CLOSED, actor=request.user)
    except IllegalTransition:
        # Structurally not closable right now (e.g. ESCALATED — no row
        # takes an escalated ticket straight to CLOSED for any actor,
        # staff included; it must be resolved by Ops first).
        messages.error(request, "Este ticket no puede cerrarse desde su estado actual.")
    return redirect("simulator:support_ticket_detail", pk=ticket.pk)


@login_required
@require_POST
def support_ticket_reopen_view(request, pk):
    from .support_status import apply_transition, IllegalTransition

    ticket = get_object_or_404(SupportTicket, pk=pk, user=request.user)
    try:
        apply_transition(ticket, SupportTicket.STATUS_OPEN, actor=request.user)
    except IllegalTransition:
        messages.error(request, "Este ticket no puede reabrirse desde su estado actual.")
    return redirect("simulator:support_ticket_detail", pk=ticket.pk)


# ─────────────────────────────────────────────────────────────────────────────
# CUSTOMER-SUPPORT-01C.1 — floating chat widget
#
# Architectural principle: NOT a second support system. Every endpoint
# here reuses SupportTicket/SupportMessage, the exact same ownership
# filter (get_object_or_404(..., user=request.user)), the same
# CUSTOMER_VISIBLE-only thread query (_build_customer_thread), and the
# same reply/creation logic (_apply_customer_reply/_create_support_ticket)
# as the full /support/ pages above — never a parallel implementation.
# Every view here returns an HTML FRAGMENT (not a full base_app.html
# page) that the widget's vanilla-JS shell (base_app.html) swaps
# directly into the panel body — no JSON API, no client-side rendering
# framework.
# ─────────────────────────────────────────────────────────────────────────────

# CUSTOMER-SUPPORT-01C.1 §14 — friendly labels only for DISPLAY; the
# underlying SupportTicket.status values are completely unchanged (no
# new status values, legacy PENDING mapped the same as PENDING_SUPPORT
# since it behaves identically per support_status.py).
_WIDGET_STATUS_LABELS = {
    SupportTicket.STATUS_OPEN:             "Abierto",
    SupportTicket.STATUS_PENDING:          "Esperando soporte",
    SupportTicket.STATUS_PENDING_SUPPORT:  "Esperando soporte",
    SupportTicket.STATUS_PENDING_CUSTOMER: "Esperando tu respuesta",
    SupportTicket.STATUS_ESCALATED:        "Revisión especializada",
    SupportTicket.STATUS_RESOLVED:         "Resuelto",
    SupportTicket.STATUS_CLOSED:           "Cerrado",
}


def _widget_ticket_context(ticket, user, *, error=None):
    from .support_status import legal_next_statuses

    next_statuses = legal_next_statuses(ticket, user)
    return {
        "ticket": ticket,
        "thread": _build_customer_thread(ticket),
        "status_label": _WIDGET_STATUS_LABELS.get(ticket.status, ticket.get_status_display()),
        "can_close": SupportTicket.STATUS_CLOSED in next_statuses,
        "error": error,
    }


@never_cache
@login_required
def support_widget_view(request):
    """
    MANUAL-CERTIFICATION-FIX (CUSTOMER-SUPPORT-01D) — @never_cache is
    required on every /support/widget/* fragment view. These responses
    carry no Cache-Control header by default, so a browser's fetch()
    (default cache mode) can silently replay an earlier-cached response
    body instead of re-hitting the server — e.g. a customer who had
    this widget open before a deploy could keep seeing the previous
    fragment on subsequent opens even though the server-side logic is
    already correct. @never_cache forces
    "Cache-Control: no-cache, no-store, must-revalidate" + Expires/
    Pragma headers on every widget fragment response, guaranteeing the
    live server-rendered state (ticket-based routing, KB entry point,
    etc.) is what's shown.

    GET /support/widget/ — MANUAL-CERTIFICATION-FIX-03 product decision:
    the widget ALWAYS opens on the Knowledge Base home, regardless of
    whether the customer has an existing open/pending/escalated ticket.
    The prior 01C.1 "auto-select the most recent non-CLOSED ticket"
    rule (_active_widget_ticket(), now removed — it had no other
    caller) actively blocked the KB home from ever being reachable for
    a customer with any non-CLOSED ticket, which defeats the whole
    point of the 01D redesign. Existing conversations remain fully
    reachable — explicitly, never automatically — via "Mis
    conversaciones" (support_widget_conversations_view below).
    """
    from .support_knowledge import service as kb

    return render(request, "simulator/support_widget/_empty.html", {
        "kb_categories": kb.list_categories(),
    })


@never_cache
@login_required
def support_widget_ticket_view(request, pk):
    """GET /support/widget/ticket/<pk>/ — a SPECIFIC ticket's thread
    fragment (used right after creating a new ticket, so the widget
    opens it directly). Same ownership filter as every other
    ticket-specific customer route — foreign ticket -> 404."""
    ticket = get_object_or_404(SupportTicket, pk=pk, user=request.user)
    return render(
        request, "simulator/support_widget/_thread.html",
        _widget_ticket_context(ticket, request.user),
    )


@never_cache
@login_required
def support_widget_conversations_view(request):
    """GET /support/widget/conversations/ — MANUAL-CERTIFICATION-FIX-03
    "Mis conversaciones": the ONLY place existing tickets are reachable
    from now that the widget no longer auto-opens one. Same ownership
    filter (.filter(user=request.user)) as every other customer support
    route — a foreign ticket is never listed here, and clicking through
    still goes via support_widget_ticket_view's own
    get_object_or_404(..., user=request.user), so this list can't be
    used to bypass that boundary even if tampered with client-side.
    Only customer-safe summary fields are exposed (subject, category
    label, friendly status label, updated_at, ticket number) — never
    assigned_to, escalation_reason, internal notes, or any other
    staff/internal metadata."""
    conversations = [
        {
            "pk": t.pk,
            "subject": t.subject,
            "category_label": t.get_category_display(),
            "status_label": _WIDGET_STATUS_LABELS.get(t.status, t.get_status_display()),
            "updated_at": t.updated_at,
        }
        for t in SupportTicket.objects.filter(user=request.user).order_by("-updated_at")
    ]
    return render(request, "simulator/support_widget/_conversations.html", {
        "conversations": conversations,
    })


@never_cache
@login_required
@require_POST
def support_widget_reply_view(request, pk):
    """POST /support/widget/ticket/<pk>/reply/ — reuses
    _apply_customer_reply() (the exact same logic the full page uses),
    then returns the updated thread fragment directly (no redirect —
    this is an XHR endpoint)."""
    ticket = get_object_or_404(SupportTicket, pk=pk, user=request.user)
    body = request.POST.get("body", "").strip()
    error = None
    if not body:
        error = "El mensaje no puede estar vacío."
    else:
        _apply_customer_reply(ticket, request.user, body)
    return render(
        request, "simulator/support_widget/_thread.html",
        _widget_ticket_context(ticket, request.user, error=error),
    )


@never_cache
@login_required
@require_POST
def support_widget_close_view(request, pk):
    from .support_status import apply_transition, IllegalTransition

    ticket = get_object_or_404(SupportTicket, pk=pk, user=request.user)
    error = None
    try:
        apply_transition(ticket, SupportTicket.STATUS_CLOSED, actor=request.user)
    except IllegalTransition:
        error = "Este ticket no puede cerrarse desde su estado actual."
    return render(
        request, "simulator/support_widget/_thread.html",
        _widget_ticket_context(ticket, request.user, error=error),
    )


@never_cache
@login_required
def support_widget_new_view(request):
    """
    GET  — render the new-ticket-form fragment (used by "Hablar con
           soporte" — from the widget entry point, from a Knowledge
           Base answer's human-handoff option, or even while an active
           ticket already exists — never merges histories, just lets
           the customer start a fresh one). Accepts optional
           ?category=&topic= to preselect the category dropdown and
           prefill the subject field (CUSTOMER-SUPPORT-01D human
           handoff — a UX prefill only, the actual validation/creation
           rules below are completely unchanged).
    POST — validate + create via _create_support_ticket() (the EXACT
           same rules/email calls support_view() uses — no duplicate
           creation logic), then return the new ticket's thread
           fragment directly so the widget opens it immediately.
    """
    if request.method == "POST":
        category = request.POST.get("category", "").strip()
        subject  = request.POST.get("subject",  "").strip()
        message  = request.POST.get("message",  "").strip()
        ticket, error = _create_support_ticket(
            request.user, category=category, subject=subject, message=message,
        )
        if error:
            return render(request, "simulator/support_widget/_new_ticket_form.html", {
                "category_choices": SupportTicket.CATEGORY_CHOICES,
                "error": error,
                "preselect_category": category,
                "preselect_subject": subject,
            })
        return render(
            request, "simulator/support_widget/_thread.html",
            _widget_ticket_context(ticket, request.user),
        )

    return render(request, "simulator/support_widget/_new_ticket_form.html", {
        "category_choices": SupportTicket.CATEGORY_CHOICES,
        "preselect_category": request.GET.get("category", ""),
        "preselect_subject": request.GET.get("topic", ""),
    })


# ── CUSTOMER-SUPPORT-01D — deterministic Knowledge Base fragments ───────────
#
# Read-only over the static catalogue (simulator/support_knowledge/) —
# no SupportTicket/SupportMessage touched, no per-user data, so no
# ownership/IDOR filter applies (every authenticated customer sees the
# exact same global catalogue). NOT generative AI: no LLM call, no
# classifier — a plain dict/list lookup by category slug or intent id.
# A disabled (POLICY_PENDING) item's intent id 404s here exactly like a
# nonexistent one — get_item() cannot return it, by construction.

@never_cache
@login_required
def support_widget_knowledge_view(request, category):
    from .support_knowledge import service as kb

    items = kb.list_questions(category)
    label = dict(kb.list_categories()).get(category, category)
    return render(request, "simulator/support_widget/_knowledge_questions.html", {
        "category": category,
        "category_label": label,
        "items": items,
    })


@never_cache
@login_required
def support_widget_knowledge_answer_view(request, intent):
    from .support_knowledge import service as kb
    from .support_knowledge.catalogue import RiskLevel

    item = kb.get_item(intent)
    if item is None:
        raise Http404("Unknown or disabled knowledge item.")

    return render(request, "simulator/support_widget/_knowledge_answer.html", {
        "item": item,
        "is_red": item.risk_level == RiskLevel.RED,
        "ticket_category": kb.ticket_category_for(item.category.value),
    })


# ─────────────────────────────────────────────────────────────────────────
# BROKER-ECONOMICS-02C — Owner Control Plane: Broker Economic Adjustment.
# The first Owner-only user-facing surface in this application. Two
# steps: preview (read-only, generates the idempotency_key exactly once)
# and confirm (TOTP-gated, calls owner_actions.owner_broker_economic_
# adjustment() exclusively — never writes BrokerLedger/
# BrokerEconomicAdjustment itself, never re-generates the key).
# ─────────────────────────────────────────────────────────────────────────

@login_required
@rate_limit("owner_broker_adjustment_preview", limit=20, window=300, by="user")
def owner_broker_adjustment_view(request):
    """
    PREVIEW step. GET renders a blank form. POST resolves and validates
    the submitted references (read-only) and renders the CONFIRM step
    with a freshly generated, cryptographically unpredictable
    idempotency_key embedded as a hidden field — generated exactly once,
    here, never regenerated by the confirm step (BROKER-ECONOMICS-02C's
    closed idempotency design). Creates NOTHING: no BrokerLedger row, no
    BrokerEconomicAdjustment row, no Wallet/Treasury/IB/TradingAccount
    write of any kind — every DB access below is a plain .filter().first()
    read or the existing, read-only calculate_broker_pnl().
    """
    from django.core.exceptions import PermissionDenied

    from .permission_levels import is_owner_root

    if not is_owner_root(request.user):
        raise PermissionDenied("Owner Root access required.")

    if request.method != "POST":
        return render(request, "simulator/owner_broker_adjustment_form.html", {})

    from .broker_pnl import calculate_broker_pnl
    from .models import BrokerEconomicAdjustment, BrokerLedger, TradingAccount

    mode = request.POST.get("mode", "new")
    reason = (request.POST.get("reason") or "").strip()
    symbol = (request.POST.get("symbol") or "").strip() or None
    source_ledger_id = (request.POST.get("source_ledger_id") or "").strip() or None
    source_account_id = (request.POST.get("source_account_id") or "").strip() or None
    reverses_id = (request.POST.get("reverses_id") or "").strip() or None
    raw_amount_input = request.POST.get("amount", "")

    errors = []
    if not reason:
        errors.append("El motivo es obligatorio.")

    source_ledger = None
    if source_ledger_id:
        source_ledger = BrokerLedger.objects.filter(pk=source_ledger_id).first()
        if source_ledger is None:
            errors.append(f"BrokerLedger #{source_ledger_id} no existe.")

    source_account = None
    if source_account_id:
        source_account = TradingAccount.objects.filter(pk=source_account_id).first()
        if source_account is None:
            errors.append(f"TradingAccount #{source_account_id} no existe.")

    reverses = None
    amount = None
    if mode == "reversal":
        if not reverses_id:
            errors.append("Debes indicar el ajuste a revertir.")
        else:
            reverses = BrokerEconomicAdjustment.objects.filter(pk=reverses_id).first()
            if reverses is None:
                errors.append(f"BrokerEconomicAdjustment #{reverses_id} no existe.")
            else:
                # Server-derived — shown to the Owner, never an editable
                # field. The confirm step re-derives this independently
                # and never reads a client-supplied reversal amount.
                amount = -reverses.amount
    else:
        try:
            amount = Decimal(raw_amount_input.strip())
        except (InvalidOperation, ValueError, AttributeError):
            errors.append("El monto no es un valor decimal válido.")
        else:
            if amount == 0:
                errors.append("El monto no puede ser cero.")

    if errors:
        return render(request, "simulator/owner_broker_adjustment_form.html", {
            "errors": errors, "mode": mode, "reason": reason, "symbol": symbol or "",
            "source_ledger_id": source_ledger_id or "",
            "source_account_id": source_account_id or "",
            "reverses_id": reverses_id or "", "amount_input": raw_amount_input,
        })

    pnl_preview = None
    if source_account is not None:
        pnl_preview = calculate_broker_pnl(account_id=source_account.id)

    idempotency_key = _secrets.token_urlsafe(32)  # generated exactly ONCE

    return render(request, "simulator/owner_broker_adjustment_confirm.html", {
        "mode": mode, "amount": amount, "reason": reason, "symbol": symbol or "",
        "source_ledger": source_ledger, "source_account": source_account,
        "reverses": reverses, "pnl_preview": pnl_preview,
        "idempotency_key": idempotency_key,
    })


@login_required
@require_POST
@rate_limit("owner_broker_adjustment_confirm", limit=10, window=300, by="user")
def owner_broker_adjustment_confirm_view(request):
    """
    CONFIRM step. TOTP required. Reads idempotency_key from the POST
    body verbatim — the SAME hidden-field value the preview step
    generated — and NEVER generates a new one here. Calls
    owner_actions.owner_broker_economic_adjustment() exclusively; this
    view never constructs a BrokerLedger or BrokerEconomicAdjustment row
    itself. For a reversal, the client's `amount` field (if any) is
    never even read — the wrapper derives it server-side.
    """
    from django.core.exceptions import PermissionDenied

    from .owner_actions import InvalidAdjustment, owner_broker_economic_adjustment
    from .permission_levels import is_owner_root

    if not is_owner_root(request.user):
        raise PermissionDenied("Owner Root access required.")

    mode = request.POST.get("mode", "new")
    reason = (request.POST.get("reason") or "").strip()
    symbol = (request.POST.get("symbol") or "").strip() or None
    source_ledger_id = (request.POST.get("source_ledger_id") or "").strip() or None
    source_account_id = (request.POST.get("source_account_id") or "").strip() or None
    reverses_id = (request.POST.get("reverses_id") or "").strip() or None
    totp_code = (request.POST.get("totp_code") or "").strip()
    idempotency_key = (request.POST.get("idempotency_key") or "").strip()

    amount = None
    if mode != "reversal":
        # Only read for a non-reversal adjustment. For "reversal" mode,
        # any client-supplied amount is deliberately never extracted
        # here at all — owner_broker_economic_adjustment() derives it
        # itself from reverses_id.
        amount = request.POST.get("amount", "")

    if not idempotency_key:
        return render(request, "simulator/owner_broker_adjustment_form.html", {
            "errors": ["Falta el idempotency_key del preview — vuelve a generar la vista previa."],
            "mode": mode, "reason": reason, "symbol": symbol or "",
            "source_ledger_id": source_ledger_id or "",
            "source_account_id": source_account_id or "",
            "reverses_id": reverses_id or "", "amount_input": amount or "",
        })

    try:
        adjustment = owner_broker_economic_adjustment(
            amount=amount, reason=reason, actor=request.user,
            totp_code=totp_code, idempotency_key=idempotency_key,
            source_ledger_id=source_ledger_id, source_account_id=source_account_id,
            symbol=symbol, reverses_id=reverses_id,
        )
    except PermissionDenied:
        raise
    except InvalidAdjustment as exc:
        return render(request, "simulator/owner_broker_adjustment_form.html", {
            "errors": [str(exc)], "mode": mode, "reason": reason, "symbol": symbol or "",
            "source_ledger_id": source_ledger_id or "",
            "source_account_id": source_account_id or "",
            "reverses_id": reverses_id or "", "amount_input": amount or "",
        })

    return render(request, "simulator/owner_broker_adjustment_result.html", {
        "adjustment": adjustment,
    })
