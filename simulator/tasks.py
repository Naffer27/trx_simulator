"""
simulator/tasks.py
Celery tasks.

Layers:
  Infrastructure (ping, email, reconcile, snapshots, cleanup) — no financial writes.
  Phase 2A price helpers (_read_cached_price, test_price_cache_read) — read-only Redis.
  Phase 2A execution daemon (scan_positions) — added in Step 3, writes Trades/Ledger.
"""
from . import crypto_runtime as crypto_terms
from . import margin_policy
import logging
from celery import shared_task
from django.conf import settings

logger = logging.getLogger("simulator.tasks")

# ── Key prefix must match the writer in market_data/feeds.py ──────────────────
_PRICE_CACHE_KEY_PREFIX = "trx:price"


def _read_cached_price(symbol: str) -> tuple[float | None, float | None]:
    """
    Read bid/ask written by FeedManager from Redis.
    Returns (bid, ask) as floats, or (None, None) if keys are missing,
    stale, structurally/plausibility invalid, or (FIX-05A.1) financially
    untrusted — source key missing (legacy entry) or source=="sim".
    Must never raise — any failure is safe-returns (None, None).

    O.6c-1w — Celery runs in a SEPARATE process from Daphne/FeedManager
    and can never call get_validated_quote() directly (no shared
    memory); this is the one place the daemon reads a price at all, so
    it must apply the SAME validation FeedManager.get_validated_quote()
    applies in-process — reuses _validate_quote_values() (the shared,
    pure function both call) rather than a second, independently
    maintained copy of the rules. A malformed Redis value (a NaN/
    Infinity string survives float() unchanged; a corrupted/cross-
    symbol write would survive too) must never reach scan_positions_
    task's P&L/close/stopout/liquidation logic.
    """
    try:
        import redis as _redis
        from market_data.feeds import _validate_quote_values
        url = (getattr(settings, "REDIS_URL", "") or "").strip() or "redis://127.0.0.1:6379/0"
        r = _redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
        bid_raw = r.get(f"{_PRICE_CACHE_KEY_PREFIX}:bid:{symbol}")
        ask_raw = r.get(f"{_PRICE_CACHE_KEY_PREFIX}:ask:{symbol}")
        if bid_raw is None or ask_raw is None:
            logger.debug("[price_cache] stale/missing keys for %s", symbol)
            return (None, None)
        # FIX-05A.1 — fail-closed: a missing source key (legacy entry
        # written before this block, or any other gap) or source=="sim"
        # (FeedManager's synthetic-continuity fallback) is NEVER treated
        # as financially trustworthy — no silent fallback to "live". The
        # daemon is the ONE place a stale/legacy Redis entry can survive
        # a deploy for up to _PRICE_CACHE_TTL seconds; the very next real
        # tick for this symbol overwrites all three keys together
        # (same pipeline, feeds.py::_write_price_cache_sync), so this is
        # a temporary, safe "no financial action" window, never a
        # permanent block.
        source_raw = r.get(f"{_PRICE_CACHE_KEY_PREFIX}:source:{symbol}")
        if source_raw is None:
            logger.debug("[price_cache] missing source key for %s (legacy or gap) — fail-closed", symbol)
            return (None, None)
        source = source_raw.decode() if isinstance(source_raw, bytes) else str(source_raw)
        if source == "sim":
            logger.debug("[price_cache] source=sim for %s — not financial authority", symbol)
            return (None, None)
        bid, ask = float(bid_raw), float(ask_raw)
        if not _validate_quote_values(symbol, bid, ask):
            logger.warning(
                "[price_cache] structurally invalid or implausible price "
                "rejected for %s: bid=%r ask=%r — treating as unavailable",
                symbol, bid, ask,
            )
            return (None, None)
        return (bid, ask)
    except Exception as exc:
        logger.debug("[price_cache] read failed for %s: %r", symbol, exc)
        return (None, None)


# ──────────────────────────────────────────────────────
# PING — infrastructure health test
# ──────────────────────────────────────────────────────
@shared_task(name="simulator.ping", bind=True, max_retries=0)
def ping_task(self, payload: str = "pong") -> dict:
    """Simple round-trip task to verify workers are processing."""
    import time
    logger.info("[ping_task] worker=%s payload=%s", self.request.hostname, payload)
    return {
        "status": "ok",
        "payload": payload,
        "worker": self.request.hostname,
        "task_id": self.request.id,
        "timestamp": time.time(),
    }


# ──────────────────────────────────────────────────────
# EMAIL ASYNC — fire-and-forget email delivery
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.send_email",
    bind=True,
    max_retries=3,
    default_retry_delay=60,        # retry after 60s
    autoretry_for=(Exception,),
    retry_backoff=True,
)
def send_email_async(
    self,
    subject: str,
    message: str,
    recipient_list: list[str],
    html_message: str | None = None,
    from_email: str | None = None,
) -> dict:
    """
    Send an email via Django's email backend.
    Drop-in replacement for synchronous send_mail() calls.
    """
    from django.core.mail import send_mail as _send
    from .email_design import branded_sender, branded_subject, branded_text, notification_html
    from_email = branded_sender(from_email)
    subject = branded_subject(subject)
    message = branded_text(message)
    if html_message is None:
        html_message = notification_html(subject, message)
    logger.info("[send_email_async] to=%s subject=%r", recipient_list, subject[:60])
    _send(
        subject=subject,
        message=message,
        from_email=from_email,
        recipient_list=recipient_list,
        html_message=html_message,
        fail_silently=False,
    )
    logger.info("[send_email_async] sent OK → %s", recipient_list)
    return {"sent": True, "recipients": recipient_list}


# ──────────────────────────────────────────────────────
# DEPOSIT RECONCILIATION — safe read-only audit
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.reconcile_deposits",
    bind=True,
    max_retries=2,
    default_retry_delay=120,
)
def reconcile_deposits_task(self, hours_back: int = 24) -> dict:
    """
    Audit unconfirmed deposits older than `hours_back` hours.
    READ-ONLY: logs anomalies, does NOT modify wallet or ledger.
    A human (admin) must act on the log output.
    """
    from django.utils import timezone
    from datetime import timedelta
    from .models import Deposit

    cutoff = timezone.now() - timedelta(hours=hours_back)
    pending = Deposit.objects.filter(
        created_at__lte=cutoff,
        credited=False,
    ).values("id", "amount_usd", "created_at")

    ids = [d["id"] for d in pending]
    if ids:
        logger.warning(
            "[reconcile_deposits] %d unconfirmed deposit(s) older than %dh: IDs=%s",
            len(ids), hours_back, ids,
        )
    else:
        logger.info("[reconcile_deposits] all deposits confirmed within %dh window", hours_back)

    return {"checked": True, "stale_count": len(ids), "stale_ids": ids}


# ──────────────────────────────────────────────────────
# WITHDRAWAL RECONCILIATION — safe read-only audit
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.reconcile_withdrawals",
    bind=True,
    max_retries=2,
    default_retry_delay=120,
)
def reconcile_withdrawals_task(self, hours_back: int = 48) -> dict:
    """
    Audit pending/processing withdrawals stuck for too long.
    READ-ONLY: logs anomalies, does NOT modify wallet or ledger.
    """
    from django.utils import timezone
    from datetime import timedelta
    from .models import WithdrawalRequest

    cutoff = timezone.now() - timedelta(hours=hours_back)
    stuck = WithdrawalRequest.objects.filter(
        created_at__lte=cutoff,
        status__in=["pending", "processing"],
    ).values("id", "amount_usd", "status", "created_at")

    ids = [w["id"] for w in stuck]
    if ids:
        logger.warning(
            "[reconcile_withdrawals] %d stuck withdrawal(s) older than %dh: IDs=%s",
            len(ids), hours_back, ids,
        )
    else:
        logger.info("[reconcile_withdrawals] no stuck withdrawals in %dh window", hours_back)

    return {"checked": True, "stuck_count": len(ids), "stuck_ids": ids}


# ──────────────────────────────────────────────────────
# FIX-02A.4 — UNKNOWN payout reconciliation (provider-agnostic).
# Never talks to a provider module directly — delegates entirely to
# payout_orchestrator.reconcile_unknown_payout_attempts(), which itself
# only ever reaches a provider through payout_providers.get_adapter_for_
# provider(). This task knows nothing about NowPayments or any other
# concrete provider.
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.reconcile_unknown_payouts",
    bind=True,
    max_retries=2,
    default_retry_delay=120,
)
def reconcile_unknown_payouts_task(self, batch_size: int = 100) -> dict:
    """
    Aged SUBMITTED -> UNKNOWN, then active provider-agnostic lookup for
    UNKNOWN attempts whose adapter declares a lookup capability. Never
    creates a payout, never retries create_payout, never refunds except
    through the same confirmed-FAILED path already used everywhere
    else. See payout_orchestrator.reconcile_unknown_payout_attempts().
    """
    from .payout_orchestrator import (
        reconcile_processing_payout_attempts, reconcile_unknown_payout_attempts,
    )

    result = reconcile_unknown_payout_attempts(batch_size=batch_size)
    logger.info(
        "[reconcile_unknown_payouts] aged_to_unknown=%d checked=%d resolved=%d still_unknown=%d",
        result["aged_to_unknown"], result["checked"], result["resolved"], result["still_unknown"],
    )

    # WITHDRAWAL-E2E-02G FASE B — same task, second independent step:
    # active GET reconciliation for attempts stuck in PROCESSING past
    # PAYOUT_PROCESSING_AGED_RECONCILE_SECONDS (WR18's real defect — a
    # genuinely-FINISHED payout with no webhook ever correlated had no
    # automatic path back to COMPLETED before this). Reported as its own
    # sub-dict so the two reconciliation surfaces stay distinguishable.
    processing_result = reconcile_processing_payout_attempts(batch_size=batch_size)
    logger.info(
        "[reconcile_unknown_payouts] processing: checked=%d resolved=%d still_processing=%d",
        processing_result["checked"], processing_result["resolved"], processing_result["still_processing"],
    )
    result["processing"] = processing_result
    # Delivery recovery cannot replace or abort the payout reconciliation above.
    try:
        from .luma_recovery import recover_deposits
        recover_deposits()
    except Exception:
        logger.exception("Luma · revisar la recuperación de avisos")
    return result


# ──────────────────────────────────────────────────────
# FIX-02A.4 — durable payout webhook replay (provider-agnostic).
# Only ever touches PayoutWebhookEvent + payout_orchestrator's own
# resolve_payout_target()/process_webhook_event() — never a provider
# module directly.
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.replay_payout_webhook_events",
    bind=True,
    max_retries=2,
    default_retry_delay=60,
)
def replay_payout_webhook_events_task(self, batch_size: int = 100) -> dict:
    """
    Picks only PENDING PayoutWebhookEvent rows whose next_retry_at is
    due (or unset — first attempt), re-runs correlation via the SAME
    process_webhook_event() pipeline the live callback uses. Never
    touches MANUAL_REVIEW rows (automatic replay paused for those —
    still durable, still visible, never purged). Never touches RESOLVED
    rows.
    """
    from django.db.models import Q
    from django.utils import timezone
    from .audit import EV_WITHDRAW_WEBHOOK_REPLAY_RESOLVED, log_audit
    from .models import PayoutWebhookEvent
    from .payout_orchestrator import process_webhook_event

    now = timezone.now()
    candidate_ids = list(
        PayoutWebhookEvent.objects.filter(
            correlation_status=PayoutWebhookEvent.STATUS_PENDING,
        ).filter(
            Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=now)
        ).values_list("pk", flat=True)[:batch_size]
    )

    resolved_count = 0
    for event_id in candidate_ids:
        webhook_event, target = process_webhook_event(event_id)
        webhook_event.refresh_from_db()
        if webhook_event.correlation_status == PayoutWebhookEvent.STATUS_RESOLVED:
            resolved_count += 1
            log_audit(
                None, EV_WITHDRAW_WEBHOOK_REPLAY_RESOLVED,
                f"PayoutWebhookEvent #{event_id} resolved via replay",
                detail={"webhook_event_id": event_id, "provider": webhook_event.provider},
            )

    logger.info(
        "[replay_payout_webhook_events] candidates=%d resolved=%d",
        len(candidate_ids), resolved_count,
    )
    return {"candidates": len(candidate_ids), "resolved": resolved_count}


# ──────────────────────────────────────────────────────
# EQUITY SNAPSHOTS — time-series financial state capture
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.take_snapshots",
    bind=True,
    max_retries=1,
    default_retry_delay=20,
    acks_late=True,          # only ack after the task completes (prevents duplicate snapshots)
    soft_time_limit=55,      # raises SoftTimeLimitExceeded before the next minute tick
    time_limit=90,           # hard kill — prevents a hung task from blocking the worker
)
def take_snapshots_task(self) -> dict:
    """
    Capture broker-wide + per-account equity state.
    Writes BrokerEquitySnapshot + AccountEquitySnapshot rows.
    No financial mutations — snapshot rows only.
    """
    import time as _t
    from .snapshots import take_all_snapshots
    logger.info("[take_snapshots] starting worker=%s", self.request.hostname)
    t0 = _t.monotonic()
    result = take_all_snapshots()
    duration_s = _t.monotonic() - t0
    logger.info(
        "[take_snapshots] done broker_id=%s accounts=%d equity=%.2f duration_s=%.2f",
        result.get("broker_snapshot_id"), result.get("account_snapshots", 0),
        result.get("total_equity", 0.0), duration_s,
    )
    try:
        from django.conf import settings as _s
        from .observability import peak_update
        _redis_url = getattr(_s, "REDIS_URL", "") or "redis://127.0.0.1:6379/0"
        peak_update(_redis_url, "snapshot_duration_s", duration_s)
    except Exception:
        pass
    result["duration_s"] = round(duration_s, 3)
    return result


@shared_task(
    name="simulator.take_revenue_snapshot",
    bind=True,
    max_retries=1,
    default_retry_delay=30,
    acks_late=True,
    soft_time_limit=50,
    time_limit=80,
    ignore_result=False,
)
def take_revenue_snapshot_task(self) -> dict:
    """
    Capture a point-in-time broker revenue snapshot every 5 minutes.

    Computation is incremental: reads only BrokerLedger rows written SINCE
    the previous snapshot, then adds the delta to the previous cumulative
    totals. This keeps the per-run cost O(new entries in last 5 min) rather
    than O(all-time entries).

    No financial mutations — INSERT into BrokerRevenueSnapshot only.
    Operational state (active_accounts, open_positions) uses indexed COUNT.
    Exposure fields are copied from the latest BrokerEquitySnapshot (already
    computed by the 1-min take_snapshots task) to avoid re-running the full
    live-analytics engine here.

    Failure recovery: if this task is missed for any period, the next run
    computes the incremental delta from the last successfully-written snapshot,
    producing an accurate cumulative total with a gap in the time-series only.
    """
    import time as _t
    from decimal import Decimal
    from django.db.models import Sum, Q
    from .models import (
        BrokerLedger, BrokerEquitySnapshot, TradingAccount, Position,
        BrokerRevenueSnapshot,
    )

    t0 = _t.monotonic()

    def _d(v) -> Decimal:
        return Decimal(str(v or 0))

    # ── 1. Previous snapshot as running-total base ────────────────────
    prev = BrokerRevenueSnapshot.objects.order_by("-taken_at").first()
    since = prev.taken_at if prev else None

    # ── 2. Incremental BrokerLedger delta since last snapshot ─────────
    # BOOK-02 — COUNTERPARTY_PNL is B-Book directional PnL (can be
    # negative), not revenue. This snapshot's total_revenue/period_revenue
    # predate that entry type and are documented as fee-only; excluding it
    # here keeps that meaning unchanged instead of silently mixing PnL into
    # a "revenue" figure. See simulator/broker_ledger.py.
    inc_qs = (
        BrokerLedger.objects.filter(created_at__gt=since)
        if since else BrokerLedger.objects.all()
    ).exclude(revenue_type=BrokerLedger.REV_COUNTERPARTY_PNL)
    inc = inc_qs.aggregate(
        revenue    = Sum("amount"),
        commission = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_COMMISSION)),
        spread     = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_SPREAD)),
        challenge  = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_CHALLENGE_FEE)),
        withdraw   = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_WITHDRAW_FEE)),
        adjustment = Sum("amount", filter=Q(revenue_type=BrokerLedger.REV_ADJUSTMENT)),
    )

    # ── 3. New cumulative totals ──────────────────────────────────────
    prev_total      = _d(prev.total_revenue    if prev else 0)
    prev_commission = _d(prev.total_commission if prev else 0)
    prev_spread     = _d(prev.total_spread     if prev else 0)
    prev_challenge  = _d(prev.total_challenge  if prev else 0)
    prev_withdraw   = _d(prev.total_withdraw   if prev else 0)
    prev_adjustment = _d(prev.total_adjustment if prev else 0)

    d_revenue    = _d(inc["revenue"])
    d_commission = _d(inc["commission"])
    d_spread     = _d(inc["spread"])
    d_challenge  = _d(inc["challenge"])
    d_withdraw   = _d(inc["withdraw"])
    d_adjustment = _d(inc["adjustment"])

    # ── 4. Operational state — two indexed COUNT queries ─────────────
    active_accounts = TradingAccount.objects.filter(status="Activo").count()
    open_positions  = Position.objects.count()

    # ── 5. Exposure from latest equity snapshot (0 DB round-trips if cached) ─
    eq_snap = BrokerEquitySnapshot.objects.order_by("-taken_at").first()
    net_exposure = _d(eq_snap.net_exposure_usd if eq_snap else 0)
    gross_long   = _d(eq_snap.gross_long_usd   if eq_snap else 0)
    gross_short  = _d(eq_snap.gross_short_usd  if eq_snap else 0)

    # ── 6. Write snapshot row ─────────────────────────────────────────
    snap = BrokerRevenueSnapshot.objects.create(
        total_revenue    = prev_total      + d_revenue,
        total_commission = prev_commission + d_commission,
        total_spread     = prev_spread     + d_spread,
        total_challenge  = prev_challenge  + d_challenge,
        total_withdraw   = prev_withdraw   + d_withdraw,
        total_adjustment = prev_adjustment + d_adjustment,
        period_revenue    = d_revenue,
        period_commission = d_commission,
        period_spread     = d_spread,
        active_accounts  = active_accounts,
        open_positions   = open_positions,
        net_exposure_usd = net_exposure,
        gross_long_usd   = gross_long,
        gross_short_usd  = gross_short,
    )

    duration_ms = round((_t.monotonic() - t0) * 1000, 1)
    logger.info(
        "[revenue_snapshot] id=%d total=%.2f period=%.2f accounts=%d positions=%d duration_ms=%.1f",
        snap.pk, float(snap.total_revenue), float(snap.period_revenue),
        active_accounts, open_positions, duration_ms,
    )
    return {
        "snapshot_id":    snap.pk,
        "taken_at":       snap.taken_at.isoformat(),
        "total_revenue":  float(snap.total_revenue),
        "period_revenue": float(snap.period_revenue),
        "active_accounts": active_accounts,
        "open_positions":  open_positions,
        "duration_ms":     duration_ms,
    }


@shared_task(
    name="simulator.cleanup_audit_log",
    bind=True,
    max_retries=1,
    default_retry_delay=120,
)
def cleanup_audit_log_task(self, retention_days: int = 30) -> dict:
    """
    Delete AuditLog rows older than retention_days (default 30).
    Never touches financial data — audit rows only.
    """
    from django.utils import timezone
    from datetime import timedelta
    from .models import AuditLog

    cutoff = timezone.now() - timedelta(days=retention_days)
    deleted, _ = AuditLog.objects.filter(created_at__lt=cutoff).delete()
    logger.info(
        "[cleanup_audit_log] retention=%dd cutoff=%s deleted=%d",
        retention_days, cutoff.isoformat(), deleted,
    )
    return {"retention_days": retention_days, "deleted": deleted}


@shared_task(
    name="simulator.cleanup_snapshots",
    bind=True,
    max_retries=1,
    default_retry_delay=60,
)
def cleanup_snapshots_task(self, retention_days: int | None = None) -> dict:
    """
    Delete equity snapshot rows older than retention_days (default: SNAPSHOT_RETENTION_DAYS env).
    Never touches financial data.
    """
    from .snapshots import cleanup_old_snapshots
    result = cleanup_old_snapshots(retention_days)
    logger.info(
        "[cleanup_snapshots] retention=%dd broker_del=%d account_del=%d",
        result["retention_days"], result["broker_snapshots_deleted"],
        result["account_snapshots_deleted"],
    )
    return result


# ──────────────────────────────────────────────────────
# PHASE 2A — Sync position close primitive
# Called by scan_positions_task (Celery sync context).
# Mirrors _db_close_position_atomic logic without @database_sync_to_async.
# ──────────────────────────────────────────────────────

def _close_position_sync(
    pos_mem: dict,
    account_id: int,
    close_px: float,
    reason: str,
    realized_pnl: float,
    new_balance: float,
    new_equity: float,
    pricing_context: dict | None = None,
    account_currency: str = "USD",
    close_qty=None,
) -> dict:
    """
    Atomic DB-first position close for sync (Celery) callers.
    Same guarantees as TradingConsumer._db_close_position_atomic:
      - select_for_update prevents duplicate closes
      - already_closed=True returned (no Trade/LedgerEntry) if position gone
      - raises on unexpected DB error (caller logs and skips)

    close_qty (ORDER-MANAGEMENT-V2B, design lock §5): mirrors
    TradingConsumer._db_close_position_atomic's own parameter of the same
    name exactly — None (default) means "close the fresh, lock-read
    pos.qty in full", identical to every pre-V2B behavior of this
    function. scan_positions_task's two call sites (SL/TP, stopout/
    margin-call) never pass this — design lock §5 explicitly keeps the
    daemon full-close-only; is_full is trivially always True for them
    (same unreachability argument as the async twin — a live Position row
    can never hold qty<=0), so this parameter exists here purely for
    financial-engine equivalence between the two contexts, not because
    any current caller uses the partial branch.

    realized_pnl (parameter) is used only for the already_closed early
    return (no DB Position to price against). Once a real Position is
    locked, realized_pnl is recomputed authoritatively here — see the
    async twin's docstring for the full rationale (design lock §3).

    pricing_context (SPREAD-02): the Trade's pricing_context_open is copied
    verbatim from the locked Position row's pricing_context — never
    recomputed here. pricing_context is stored as pricing_context_close.
    """
    from decimal import Decimal
    from datetime import datetime as _dt, timezone as _dt_tz
    import time as _time
    from django.db import transaction as _tx
    from django.utils import timezone as _django_tz
    from .models import Position, Trade, LedgerEntry, TradingAccount

    with _tx.atomic():
        # 1. Lock the TradingAccount row FIRST — global lock order
        # TradingAccount → Position (PANEL-02 INVARIANTE-2; see the
        # matching note in consumers.py's module-level LOCK ORDER comment
        # and TradingConsumer._db_close_position_atomic). Account is this
        # account's real mutex, locked here regardless of position count,
        # so the Position lookup below is guaranteed to observe every
        # write any sibling WS/daemon transaction for this SAME account
        # has already committed.
        _acct_row = (
            TradingAccount.objects
            .select_for_update()
            .filter(id=account_id)
            .first()
        )

        # 2. NOW find and lock the target Position row — issued strictly
        # AFTER the Account lock, so "already closed" reflects the true,
        # currently-committed state.
        pos = (
            Position.objects
            .select_for_update()
            .filter(id=pos_mem["id"], account_id=account_id)
            .first()
        )
        if pos is None:
            logger.info("[close_sync] pos %r already closed — skipping duplicate", pos_mem["id"])
            return {
                "ok":             True,
                "already_closed": True,
                "new_balance":    new_balance,
                "new_equity":     new_equity,
                "new_status":     None,
                "new_peak":       None,
                "violations":     [],
                "trade_id":       None,
                "partial":        False,
                "remaining_qty":  None,
            }

        # ORDER-MANAGEMENT-V2B — design lock §2/§4, mirrors the async
        # twin exactly. fresh_qty read only now, under lock.
        fresh_qty = pos.qty
        if close_qty is None:
            close_qty_d = fresh_qty
        else:
            close_qty_d = close_qty if isinstance(close_qty, Decimal) else Decimal(str(close_qty))

        if close_qty_d <= 0:
            return {"ok": False, "code": "invalid_qty",
                    "message": "La cantidad a cerrar debe ser mayor que cero."}
        if close_qty_d > fresh_qty:
            return {"ok": False, "code": "qty_exceeds_position",
                    "message": "La cantidad a cerrar excede el tamaño actual de la posición."}

        is_full = (close_qty_d == fresh_qty)

        # ORDER-MANAGEMENT-V2B — FINANCIAL RACE BLOCKER FIX. realized_pnl
        # recomputed authoritatively, under lock, UNCONDITIONALLY — full
        # and partial alike. Mirrors the async twin's own retraction
        # exactly: a prior revision special-cased is_full to trust the
        # caller's pre-lock realized_pnl, reasoning a full close was still
        # "binary" post-V2B. That was WRONG — is_full only means
        # close_qty_d == fresh_qty, the FRESH qty, which a concurrent
        # PARTIAL close on the same Position can already have shrunk
        # since the caller's stale pre-lock estimate was computed;
        # trusting that stale, too-large realized_pnl double-realized the
        # portion the partial close had already correctly realized
        # (reproduced empirically — see consumers.py::
        # _db_close_position_atomic's docstring for the full account).
        from . import pnl_engine as _pnl_engine_authoritative
        _authoritative_pnl_result = _pnl_engine_authoritative.calculate_position_pnl(
            pos_mem["side"], pos.avg_price, close_px, close_qty_d, pos_mem["symbol"],
            account_currency=account_currency,
            contract_size=crypto_terms.contract(pos),
        )
        if _authoritative_pnl_result.pnl_account is None:
            logger.critical(
                "[close_sync] event=pnl_conversion_unsupported symbol=%s account_currency=%s "
                "error_code=%s — refusing to close, NOT a fabricated PnL.",
                pos_mem["symbol"], account_currency, _authoritative_pnl_result.error_code,
            )
            return {"ok": False, "code": _authoritative_pnl_result.error_code or "pnl_conversion_unsupported",
                    "message": "No se pudo calcular el PnL de forma segura."}
        realized_pnl = crypto_terms.settlement_pnl(pos, _authoritative_pnl_result.pnl_account)
        _closing_fee = crypto_terms.close_fee(pos, close_qty_d, close_px)

        # ACCOUNT-02 — derive balance_after from the FRESH, locked
        # _acct_row read + realized_pnl — never from new_balance (a
        # parameter the caller computed by accumulating running_balance
        # across this batch, starting from account.balance read at the
        # TOP of the daemon scan — which a concurrent WS close on the same
        # account could have already changed by the time this write
        # happens). remaining_floating (other still-open positions'
        # floating PnL in this same batch) is staleness-independent:
        # new_equity - new_balance cancels out whatever starting balance
        # the caller used. See TradingConsumer._db_close_position_atomic
        # for the identical pattern.
        _ZERO = Decimal("0")
        _nb = new_balance if isinstance(new_balance, Decimal) else Decimal(str(new_balance))
        _ne = new_equity  if isinstance(new_equity,  Decimal) else Decimal(str(new_equity))
        _remaining_floating = _ne - _nb

        _practice = _acct_row is not None and margin_policy.enabled(_acct_row.account_type)
        if _practice:
            realized_pnl = float(margin_policy.cents(realized_pnl))
        _fresh_balance_after = (
            _acct_row.balance + Decimal(str(realized_pnl)) - _closing_fee if _acct_row is not None else _nb - _closing_fee
        )

        trade_type = str(pos_mem.get("side", "")).upper()
        if trade_type not in ("BUY", "SELL"):
            trade_type = "BUY"

        # Guard: prevent writing a negative balance to DB (extreme loss / gap risk).
        _safe_balance = max(_fresh_balance_after, _ZERO)
        _safe_equity  = max(_safe_balance + _remaining_floating, _ZERO)
        _shortfall    = abs(min(_fresh_balance_after, _ZERO))
        _journal_balance = _fresh_balance_after if _practice else _safe_balance
        if _shortfall > _ZERO:
            logger.critical(
                "[close_sync] NEGATIVE BALANCE PREVENTED: account=%s realized=%.4f "
                "computed_balance=%s shortfall=%s — clamping to 0",
                account_id, realized_pnl, _fresh_balance_after, _shortfall,
            )

        # ORDER-MANAGEMENT-V2B — pnl_conversion reuses the SAME
        # authoritative result computed above UNCONDITIONALLY — full and
        # partial alike — never pos_mem's pre-lock avg/qty.
        _closed_at = _django_tz.now()
        _pnl_conversion = _authoritative_pnl_result.to_dict()
        _pnl_conversion["conversion_timestamp"] = _closed_at.timestamp()

        trade = Trade.objects.create(
            account_id    = account_id,
            symbol        = pos_mem["symbol"],
            trade_type    = trade_type,
            # ORDER-MANAGEMENT-V2B — close_qty_d/pos.avg_price (fresh,
            # under lock) UNCONDITIONALLY — never pos_mem's pre-lock
            # copies (the exact source of the double-realization race
            # this fix retracts).
            lot_size      = close_qty_d,
            entry_price   = pos.avg_price,
            exit_price    = Decimal(str(close_px)),
            stop_loss     = Decimal(str(pos_mem["sl"]))   if pos_mem.get("sl") is not None else None,
            take_profit   = Decimal(str(pos_mem["tp"]))   if pos_mem.get("tp") is not None else None,
            profit_loss   = Decimal(str(realized_pnl)),
            opened_at     = _dt.fromtimestamp(int(pos_mem.get("opened_at", _time.time())), tz=_dt_tz.utc),
            closed_at     = _closed_at,
            execution_terms = pos.execution_terms,
            pricing_context_open  = pos.pricing_context,
            pricing_context_close = pricing_context,
            pnl_conversion         = _pnl_conversion,
            # BOOK-04c — verbatim copy of the PRINCIPAL decision, read
            # from the still-locked `pos` before pos.delete() below.
            # NULL propagates honestly — never fabricated.
            routing_decision       = pos.routing_decision,
        )

        LedgerEntry.objects.create(
            account_id    = account_id,
            event_type    = LedgerEntry.EV_REALIZED,
            amount        = Decimal(str(realized_pnl)),
            balance_after = _journal_balance + _closing_fee,
            meta          = {"symbol": pos_mem["symbol"], "side": pos_mem["side"],
                             "reason": reason, "trade_id": trade.id},
        )

        crypto_terms.record_close_fee(trade.account_id, trade, _closing_fee, _journal_balance)

        # BOOK-02 — broker's B-Book counterparty result for this same
        # Trade, same transaction. See simulator/broker_ledger.py.
        if _acct_row is not None:
            from .broker_ledger import create_broker_counterparty_entry
            create_broker_counterparty_entry(trade, _acct_row, realized_pnl, reason)

        # BOOK-05d.3b — Liquidity Ledger. Purely observational, simulated
        # — never affects Trade, BrokerLedger, the negative balance guard
        # below, Position deletion, or balance/equity updates. Only runs
        # if this Trade's principal RoutingDecision (already copied
        # verbatim onto trade.routing_decision at creation, above) has a
        # LiquidityDecision associated with it — if the Liquidity Engine
        # (or the Routing Engine itself) was off at open time, there is
        # nothing to settle, and neither the lookup nor the writer runs
        # at all. Mirrors TradingConsumer._db_close_position_atomic's
        # own integration (BOOK-05d.3a) exactly, adapted to this
        # function's own logger/transaction alias names.
        #
        # Two independent nested savepoints, not one:
        #   - the one below protects the LiquidityDecision lookup — a
        #     DatabaseError here must never leave this function's own
        #     outer _tx.atomic() (opened at the top of this function)
        #     marked as needing a rollback;
        #   - record_liquidity_ledger_entry()'s own internal
        #     transaction.atomic() (BOOK-05d.2) separately protects just
        #     its .create() call.
        # The except below is deliberately OUTSIDE this savepoint —
        # catching inside it would risk leaving the savepoint itself in
        # a broken state; catching outside it, after the `with` has
        # already unwound, is what guarantees this function's own outer
        # transaction remains fully usable for pos.delete() and the
        # balance/equity update that follow, regardless of what happened
        # here. The writer's return value is never checked.
        # BOOK-05e.3b — the two ids below (liquidity_decision's own
        # decision_id and RoutingDecision's own decision_id) are resolved
        # HERE, still inside this same pre-existing nested savepoint,
        # precisely so the extra RoutingDecision lookup this block adds
        # is covered by it too — a raw ORM query's DatabaseError corrupts
        # the surrounding transaction's DB-level state even if a bare
        # try/except catches it; only a savepoint recovers cleanly.
        # Resolving it here reuses the savepoint BOOK-05d.3b already
        # opened for the LiquidityDecision lookup, rather than requiring
        # a second, new one — "no atomic() adicional" is satisfied by
        # scope, not by skipping protection. Mirrors
        # TradingConsumer._db_close_position_atomic's own integration
        # (BOOK-05e.3a) exactly, adapted to this function's own
        # logger/transaction alias names.
        _liquidity_ledger_entry = None
        _liquidity_decision_uuid = None
        _routing_decision_uuid = None
        if trade.routing_decision_id is not None:
            try:
                with _tx.atomic():
                    from .models import LiquidityDecision, RoutingDecision
                    liquidity_decision = (
                        LiquidityDecision.objects
                        .filter(routing_decision_id=trade.routing_decision_id)
                        .order_by("-decided_at")
                        .first()
                    )

                    if liquidity_decision is not None:
                        from .liquidity_ledger import record_liquidity_ledger_entry
                        _liquidity_ledger_entry = record_liquidity_ledger_entry(
                            source_trade_id=trade.id,
                            liquidity_decision_id=liquidity_decision.id,
                            symbol=trade.symbol,
                            simulated_pnl=(
                                Decimal("0.00") if trade.profit_loss == 0
                                else -trade.profit_loss
                            ),
                            meta={
                                "trader_pnl": float(trade.profit_loss),
                                "close_reason": reason,
                            },
                        )
                        if _liquidity_ledger_entry is not None:
                            _liquidity_decision_uuid = liquidity_decision.decision_id
                            _routing_decision_uuid = (
                                RoutingDecision.objects
                                .filter(pk=trade.routing_decision_id)
                                .values_list("decision_id", flat=True)
                                .first()
                            )
            except Exception as _liquidity_ledger_exc:
                logger.warning(
                    "[liquidity_ledger] entry failed trade=%s: %s",
                    trade.id, _liquidity_ledger_exc, exc_info=True,
                )

        # BOOK-05e.3b — Liquidity Ledger audit trail. A second,
        # independent try/except from the write above (same rationale
        # BOOK-05e.3a already established: catching an audit-event
        # failure inside the writer's own except would misattribute it
        # as a "liquidity_ledger entry failed" instead of what it really
        # is). Deliberately placed AFTER the nested `with _tx.atomic()`
        # above has already closed — never inside it — so that a failure
        # constructing or sending this event can never roll back the
        # LiquidityLedger row already committed a moment earlier,
        # relative to its own savepoint. Still runs inside this
        # function's own OUTER transaction.atomic() (opened at the top
        # of this function) — no additional atomic() needed here:
        # record_liquidity_event() (-> record_event()) already opens and
        # fully contains its own internal savepoint and never raises;
        # the only residual risk here is a plain Python bug in this call
        # site's own argument construction, which a bare except already
        # fully contains. Only runs when the writer above actually
        # produced a row. Return value ignored, same as every other
        # record_*_event() call site.
        if _liquidity_ledger_entry is not None:
            try:
                from . import broker_audit as _audit
                _audit.record_liquidity_event(
                    event_type=_audit.EV_LIQUIDITY_LEDGER_RECORDED,
                    description=(
                        f"Liquidity ledger entry recorded for {trade.symbol} "
                        f"(trade_id={trade.id})"
                    ),
                    account_id=account_id,
                    trade_id=trade.id,
                    symbol=trade.symbol,
                    source_module="simulator.tasks",
                    metadata={
                        "liquidity_ledger_id": _liquidity_ledger_entry.id,
                        "liquidity_decision_id": str(_liquidity_decision_uuid),
                        "routing_decision_id": (
                            str(_routing_decision_uuid) if _routing_decision_uuid else None
                        ),
                        "position_id": pos.id,
                        "close_reason": reason,
                    },
                )
            except Exception as _liquidity_ledger_audit_exc:
                logger.warning(
                    "[liquidity_ledger] audit event failed trade=%s: %s",
                    trade.id, _liquidity_ledger_audit_exc, exc_info=True,
                )

        if _practice and _shortfall > _ZERO:
            margin_policy.protect(_acct_row, trade, _fresh_balance_after)
        elif _shortfall > _ZERO:
            LedgerEntry.objects.create(
                account_id    = account_id,
                event_type    = LedgerEntry.EV_ADJUST,
                amount        = _ZERO,
                balance_after = _safe_balance,
                meta          = {
                    "reason":                    "negative_balance_guard",
                    "shortfall":                 float(_shortfall),           # float for JSON
                    "original_computed_balance": float(_fresh_balance_after),  # float for JSON
                    "realized_pnl":              realized_pnl,
                },
            )

        # ORDER-MANAGEMENT-V2B, design lock §4.F — mirrors the async twin
        # exactly. is_full is trivially always True for every current
        # caller of this function (SL/TP/stopout never pass close_qty).
        remaining_qty = None
        if is_full:
            pos.delete()
        else:
            pos.qty = fresh_qty - close_qty_d
            pos.save(update_fields=["qty"])
            remaining_qty = float(pos.qty)

        # _acct_row was already locked above (before Trade/LedgerEntry creation) —
        # reuse it instead of a second fetch.
        account = _acct_row
        if account:
            account.balance = _safe_balance
            account.equity  = _safe_equity
            account.save(update_fields=["balance", "equity"])

            from .risk_engine import check_and_enforce_risk
            violations = check_and_enforce_risk(account)
            if violations:
                logger.warning("[close_sync] risk violations account #%s: %s",
                               account_id, [v.violation_type for v in violations])

            from .intelligence_engine import update_intelligence
            update_intelligence(account)

            final_status = account.status
            final_peak   = float(account.peak_balance)
        else:
            violations   = []
            final_status = "Activo"
            final_peak   = float(_safe_balance)

    logger.info("[close_sync] OK pos=%r trade=%r realized=%.4f balance=%.2f status=%s partial=%s remaining=%s",
                pos_mem["id"], trade.id, realized_pnl, float(_safe_balance), final_status,
                not is_full, remaining_qty)
    return {
        "ok":             True,
        "already_closed": False,
        "new_balance":    float(_safe_balance),
        "new_equity":     float(_safe_equity),
        "new_status":     final_status,
        "new_peak":       final_peak,
        "violations":     [v.violation_type for v in violations],
        "trade_id":       trade.id,
        "realized_pnl":   realized_pnl,
        "close_qty":      float(close_qty_d),
        "partial":        not is_full,
        "remaining_qty":  remaining_qty,
    }


def _daemon_pricing_context(symbol: str, bid: float, ask: float, *, profile: str) -> dict:
    """
    SPREAD-02 — pricing context for a daemon-driven close (stopout,
    margin-call, or SL/TP evaluated offline in scan_positions_task).

    The daemon reads bid/ask straight from the Redis price cache (raw
    FeedManager output — see market_data/feeds.py's _write_price_cache)
    and uses them directly as close_px — it never calls broker_price().
    So this context must say, explicitly and honestly, that no spread
    participated in the fill: executable_bid/executable_ask are set equal
    to the raw values actually used, and base_spread_pips/
    account_markup_pips/effective_spread_pips are hardcoded to 0.0 —
    NOT a BrokerSpreadConfig/account-snapshot read. Reporting a configured-
    but-unapplied pips value here would misrepresent what actually produced
    close_px; see docs/PRICING_CONTEXT.md.

    provider_id/source_state are still read best-effort from F13
    observability — they describe the tick's origin, independent of
    whether any markup was applied to it.

    Never raises.
    """
    try:
        from . import pricing_context as _pc

        provider_id, source_state = _pc.provider_state_for(symbol)
        return _pc.build_pricing_context(
            raw_bid=bid,
            raw_ask=ask,
            executable_bid=bid,
            executable_ask=ask,
            base_spread_pips=0.0,
            account_markup_pips=0.0,
            provider_id=provider_id,
            source_state=source_state,
            router_provider=provider_id,
            pricing_timestamp=None,
            pricing_profile=profile,
        )
    except Exception as exc:
        logger.debug("[pricing_context] daemon capture failed for %s profile=%s (non-fatal): %r",
                     symbol, profile, exc)
        from . import pricing_context as _pc
        return {"schema_version": _pc.SCHEMA_VERSION, "pricing_profile": _pc.PROFILE_CAPTURE_FAILED}


# ──────────────────────────────────────────────────────
# PHASE 2A — Step 5 helpers (stopout / margin-call daemon)
# ──────────────────────────────────────────────────────

def _compute_offline_equity_margin(pos_list: list, prices: dict, account) -> tuple:
    """
    Pure offline calculator — no DB reads.
    Requires all symbols in pos_list to exist in prices (caller must verify).

    Returns (equity, margin_used, total_floating, pos_fp_map) where:
      pos_fp_map: dict[pos.id -> floating PnL at current bid/ask]
    """
    from market_data.symbol_specs import get_spec
    from . import pnl_engine

    account_lev      = max(1, int(account.leverage))
    account_currency = getattr(account, "currency", "USD") or "USD"
    total_floating   = 0.0
    margin_used      = 0.0
    pos_fp_map: dict = {}

    for pos in pos_list:
        bid, ask = prices[pos.symbol]
        spec     = get_spec(pos.symbol)
        avg      = float(pos.avg_price)
        qty      = float(pos.qty)
        close_px = bid if pos.side == "BUY" else ask

        # MARGIN-02 — same conversion as consumers.py::_unrealized_pnl_for();
        # see simulator/pnl_engine.py for the fix (quote-currency PnL was
        # never converted to account_currency before this block).
        fp = pnl_engine.position_pnl_float(
            pos.side, avg, close_px, qty, pos.symbol, account_currency=account_currency,
            contract_size=crypto_terms.contract(pos),
        )

        total_floating     += fp
        pos_fp_map[pos.id]  = fp

        # FIX-USDJPY-MARGIN-01-B — same shared base/quote-aware helper as
        # every other margin path. This total drives REAL offline
        # stopout (see the caller, ~line 1150: equity/margin_used < 50%)
        # — must never diverge from the online margin_used the WS path
        # computes for the identical position.
        lev = crypto_terms.position_leverage(pos, account_lev)
        pos_margin, pos_margin_error = pnl_engine.calculate_required_margin(
            pos.symbol, avg, qty, lev, account_currency,
            contract_size=crypto_terms.contract(pos),
        )
        if pos_margin is None:
            if margin_policy.enabled(account.account_type):
                from .fx_conversion import ConversionUnavailable
                raise ConversionUnavailable("Incomplete practice margin")
            # Unreachable today (every enabled symbol is Case A or B) —
            # same established precedent as position_pnl_float() just
            # above: log loudly, never fabricate a number. Contributing
            # 0.0 here (rather than halting the daemon cycle) mirrors
            # _margin_used_total()'s identical online-path decision — see
            # that function's comment for the full reasoning.
            logger.critical(
                "[tasks] event=margin_conversion_unsupported symbol=%s "
                "account_currency=%s error_code=%s — contributing 0.0 to "
                "offline margin_used, NOT a fabricated number.",
                pos.symbol, account_currency, pos_margin_error,
            )
            pos_margin = 0.0
        margin_used += pos_margin

    equity = float(account.balance) + total_floating
    return equity, margin_used, total_floating, pos_fp_map


def _db_suspend_account_sync(account_id: int, reason: str, balance: float) -> None:
    """
    Sync: set account status → Suspendido + write ADJUSTMENT LedgerEntry.
    Idempotent — no-ops if already Suspendido.
    """
    from decimal import Decimal
    from django.db import transaction as _tx
    from .models import TradingAccount, LedgerEntry

    with _tx.atomic():
        account = (
            TradingAccount.objects
            .select_for_update()
            .filter(id=account_id)
            .first()
        )
        if account and account.status != "Suspendido":
            account.status = "Suspendido"
            account.save(update_fields=["status"])
            LedgerEntry.objects.create(
                account       = account,
                event_type    = LedgerEntry.EV_ADJUST,
                amount        = Decimal("0"),
                balance_after = Decimal(str(balance)),
                meta          = {"reason": reason},
            )
            logger.info("[daemon] account %s suspended (fallback): %s", account_id, reason)


def _daemon_close_all(
    pos_list: list,
    account_id: int,
    account,
    prices: dict,
    reason: str,
    pos_fp_map: dict,
    total_floating: float,
) -> tuple:
    """
    DB-first close of ALL positions for one account (stopout or margin_call path).

    Uses running_balance + floating-PnL accumulator for accurate new_equity per close.
    already_closed guard silently skips positions closed by a concurrent consumer.

    Returns (close_records, final_running_balance).
    close_records: list of dicts with pos_id, symbol, side, qty, avg, close_px, realized, result.
    """
    import time as _time
    from market_data.symbol_specs import get_spec
    from . import pnl_engine

    running_balance       = float(account.balance)
    account_currency      = getattr(account, "currency", "USD") or "USD"
    accum_floating_closed = 0.0
    close_records: list   = []
    protected = margin_policy.enabled(account.account_type)
    if protected and len(pos_list) > 1:
        def settlement_order(pos):
            px = round(prices[pos.symbol][0 if pos.side == "BUY" else 1],
                       get_spec(pos.symbol).price_decimals)
            pnl = pnl_engine.position_pnl_float(
                pos.side, float(pos.avg_price), px, float(pos.qty), pos.symbol,
                account_currency=account_currency, contract_size=crypto_terms.contract(pos),
            )
            fee = crypto_terms.close_fee(pos, pos.qty, px)
            return margin_policy.settlement_key(pnl, fee, pos.pk)
        pos_list = sorted(pos_list, key=settlement_order)

    for pos in pos_list:
        spec       = get_spec(pos.symbol)
        bid, ask   = prices[pos.symbol]
        close_px   = bid if pos.side == "BUY" else ask
        close_px_r = round(close_px, spec.price_decimals)
        avg        = float(pos.avg_price)
        qty        = float(pos.qty)

        # MARGIN-02 — see simulator/pnl_engine.py; same conversion as the
        # WS path, so the daemon's realized PnL can never diverge from it.
        realized = pnl_engine.position_pnl_float(
            pos.side, avg, close_px_r, qty, pos.symbol, account_currency=account_currency,
            contract_size=crypto_terms.contract(pos),
        )
        realized = round(realized, 8)

        new_balance = running_balance + realized
        fp_p        = pos_fp_map[pos.id]
        remaining_f = total_floating - accum_floating_closed - fp_p
        new_equity  = round(new_balance + remaining_f, 2)

        sl = float(pos.sl) if pos.sl is not None else None
        tp = float(pos.tp) if pos.tp is not None else None
        pos_mem = {
            "id":        pos.id,
            "symbol":    pos.symbol,
            "side":      pos.side.lower(),
            "qty":       qty,
            "avg":       avg,
            "sl":        sl,
            "tp":        tp,
            "opened_at": pos.opened_at.timestamp() if pos.opened_at else _time.time(),
        }

        # SPREAD-02 — daemon closes do NOT apply broker_price() markup (this
        # block does not change that behavior): executable == raw here,
        # honestly reflecting what was actually used for close_px_r.
        # base/account markup are still captured for audit even though not
        # applied — see docs/PRICING_CONTEXT.md.
        pricing_context = _daemon_pricing_context(pos.symbol, bid, ask, profile=reason)

        try:
            result = _close_position_sync(
                pos_mem, account_id, close_px_r, reason, realized, new_balance, new_equity,
                pricing_context=pricing_context, account_currency=account_currency,
            )
        except Exception as exc:
            logger.error("[daemon/%s] close failed pos=%s: %s", reason, pos.id, exc, exc_info=True)
            if protected:
                # Revalue the remaining batch on the next scan, never book
                # losses ahead of a credit that failed to settle.
                break
            continue

        if protected and result.get("ok") is False:
            break
        if result.get("already_closed"):
            logger.info("[daemon/%s] pos %s already closed (race), skipping", reason, pos.id)
            continue

        running_balance        = result["new_balance"]
        accum_floating_closed += fp_p

        close_records.append({
            "pos_id":   pos.id,
            "symbol":   pos.symbol,
            "side":     pos.side.lower(),
            "qty":      qty,
            "avg":      avg,
            "close_px": close_px_r,
            "realized": realized,
            "result":   result,
        })
        logger.info(
            "[daemon/%s] closed pos=%s sym=%s side=%s px=%s realized=%.2f bal=%.2f",
            reason, pos.id, pos.symbol, pos.side, close_px_r, realized, running_balance,
        )

    return close_records, running_balance


# ──────────────────────────────────────────────────────
# PHASE 2A — Offline SL/TP execution daemon (Step 3)
# Closes positions whose SL/TP has been breached while
# the trader's WebSocket was disconnected.
# Beat schedule added in Step 4 (after WS notification).
# ──────────────────────────────────────────────────────

@shared_task(
    name="simulator.scan_positions",
    bind=True,
    max_retries=0,
    acks_late=True,
    soft_time_limit=25,
    time_limit=29,
)
def scan_positions_task(self) -> dict:
    """
    Offline execution daemon (Steps 3–5).
    Per tick cycle:
      1. Computes offline equity/margin for each account (Step 5).
         If stopout (CHALLENGE/FUNDED) or margin-call (RETAIL) triggered:
         closes ALL positions, suspends if appropriate, notifies via WS group.
      2. For accounts not in stopout/liquidation: checks per-position SL/TP (Steps 3–4).
    All closes are DB-first atomic via _close_position_sync (already_closed guard).
    """
    import time as _time
    from collections import defaultdict
    from market_data.symbol_specs import get_spec
    from .models import Position, AuditLog

    t0 = _time.monotonic()

    positions = list(
        Position.objects
        .filter(account__status="Activo")
        .select_related("account")
        .only(
            "id", "symbol", "side", "qty", "avg_price", "sl", "tp", "opened_at",
            "account__id", "account__balance", "account__equity",
            "account__peak_balance", "account__leverage", "account__tier",
            "account__account_type", "account__netting_mode", "account__status",
            "account__stopout_level_snapshot", "account__currency", "execution_terms",
        )
        .order_by("account_id", "id")
    )

    if not positions:
        logger.debug("[daemon] no open positions on active accounts")
        return {"scanned": 0, "closed": 0, "skipped_stale": 0, "elapsed_ms": 0}

    by_account: dict = defaultdict(list)
    for pos in positions:
        by_account[pos.account_id].append(pos)

    scanned      = len(positions)
    closed       = 0
    skipped_stale = 0

    for account_id, pos_list in by_account.items():
        # One Redis GET per unique symbol in this account (not per position)
        symbols = {p.symbol for p in pos_list}
        prices: dict = {}
        for sym in symbols:
            bid, ask = _read_cached_price(sym)
            if bid is not None and ask is not None:
                if margin_policy.enabled(pos_list[0].account.account_type) and not margin_policy.valid_quote(bid, ask):
                    continue
                prices[sym] = (bid, ask)

        account         = pos_list[0].account
        running_balance = float(account.balance)

        # ── Step 5: offline stopout / liquidation pre-check ─────────────
        all_prices_available = all(sym in prices for sym in symbols)

        if all_prices_available:
            from .models import MARGIN_ENGINE_TYPES as _MARGIN_ENGINE_TYPES
            from .fx_conversion import ConversionUnavailable
            practice = margin_policy.enabled(account.account_type)
            try:
                equity, margin_used, total_floating, pos_fp_map = _compute_offline_equity_margin(
                    pos_list, prices, account
                )
            except ConversionUnavailable:
                if not practice:
                    raise
                logger.warning("[daemon] skipped incomplete practice valuation")
                skipped_stale += len(pos_list)
                continue
            is_retail         = account.account_type in _MARGIN_ENGINE_TYPES
            stopout_triggered = False
            liq_triggered     = False

            if practice:
                equity = round(float(account.balance) + round(total_floating, 2), 2)
                liq_triggered = margin_policy.below(
                    equity, round(margin_used, 2),
                    margin_policy.threshold(account.stopout_level_snapshot),
                )
            elif is_retail:
                if margin_used > 0 and (equity / margin_used * 100.0) < 50.0:
                    liq_triggered = True
            else:
                from .risk_engine import check_equity_stopout as _ces
                stopout_triggered = _ces(
                    equity       = equity,
                    peak_balance = float(account.peak_balance),
                    tier         = getattr(account, "tier", "10K"),
                    account_type = account.account_type,
                    margin_used  = margin_used,
                )

            if stopout_triggered or liq_triggered:
                reason_all = "daemon_stopout" if (stopout_triggered or practice) else "daemon_margin_call"
                logger.warning(
                    "[daemon/%s] triggered: acc=%s equity=%.2f margin_used=%.2f type=%s",
                    reason_all, account_id, equity, margin_used, account.account_type,
                )
                close_records, final_balance = _daemon_close_all(
                    pos_list, account_id, account, prices,
                    reason_all, pos_fp_map, total_floating,
                )

                # CHALLENGE/FUNDED: ensure suspension even if check_and_enforce_risk
                # didn't trigger on the last close (edge: equity exactly at threshold)
                effective_final_status = (
                    close_records[-1]["result"]["new_status"] if close_records else "Activo"
                )
                if stopout_triggered and effective_final_status != "Suspendido":
                    try:
                        _db_suspend_account_sync(account_id, reason_all, final_balance)
                        effective_final_status = "Suspendido"
                    except Exception as _susp_exc:
                        logger.error("[daemon/%s] suspend fallback failed acc=%s: %s",
                                     reason_all, account_id, _susp_exc)

                # WS notify + AuditLog per closed position
                n = len(close_records)
                for i, rec in enumerate(close_records):
                    closed += 1
                    # Last close carries the authoritative final status
                    ws_status = effective_final_status if (i == n - 1) else rec["result"].get("new_status", "Activo")

                    # O.6c-1o — MULTIPANEL-01 fix. Generalized to the
                    # position.changed contract (ws_events.py) — same
                    # payload shape as before, action="close" is new.
                    # publish_position_changed() is itself fail-open
                    # (never raises), so the surrounding try/except here
                    # is defensive-in-depth, not load-bearing.
                    try:
                        from . import ws_events
                        ws_events.publish_position_changed(
                            account_id, action=ws_events.ACTION_CLOSE,
                            position_id=rec["pos_id"],
                            symbol=rec["symbol"],
                            side=rec["side"],
                            qty=rec["qty"],
                            avg=rec["avg"],
                            close_px=rec["close_px"],
                            realized_pnl=rec["realized"],
                            reason=reason_all,
                            trade_id=rec["result"].get("trade_id"),
                            new_balance=rec["result"]["new_balance"],
                            new_status=ws_status,
                            ts=int(_time.time()),
                        )
                    except Exception as _ws_exc:
                        logger.warning("[daemon/%s] WS notify failed pos=%s: %s",
                                       reason_all, rec["pos_id"], _ws_exc)

                    try:
                        AuditLog.objects.create(
                            event_type = f"daemon.{reason_all}",
                            action     = (
                                f"Daemon {reason_all.upper()} close: "
                                f"pos {rec['pos_id']} {rec['symbol']} {rec['side'].upper()}"
                            ),
                            account    = account,
                            detail     = {
                                "position_id":             rec["pos_id"],
                                "symbol":                  rec["symbol"],
                                "side":                    rec["side"],
                                "close_px":                rec["close_px"],
                                "realized_pnl":            rec["realized"],
                                "reason":                  reason_all,
                                "trade_id":                rec["result"].get("trade_id"),
                                "equity_at_trigger":       round(equity, 2),
                                "margin_used_at_trigger":  round(margin_used, 2),
                            },
                        )
                    except Exception as _al_exc:
                        logger.warning("[daemon/%s] AuditLog failed pos=%s: %s",
                                       reason_all, rec["pos_id"], _al_exc)

                continue  # skip the per-position SL/TP loop for this account

        else:
            missing = symbols - prices.keys()
            logger.debug(
                "[daemon] acc=%s skipping stopout/liq check — missing prices: %s",
                account_id, missing,
            )
        # ────────────────────────────────────────────────────────────────

        for pos in pos_list:
            if pos.symbol not in prices:
                skipped_stale += 1
                continue

            bid, ask   = prices[pos.symbol]
            side       = pos.side          # 'BUY' or 'SELL' (DB uppercase)
            trigger_px = bid if side == "BUY" else ask
            close_px   = bid if side == "BUY" else ask

            sl = float(pos.sl) if pos.sl is not None else None
            tp = float(pos.tp) if pos.tp is not None else None

            sl_hit = sl is not None and (
                (side == "BUY"  and trigger_px <= sl) or
                (side == "SELL" and trigger_px >= sl)
            )
            tp_hit = tp is not None and (
                (side == "BUY"  and trigger_px >= tp) or
                (side == "SELL" and trigger_px <= tp)
            )

            if not sl_hit and not tp_hit:
                continue

            reason = "daemon_tp" if tp_hit else "daemon_sl"
            spec   = get_spec(pos.symbol)
            dec    = spec.price_decimals
            close_px_r = round(close_px, dec)

            # MARGIN-02 — see simulator/pnl_engine.py; same formula as
            # every other close path (WS and the Step 5 daemon block above).
            from . import pnl_engine as _pnl_engine
            realized = _pnl_engine.position_pnl_float(
                side, float(pos.avg_price), close_px_r, float(pos.qty), pos.symbol,
                account_currency=getattr(account, "currency", "USD") or "USD",
                contract_size=crypto_terms.contract(pos),
            )
            realized = round(realized, 8)

            new_balance = running_balance + realized
            new_equity  = new_balance  # simplified: remaining floating not computed in Step 3

            pos_mem = {
                "id":        pos.id,
                "symbol":    pos.symbol,
                "side":      pos.side.lower(),
                "qty":       float(pos.qty),
                "avg":       float(pos.avg_price),
                "sl":        sl,
                "tp":        tp,
                "opened_at": pos.opened_at.timestamp() if pos.opened_at else _time.time(),
            }

            # SPREAD-02 — see _daemon_pricing_context docstring: executable
            # == raw here, no markup applied by this path (unchanged).
            pricing_context = _daemon_pricing_context(pos.symbol, bid, ask, profile=reason)

            try:
                result = _close_position_sync(
                    pos_mem, account_id, close_px_r, reason, realized, new_balance, new_equity,
                    pricing_context=pricing_context,
                    account_currency=getattr(account, "currency", "USD") or "USD",
                )
            except Exception as exc:
                logger.error("[daemon] close failed pos=%s: %s", pos.id, exc, exc_info=True)
                continue

            if margin_policy.enabled(account.account_type) and result.get("ok") is False:
                continue
            if result.get("already_closed"):
                logger.info("[daemon] pos %s already closed (race), skipping", pos.id)
                continue

            running_balance = result["new_balance"]
            closed += 1

            # Step 4 — push live WS notification to any connected consumer
            # for this account. O.6c-1o — generalized to the
            # position.changed contract (ws_events.py), action="close".
            try:
                from . import ws_events
                ws_events.publish_position_changed(
                    account_id, action=ws_events.ACTION_CLOSE,
                    position_id=pos.id,
                    symbol=pos.symbol,
                    side=pos.side.lower(),
                    qty=float(pos.qty),
                    avg=float(pos.avg_price),
                    close_px=close_px_r,
                    realized_pnl=realized,
                    reason=reason,
                    trade_id=result.get("trade_id"),
                    new_balance=result["new_balance"],
                    new_status=result.get("new_status", "Activo"),
                    ts=int(_time.time()),
                )
                logger.debug("[daemon] WS notify sent account_%s pos=%s", account_id, pos.id)
            except Exception as _ws_exc:
                logger.warning("[daemon] WS notify failed pos=%s: %s", pos.id, _ws_exc)

            try:
                AuditLog.objects.create(
                    event_type = f"daemon.{reason}",
                    action     = f"Daemon {reason.upper()} close: pos {pos.id} {pos.symbol} {pos.side}",
                    account    = account,
                    detail     = {
                        "position_id":  pos.id,
                        "symbol":       pos.symbol,
                        "side":         pos.side,
                        "close_px":     close_px_r,
                        "realized_pnl": realized,
                        "reason":       reason,
                        "trade_id":     result.get("trade_id"),
                    },
                )
            except Exception as exc:
                logger.warning("[daemon] AuditLog failed pos=%s: %s", pos.id, exc)

            logger.info(
                "[daemon] pos=%s sym=%s side=%s close_px=%s realized=%.2f reason=%s bal=%.2f",
                pos.id, pos.symbol, pos.side, close_px_r, realized, reason, running_balance,
            )

    elapsed_ms = round((_time.monotonic() - t0) * 1000)
    logger.info(
        "[daemon] scan done: scanned=%d closed=%d skipped_stale=%d elapsed=%dms worker=%s",
        scanned, closed, skipped_stale, elapsed_ms, self.request.hostname,
    )
    return {
        "scanned":        scanned,
        "closed":         closed,
        "skipped_stale":  skipped_stale,
        "elapsed_ms":     elapsed_ms,
    }


# ──────────────────────────────────────────────────────
# ORDER-MANAGEMENT-V2A — Offline pending-order trigger/expiry daemon
# Sibling of scan_positions_task above, dedicated schedule (design lock
# section 8 — NOT folded into scan_positions_task's own responsibility).
# Catches limit/stop triggers and GTC/expires_at sweeps while the
# trader's WebSocket is disconnected.
# ──────────────────────────────────────────────────────

@shared_task(
    name="simulator.scan_pending_orders",
    bind=True,
    max_retries=0,
    acks_late=True,
    soft_time_limit=25,
    time_limit=29,
)
def scan_pending_orders_task(self) -> dict:
    """
    Offline execution daemon for PendingOrder (ORDER-MANAGEMENT-V2A).
    Per tick cycle: for every status=PENDING row, checks expiry first
    (design lock section 6 — precedence over trigger), then the trigger
    condition table (design lock section 2/C). Every actual state
    transition — TRIGGERED, EXPIRED, or REJECTED — happens INSIDE
    consumers._trigger_pending_order_core(), under its own
    select_for_update(PendingOrder) + BrokerRiskLock + TradingAccount +
    Position lock chain: the exact same function
    TradingConsumer._check_pending_triggers() (the live WS path) calls.
    Zero duplicated margin/risk/expiry logic between the live and daemon
    paths — this task only decides WHICH rows to attempt and WHAT
    execution_price to pass; the decision itself always happens in that
    one shared, lock-protected function.
    """
    import time as _time
    from django.utils import timezone as _tz
    from .models import PendingOrder
    from .consumers import _trigger_pending_order_core, _pending_trigger_condition_met

    t0  = _time.monotonic()
    now = _tz.now()

    pending = list(
        PendingOrder.objects
        .filter(status=PendingOrder.PENDING)
        .only("id", "symbol", "side", "order_type", "trigger_price", "expires_at", "account_id")
        .order_by("account_id", "id")
    )

    if not pending:
        logger.debug("[pending_daemon] no pending orders")
        return {"scanned": 0, "triggered": 0, "expired": 0, "skipped_stale": 0, "elapsed_ms": 0}

    scanned       = len(pending)
    triggered     = 0
    expired       = 0
    skipped_stale = 0

    # One Redis GET per unique symbol across the whole batch — same
    # dedupe intent as scan_positions_task's per-account grouping, here
    # broker-wide since PendingOrder rows are not grouped by account for
    # pricing the way an account's own open Position rows are.
    symbols = {p.symbol for p in pending}
    prices: dict = {}
    for sym in symbols:
        bid, ask = _read_cached_price(sym)
        if bid is not None and ask is not None:
            prices[sym] = (bid, ask)

    for po in pending:
        if po.expires_at is not None and po.expires_at <= now:
            # Route through the SAME shared core so the expiry write
            # happens under the SAME select_for_update + status re-check
            # as everything else (design lock section 5 — no separate,
            # un-locked write here; a live tick could be mid-trigger for
            # this exact row at this exact instant). execution_price is
            # never read on the expiry branch (checked first, inside the
            # core, before execution_price is ever touched) — the 0.0
            # placeholder is intentionally inert.
            try:
                result = _trigger_pending_order_core(po.id, 0.0)
            except Exception as exc:
                logger.error("[pending_daemon] expiry check failed pending_order_id=%s: %s",
                             po.id, exc, exc_info=True)
                continue
            if result.get("code") == "expired":
                expired += 1
            continue

        if po.symbol not in prices:
            skipped_stale += 1
            continue

        bid, ask = prices[po.symbol]
        if not _pending_trigger_condition_met(po.order_type, po.side, float(po.trigger_price), bid, ask):
            continue

        execution_price = ask if po.side == "BUY" else bid
        try:
            result = _trigger_pending_order_core(po.id, execution_price, execution_quote={"bid": bid, "ask": ask, "time": __import__("time").time(), "source": "validated_cache"})
        except Exception as exc:
            logger.error("[pending_daemon] trigger failed pending_order_id=%s: %s",
                         po.id, exc, exc_info=True)
            continue
        if result.get("ok"):
            triggered += 1
            logger.info(
                "[pending_daemon] pending_order_id=%s symbol=%s side=%s exec_px=%s -> position_id=%s",
                po.id, po.symbol, po.side, execution_price, result.get("position_id"),
            )

    elapsed_ms = round((_time.monotonic() - t0) * 1000)
    logger.info(
        "[pending_daemon] scan done: scanned=%d triggered=%d expired=%d skipped_stale=%d elapsed=%dms worker=%s",
        scanned, triggered, expired, skipped_stale, elapsed_ms, self.request.hostname,
    )
    return {
        "scanned":       scanned,
        "triggered":     triggered,
        "expired":       expired,
        "skipped_stale": skipped_stale,
        "elapsed_ms":    elapsed_ms,
    }


# ──────────────────────────────────────────────────────
# PHASE 2A — Cross-process price cache read validation
# Read-only. No DB writes. No execution logic.
# Remove or keep as smoke test after Phase 2A ships.
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.test_price_cache_read",
    bind=True,
    max_retries=0,
)
def test_price_cache_read(self, symbol: str = "EUR/USD") -> dict:
    """
    Validate that this Celery worker process can read FeedManager-written
    prices from Redis. No DB access, no side effects.
    """
    bid, ask = _read_cached_price(symbol)
    stale = bid is None or ask is None
    logger.info(
        "[test_price_cache_read] symbol=%s bid=%s ask=%s stale=%s worker=%s",
        symbol, bid, ask, stale, self.request.hostname,
    )
    return {
        "symbol": symbol,
        "bid":    bid,
        "ask":    ask,
        "stale":  stale,
    }


# ──────────────────────────────────────────────────────
# PHASE 4B.3 — Challenge periodic evaluator
# Reads ChallengeEnrollment rows, delegates to challenge_engine.
# No execution engine, no consumers, no risk_engine writes.
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.evaluate_all_challenges",
    bind=True,
    max_retries=0,
    acks_late=True,
    soft_time_limit=5 * 60,   # 5 min soft — warn before hard kill
    time_limit=8 * 60,        # 8 min hard kill
)
def evaluate_all_challenges_task(self) -> dict:
    """
    Evaluate every active ChallengeEnrollment (PHASE_1 or PHASE_2).

    Delegates entirely to challenge_engine.evaluate_enrollment_now(), which
    handles atomic state transitions. This task only orchestrates the batch
    and counts outcomes — it never mutates enrollment state directly.

    One enrollment failure never aborts the rest of the batch.
    """
    import time as _t
    from .models import ChallengeEnrollment
    from . import challenge_engine

    t0 = _t.monotonic()
    active_statuses = (ChallengeEnrollment.ST_PHASE_1, ChallengeEnrollment.ST_PHASE_2)
    enrollment_ids = list(
        ChallengeEnrollment.objects
        .filter(status__in=active_statuses)
        .values_list("id", flat=True)
    )

    processed = advanced = failed = errors = 0
    logger.info(
        "[evaluate_challenges] starting batch count=%d worker=%s",
        len(enrollment_ids), self.request.hostname,
    )

    for enrollment_id in enrollment_ids:
        try:
            result = challenge_engine.evaluate_enrollment_now(enrollment_id)
            processed += 1
            if result.status == challenge_engine.PASSED:
                advanced += 1
                logger.info(
                    "[evaluate_challenges] enrollment=%d PASSED — advanced",
                    enrollment_id,
                )
            elif result.status == challenge_engine.FAILED:
                failed += 1
                logger.info(
                    "[evaluate_challenges] enrollment=%d FAILED reason=%r",
                    enrollment_id, result.fail_reason,
                )
            else:
                logger.debug(
                    "[evaluate_challenges] enrollment=%d IN_PROGRESS metrics=%s",
                    enrollment_id, result.metrics,
                )
        except Exception as exc:
            errors += 1
            logger.error(
                "[evaluate_challenges] enrollment=%d unhandled error: %r",
                enrollment_id, exc,
                exc_info=True,
            )

    elapsed_ms = round((_t.monotonic() - t0) * 1000)
    summary = {
        "processed": processed,
        "advanced":  advanced,
        "failed":    failed,
        "errors":    errors,
        "elapsed_ms": elapsed_ms,
    }
    logger.info("[evaluate_challenges] done %s", summary)
    return summary


# ──────────────────────────────────────────────────────
# AUDIT-01 (post-review correction) — the ONLY sanctioned call site for
# persisting RISK-03 alert observations into BrokerAuditEvent. Runs
# independent of the admin dashboard: alert history exists whether or
# not any staff member ever opens the Broker Control Center. See
# broker_audit.observe_broker_alerts() and CELERY_BEAT_SCHEDULE in
# settings.py ("observe-broker-risk-alerts-5m").
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.observe_broker_risk_alerts",
    bind=True,
    max_retries=0,
    acks_late=True,
    soft_time_limit=25,
    time_limit=29,
)
def observe_broker_risk_alerts_task(self) -> dict:
    import time as _t
    from .broker_audit import observe_broker_alerts
    t0 = _t.monotonic()
    written = observe_broker_alerts()
    elapsed_ms = round((_t.monotonic() - t0) * 1000)
    logger.info("[observe_broker_risk_alerts] written=%d elapsed_ms=%d", written, elapsed_ms)
    return {"written": written, "elapsed_ms": elapsed_ms}


# ──────────────────────────────────────────────────────
# O.3d-3 — the ONLY sanctioned periodic entry point for persisting
# Treasury stuck-execution observations into BrokerAuditEvent. Runs
# independent of any admin dashboard — observation history exists
# whether or not any staff member ever looks. See
# broker_audit.observe_stuck_treasury_executions() (O.3d-2, unmodified)
# and CELERY_BEAT_SCHEDULE in settings.py
# ("observe-treasury-stuck-executions-15m").
#
# Same shape as observe_broker_risk_alerts_task above, deliberately:
# max_retries=0, no default_retry_delay — a task-level retry would
# accomplish nothing here, because every individual BrokerAuditEvent
# write inside observe_stuck_treasury_executions() is already
# fail-open by construction (record_event()'s own contract, verified
# in O.3d-2's own test suite) and never raises on its own. This task
# does NOT catch exceptions from the observe_stuck_treasury_executions()
# call itself: if inspect_stuck_treasury_execution() (a plain read, no
# fail-open wrapper of its own) ever raises — e.g. a genuine DB
# connectivity failure — that propagates out of this task uncaught and
# Celery marks the task failed, exactly the same undocumented-but-real
# behavior observe_broker_risk_alerts_task already has for the
# equivalent RISK-03 read. Only the WRITE side is fail-open; the READ
# side is not silently swallowed here or anywhere in this call chain.
#
# This task calls observe_stuck_treasury_executions() and (O.4e-4)
# observe_treasury_stuck_execution_escalations(), in that order, and
# nothing else — never inspect_stuck_treasury_execution() directly,
# never mark_treasury_execution_failed(), never credit_wallet()/
# debit_wallet(), and never assigns to any TreasuryOperationRequest,
# Wallet or WalletTransaction field. It cannot move money, structurally.
#
# O.4e-4 — escalation runs SECOND, after observation has already
# committed its own transaction(s). This ordering is required, not
# incidental: escalation decides persistence from Min(timestamp) over
# EV_TREASURY_STUCK_EXECUTION_OBSERVED rows, a value that can only stay
# the same or move further into the past as more rows accumulate —
# running observation first (so this tick's own row, if any, is already
# durable) and escalation second cannot produce a different, let alone
# incorrect, result than running them further apart in time would. Both
# calls are independent, self-contained, and neither is fail-open at
# the task level for the same reason observe_stuck_treasury_executions()
# already documents above — only their own BrokerAuditEvent writes are.
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.observe_treasury_stuck_executions",
    bind=True,
    max_retries=0,
    acks_late=True,
    soft_time_limit=25,
    time_limit=29,
)
def observe_treasury_stuck_executions_task(self) -> dict:
    import time as _t
    from .broker_audit import (
        observe_stuck_treasury_executions,
        observe_treasury_stuck_execution_escalations,
    )
    t0 = _t.monotonic()
    written = observe_stuck_treasury_executions()
    escalated = observe_treasury_stuck_execution_escalations()
    elapsed_ms = round((_t.monotonic() - t0) * 1000)
    logger.info(
        "[observe_treasury_stuck_executions] written=%d escalated=%d elapsed_ms=%d",
        written, escalated, elapsed_ms,
    )
    return {"written": written, "escalated": escalated, "elapsed_ms": elapsed_ms}


# ──────────────────────────────────────────────────────
# O.4e-2 — Celery Beat Heartbeat Staleness Foundation, signal A
# ("is Beat actually ticking?") only — see broker_audit.py's O.4e-2
# module comment and docs/TREASURY_INCIDENT_RUNBOOK.md §2 for the full
# A/B split this deliberately keeps separate.
#
# Persists exactly one EV_CELERY_BEAT_HEARTBEAT BrokerAuditEvent row per
# tick via record_celery_beat_heartbeat() (unmodified — this task adds
# no logic of its own beyond timing/logging, same shape as every other
# task in this file). Distinct from the pre-existing "simulator.ping"
# task (beat-heartbeat-5m in CELERY_BEAT_SCHEDULE) — ping_task's job is
# a generic worker round-trip check with no durable storage; this task's
# job is specifically to give inspect_celery_beat_heartbeat_staleness()
# something durable to read. Not wired into CELERY_BEAT_SCHEDULE by this
# change itself — see settings.py's own O.4e-2 entry, added alongside
# this task in the same block.
#
# max_retries=0, no default_retry_delay: record_celery_beat_heartbeat()
# is already fail-open via record_event()'s own contract (never raises)
# — a task-level retry would accomplish nothing a fresh tick 5 minutes
# later doesn't already provide.
#
# Never calls credit_wallet()/debit_wallet()/execute_treasury_request()/
# mark_treasury_execution_failed(), never touches TreasuryOperationRequest,
# Wallet, WalletTransaction or InternalTransfer — cannot move money,
# structurally.
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.record_celery_beat_heartbeat",
    bind=True,
    max_retries=0,
    acks_late=True,
    soft_time_limit=15,
    time_limit=19,
)
def record_celery_beat_heartbeat_task(self) -> dict:
    import time as _t
    from .broker_audit import record_celery_beat_heartbeat
    t0 = _t.monotonic()
    event = record_celery_beat_heartbeat()
    elapsed_ms = round((_t.monotonic() - t0) * 1000)
    written = event is not None
    logger.info("[record_celery_beat_heartbeat] written=%s elapsed_ms=%d", written, elapsed_ms)
    return {"written": written, "elapsed_ms": elapsed_ms}


# ──────────────────────────────────────────────────────
# WITHDRAWAL-SECURITY-EXTENSION-01 — VerifiedWithdrawalWallet cooldown sweep
# Defensive backup to verified_wallets.get_active_wallet()'s lazy
# activation — same dual (lazy + daemon) pattern as scan_pending_orders_task
# above relative to consumers.py's lazy PendingOrder expiry check. Only
# ever activates rows whose cooldown_until has already elapsed; never
# touches Wallet/WalletTransaction/WithdrawalRequest — cannot move money.
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.sweep_verified_wallets",
    bind=True,
    max_retries=0,
    acks_late=True,
    soft_time_limit=15,
    time_limit=19,
)
def sweep_verified_wallets_task(self) -> dict:
    import time as _t
    from .verified_wallets import sweep_activate_due_wallets
    t0 = _t.monotonic()
    activated = sweep_activate_due_wallets()
    elapsed_ms = round((_t.monotonic() - t0) * 1000)
    logger.info("[sweep_verified_wallets] activated=%d elapsed_ms=%d", activated, elapsed_ms)
    return {"activated": activated, "elapsed_ms": elapsed_ms}


# ──────────────────────────────────────────────────────
# IB-COMMISSION-TRIGGERS-02A — durable-event commission sweep
# Read-only against the engines that produce LotExecutionEvent/
# ChallengeEnrollment/Deposit (simulator/consumers.py, simulator/views.py)
# — this task and simulator/ib_commission_triggers.py never write to any
# of those tables, only read already-durable rows and idempotently
# generate PENDING IBCommissionObligation rows via the existing
# generate_*_obligation() functions in simulator/ib_commission.py.
# PER_LOT / CHALLENGE_PERCENT / DEPOSIT_PERCENT /
# TRADING_COMMISSION_REVENUE_SHARE / SPREAD_REVENUE_SHARE
# (IB-COMMISSION-PARITY-09C.1 added the last one) — CPA_BONUS remains
# explicitly on HOLD / POLICY_PENDING (IB-COMMISSION-TRIGGERS-02 Design
# Lock V1 / 02C Design Lock) and has no sweep here. Same lightweight
# periodic-sweep shape as sweep_verified_wallets_task/
# scan_pending_orders_task above — a pure service-layer call, no
# financial write of its own.
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.sweep_ib_commission_triggers",
    bind=True,
    max_retries=0,
    acks_late=True,
    soft_time_limit=25,
    time_limit=29,
)
def sweep_ib_commission_triggers_task(self, minutes_back: int = 30) -> dict:
    import time as _t
    from datetime import timedelta

    from django.utils import timezone

    from .ib_commission_triggers import (
        sweep_challenge_percent, sweep_deposit_percent, sweep_per_lot,
        sweep_spread_revenue_share, sweep_trading_commission_revenue_share,
    )

    t0 = _t.monotonic()
    cutoff = timezone.now() - timedelta(minutes=minutes_back)

    from .ib_network import sweep_network
    network = sweep_network()
    per_lot = sweep_per_lot(cutoff, scheduled=True)
    # The network transaction can also insert the direct obligation. Count
    # that insert once under PER_LOT, distinct from the upper-level awards.
    for key in ("scanned", "generated"):
        per_lot[key] += network["direct_created"]
    challenge_percent = sweep_challenge_percent(cutoff, scheduled=True)
    deposit_percent = sweep_deposit_percent(cutoff, scheduled=True)
    trading_commission_revenue_share = sweep_trading_commission_revenue_share(cutoff, scheduled=True)
    spread_revenue_share = sweep_spread_revenue_share(cutoff, scheduled=True)

    elapsed_ms = round((_t.monotonic() - t0) * 1000)
    result = {
        "per_lot": per_lot,
        "network": network,
        "challenge_percent": challenge_percent,
        "deposit_percent": deposit_percent,
        "trading_commission_revenue_share": trading_commission_revenue_share,
        "spread_revenue_share": spread_revenue_share,
        "elapsed_ms": elapsed_ms,
    }
    logger.info("[sweep_ib_commission_triggers] %s", result)
    return result


# ──────────────────────────────────────────────────────
# IB-TREASURY-CREDIT-03 — settlement reconciliation.
# Read-only against Treasury's own execution engine (simulator/
# treasury_requests.py, simulator/wallet_ledger.py) — this task never
# approves or executes a TreasuryOperationRequest and never calls
# credit_wallet()/debit_wallet() itself; it only observes already-
# authoritative Treasury state (via
# ib_treasury_settlement.sync_obligation_from_treasury()) and mirrors
# APPROVED -> CREDITED onto the linked IBCommissionObligation once
# Treasury's own execution has already completed. Same lightweight
# periodic-sweep shape as sweep_ib_commission_triggers_task above — a
# pure service-layer call, no financial write of its own.
#
# UNSCHEDULED — per IB-TREASURY-CREDIT-03B's authorized scope, no Beat
# entry is added here (that would require a trx_simulator/settings.py
# change, out of this block's authorized file list). The task is fully
# defined and callable (.delay() / .apply()) for manual/ops invocation
# or a future block's Beat wiring, but does not run on any schedule
# today. Report this explicitly — do not assume it is scheduled.
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.reconcile_ib_treasury_settlement",
    bind=True,
    max_retries=0,
    acks_late=True,
    soft_time_limit=25,
    time_limit=29,
)
def reconcile_ib_treasury_settlement_task(self) -> dict:
    import time as _t

    from .ib_treasury_settlement import reconcile_approved_obligations

    t0 = _t.monotonic()
    result = reconcile_approved_obligations()
    result["elapsed_ms"] = round((_t.monotonic() - t0) * 1000)

    logger.info("[reconcile_ib_treasury_settlement] %s", result)
    return result


# ──────────────────────────────────────────────────────
# IB-REVERSALS-FRAUD-05C — reversal/adjustment reconciliation.
# Same shape and same UNSCHEDULED posture as
# reconcile_ib_treasury_settlement_task above: read-only against
# Treasury's own execution engine — this task never approves, rejects,
# or executes a TreasuryOperationRequest and never calls
# credit_wallet()/debit_wallet() itself; it only observes already-
# authoritative Treasury state (via
# ib_commission_reversal.sync_adjustment_from_treasury()) and mirrors
# APPROVED -> EXECUTED onto the linked IBCommissionAdjustment once
# Treasury's own execution has already completed.
#
# UNSCHEDULED — per IB-REVERSALS-FRAUD-05C's authorized scope, no Beat
# entry is added here (that would require a trx_simulator/settings.py
# change, out of this block's authorized file list). The task is fully
# defined and callable (.delay() / .apply()) for manual/ops invocation
# or a future block's Beat wiring, but does not run on any schedule
# today. Report this explicitly — do not assume it is scheduled.
# ──────────────────────────────────────────────────────
@shared_task(
    name="simulator.reconcile_ib_commission_adjustments",
    bind=True,
    max_retries=0,
    acks_late=True,
    soft_time_limit=25,
    time_limit=29,
)
def reconcile_ib_commission_adjustments_task(self) -> dict:
    import time as _t

    from .ib_commission_reversal import reconcile_pending_adjustments

    t0 = _t.monotonic()
    result = reconcile_pending_adjustments()
    result["elapsed_ms"] = round((_t.monotonic() - t0) * 1000)

    logger.info("[reconcile_ib_commission_adjustments] %s", result)
    return result


@shared_task(name="simulator.send_pending_deposit_confirmations")
def send_pending_deposit_confirmations():
    from .luma_confirmation_email import send_pending_confirmations
    return send_pending_confirmations()
