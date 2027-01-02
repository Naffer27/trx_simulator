import uuid
from decimal import Decimal

from django.db import models
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone

User = get_user_model()

# ─────────────────────────────────────────────
# Engine type classification
# Single source of truth — used in risk_engine, consumers, admin, wallet_ledger
# ─────────────────────────────────────────────
MARGIN_ENGINE_TYPES = frozenset({"RETAIL", "ECN", "STANDARD", "DEMO", "CRYPTO"})
DD_ENGINE_TYPES     = frozenset({"CHALLENGE", "FUNDED"})


# ─────────────────────────────────────────────
# Wallet system
# ─────────────────────────────────────────────

class Wallet(models.Model):
    """
    One per user. The single source of unallocated funds.

    available_balance is a MATERIALIZED sum of WalletTransaction.amount.
    It must NEVER be updated outside wallet_ledger.credit_wallet() /
    wallet_ledger.debit_wallet(). All writes are atomic and append a ledger row.

    pending_balance is informational (in-flight deposits, display only).
    It does NOT enter the ledger until the deposit is confirmed.
    """
    user              = models.OneToOneField(User, on_delete=models.PROTECT, related_name="wallet")
    currency          = models.CharField(max_length=6, default="USD")
    available_balance = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    pending_balance   = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    created_at        = models.DateTimeField(auto_now_add=True)
    updated_at        = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["user"], name="wallet_user_idx")]

    def __str__(self):
        return f"Wallet({self.user_id}) {self.currency} avail={self.available_balance}"


class TradingAccount(models.Model):
    # Nivel de cuenta (fondo)
    ACCOUNT_TIERS = [
        ('10K',  'Cuenta 10 000'),
        ('50K',  'Cuenta 50 000'),
        ('100K', 'Cuenta 100 000'),
    ]

    ACCOUNT_TYPES = [
        # Margin engine (broker real) — risk_engine uses margin_level / liquidation
        ('RETAIL',    'Retail'),
        ('ECN',       'ECN'),
        ('STANDARD',  'Standard'),
        ('DEMO',      'Demo'),
        ('CRYPTO',    'Crypto'),
        # DD engine (prop firm) — risk_engine uses drawdown / violations
        ('CHALLENGE', 'Challenge'),
        ('FUNDED',    'Funded'),
    ]

    # MONEY-INTEGRITY-FIX-01 — positive allowlist (fail-closed) of account
    # types whose .balance is traceable to a real Wallet debit at creation
    # (RETAIL/ECN/STANDARD/CRYPTO all go through wallet_ledger.transfer_to_account()
    # in create_account_view — see that view for the evidence). DEMO,
    # CHALLENGE and FUNDED all start from a synthetic catalog value
    # (AccountProduct.default_balance / ChallengeProduct.account_size) with
    # no wallet= debit ever occurring — their balance must never be movable
    # back into Wallet.available_balance via transfer_to_wallet(). Any
    # future account_type NOT explicitly listed here is denied by default,
    # not by name — see wallet_ledger.transfer_to_wallet().
    WITHDRAWABLE_ACCOUNT_TYPES = frozenset({
        "RETAIL",
        "ECN",
        "STANDARD",
        "CRYPTO",
    })

    user         = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True)
    wallet       = models.ForeignKey(
        "Wallet", on_delete=models.PROTECT,
        null=True, blank=True, related_name="trading_accounts",
        help_text="Wallet from which this account was funded",
    )
    account_type = models.CharField(max_length=10, choices=ACCOUNT_TYPES, default='CHALLENGE')
    tier         = models.CharField(max_length=4, choices=ACCOUNT_TIERS, null=True, blank=True, help_text="Elige el plan de fondeo (Challenge/Funded only)")

    phase = models.CharField(
        max_length=20,
        choices=[('Fase 1', 'Fase 1'), ('Fase 2', 'Fase 2'), ('Funded', 'Funded')],
        default='Fase 1'
    )

    # Saldos / métricas
    balance = models.DecimalField(max_digits=12, decimal_places=2, default=10000.00)
    equity = models.DecimalField(max_digits=12, decimal_places=2, default=10000.00)
    peak_balance = models.DecimalField(max_digits=12, decimal_places=2, default=10000.00)
    drawdown = models.DecimalField(max_digits=5, decimal_places=2, default=0.00)
    initial_balance = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    profit_target   = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    max_drawdown    = models.DecimalField(max_digits=12, decimal_places=2, default=1200.00)

    # Config cuenta
    currency = models.CharField(max_length=6, default='USD')  # presente hasta 0007
    leverage = models.PositiveIntegerField(default=50)
    netting_mode = models.BooleanField(
        default=False,
        help_text='True=Netting (consolidar por símbolo); False=Hedging (varias posiciones).'
    )

    # ── Product link + frozen rule snapshots (Phase 6B) ───────────────────────
    account_product = models.ForeignKey(
        'AccountProduct', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='trading_accounts',
    )
    product_code_snapshot       = models.CharField(max_length=32, null=True, blank=True)
    product_name_snapshot       = models.CharField(max_length=64, null=True, blank=True)
    leverage_snapshot           = models.PositiveIntegerField(null=True, blank=True)
    spread_pips_snapshot        = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    commission_per_lot_snapshot = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    allowed_symbols_snapshot    = models.JSONField(null=True, blank=True)
    max_lot_size_snapshot       = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    margin_call_level_snapshot  = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    stopout_level_snapshot      = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)

    # O.6c-1e — configurable margin-concentration policy, frozen at account
    # creation, same discipline as the snapshots above. null = pre-O.6c-1e
    # account (or a pre-O.6c-1e product never updated) — the consumer
    # hydration step falls back to the exact historical global default
    # (10.00 / 50.00), never a destructive backfill.
    max_margin_per_trade_pct_snapshot = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    max_total_margin_pct_snapshot     = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)

    # SPREAD-04 — full commercial pricing policy frozen at creation time
    # (see simulator/commercial_pricing.py). null = pre-SPREAD-04 account;
    # the resolver falls back to reconstructing an equivalent profile from
    # the flat *_snapshot fields above, never a destructive backfill.
    commercial_profile_snapshot = models.JSONField(null=True, blank=True)

    STATUS_ACTIVE    = 'Activo'
    STATUS_SUSPENDED = 'Suspendido'
    STATUS_VIOLATED  = 'Violado'
    STATUS_CLOSED    = 'Cerrado'
    STATUS_FUNDED    = 'Completado'

    STATUS_CHOICES = [
        ('Activo',     'Active'),
        ('Suspendido', 'Suspended'),
        ('Violado',    'Violated'),
        ('Cerrado',    'Closed'),
        ('Completado', 'Funded/Completed'),
    ]

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Activo')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["status"], name="acc_status_idx"),
            models.Index(fields=["user", "phase"], name="acc_user_phase_idx"),
        ]

    def __str__(self):
        usr = getattr(self.user, 'username', self.user_id)
        if self.account_type in MARGIN_ENGINE_TYPES:
            bal = self.initial_balance or self.balance
            return f"{usr} — {self.account_type} ${bal} — {self.status}"
        return f"{usr} — {self.account_type}/{self.tier} — {self.phase}"

    # ------------------------------
    # 🆕 Validador de reglas de fondeo
    # ------------------------------
    def check_rules(self):
        from .models import LedgerEntry

        # New accounts have no PK yet — skip suspension/ledger checks entirely.
        # Balance at $0 on creation is intentional (wallet-funded flow), not a wipeout.
        if self._state.adding:
            return

        def _d(v):
            return Decimal(str(v)) if not isinstance(v, Decimal) else v

        # ---- Profit Target (Challenge/Funded only) ----
        if (
            self.account_type in ('CHALLENGE', 'FUNDED')
            and self.profit_target is not None
            and _d(self.balance) >= (_d(self.profit_target) + _d(self.equity or 0))
        ):
            if self.phase == 'Fase 1':
                self.phase = 'Fase 2'
                LedgerEntry.objects.create(
                    account=self,
                    event_type=LedgerEntry.EV_ADJUST,
                    amount=0,
                    balance_after=self.balance,
                    meta={"msg": "Avanzó a Fase 2"},
                )
            elif self.phase == 'Fase 2':
                self.phase = 'Funded'
                LedgerEntry.objects.create(
                    account=self,
                    event_type=LedgerEntry.EV_ADJUST,
                    amount=0,
                    balance_after=self.balance,
                    meta={"msg": "Cuenta ahora es Funded"},
                )

        # ---- Max Drawdown ----
        # DD engine (CHALLENGE/FUNDED): drawdown breach suspends account.
        # Margin engine (RETAIL/ECN/STANDARD/DEMO/CRYPTO): only full wipeout suspends;
        # real stopout is handled by the consumer's margin-level check.
        if self.account_type not in MARGIN_ENGINE_TYPES:
            if _d(self.drawdown) >= _d(self.max_drawdown) or _d(self.balance) <= 0:
                self.status = 'Suspendido'
                LedgerEntry.objects.create(
                    account=self,
                    event_type=LedgerEntry.EV_ADJUST,
                    amount=0,
                    balance_after=self.balance,
                    meta={"msg": "Cuenta suspendida por drawdown"},
                )
        else:
            if _d(self.balance) <= 0:
                self.status = 'Suspendido'
                LedgerEntry.objects.create(
                    account=self,
                    event_type=LedgerEntry.EV_ADJUST,
                    amount=0,
                    balance_after=self.balance,
                    meta={"msg": "Cuenta suspendida — balance agotado"},
                )

        # ---- Equity Check ----
        if _d(self.equity) <= 0:
            self.status = 'Completado'

    # Tier → starting balance used when initial_balance is omitted (challenge/funded path)
    _TIER_INITIAL = {
        '10K':  Decimal('10000'),
        '50K':  Decimal('50000'),
        '100K': Decimal('100000'),
    }

    def save(self, *args, **kwargs):
        def _d(v):
            return Decimal(str(v)) if not isinstance(v, Decimal) else v

        if self._state.adding:
            # ── Determine the canonical starting balance ───────────────────
            # Priority order:
            #  1. initial_balance — set explicitly (RETAIL admin form, or API)
            #  2. tier default    — challenge/funded accounts without explicit initial_balance
            #  3. balance field   — population_engine / anything that set balance directly
            if self.initial_balance is not None:
                ib = _d(self.initial_balance)
            elif self.tier and self.tier in self._TIER_INITIAL:
                ib = self._TIER_INITIAL[self.tier]
            else:
                ib = _d(self.balance)

            # Sync all three balance fields to the canonical starting value
            self.initial_balance = ib
            self.balance         = ib
            self.equity          = ib
            self.peak_balance    = ib
        else:
            # Existing account: ensure initial_balance is populated (pre-migration safety)
            if self.initial_balance is None:
                self.initial_balance = _d(self.balance)

        self.check_rules()
        super().save(*args, **kwargs)


class Position(models.Model):
    """Posiciones abiertas (hedging soportado: múltiples por símbolo)."""
    BUY = 'BUY'
    SELL = 'SELL'
    SIDE_CHOICES = [(BUY, BUY), (SELL, SELL)]

    account = models.ForeignKey(TradingAccount, on_delete=models.CASCADE, related_name='positions')
    symbol = models.CharField(max_length=12)                       # p.ej. 'EUR/USD', 'BTCUSD'
    side = models.CharField(max_length=4, choices=SIDE_CHOICES)
    qty = models.DecimalField(max_digits=18, decimal_places=6, default=0)   # tamaño
    avg_price = models.DecimalField(max_digits=18, decimal_places=6)        # precio medio de entrada
    sl = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    tp = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)

    external_id = models.CharField(max_length=64, null=True, blank=True)    # id externo (LP/exchange)
    opened_at = models.DateTimeField(auto_now_add=True)

    # SPREAD-02 — pricing context captured at open (simulator/pricing_context.py).
    # null = not captured (historical rows, or an execution path this block
    # doesn't cover — see docs). Copied verbatim into Trade.pricing_context_open
    # at close time; never recomputed.
    pricing_context = models.JSONField(null=True, blank=True)
    execution_terms = models.JSONField(null=True, blank=True, editable=False)

    # BOOK-04b — the PRINCIPAL routing decision: the one taken when this
    # Position was created for the very first time. Never overwritten by
    # a later netting merge — each merge increment gets its own separate
    # RoutingDecision row (see RoutingDecision.position), but this pointer
    # stays fixed. NULL for every Position opened before this block
    # existed, and for every open while ROUTING_ENGINE_ENABLED is False —
    # never fabricated retroactively. on_delete=SET_NULL: RoutingDecision
    # rows are append-only and are never expected to be deleted in
    # practice, but this mirrors the same defensive discipline already
    # used for every other FK of this kind in the project (e.g.
    # BrokerAuditEvent.account/trade).
    routing_decision = models.ForeignKey(
        "RoutingDecision", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        indexes = [
            models.Index(fields=['account', 'symbol']),
            # Supports ORDER BY opened_at in simulation tick + force-close queries
            models.Index(fields=["account", "opened_at"], name="pos_acc_opened_idx"),
        ]

    def __str__(self):
        return f"{self.account_id} {self.symbol} {self.side} qty={self.qty} @ {self.avg_price}"


class LotExecutionEvent(models.Model):
    """
    IB-PER-LOT-EXECUTION-EVENT-DESIGN-01 — durable, unconditional marker
    for exactly one position-open-or-merge execution. The reliable anchor
    IB PER_LOT commission needs (future block, not implemented here):
    Position.id is insufficient (a netting merge reuses it — no new row),
    and BrokerLedger REV_SPREAD is conditional (only when the spread fee
    is nonzero) and best-effort (nested savepoint, never blocks a trade
    on its own failure) — see IB-COMMISSION-RULES-DESIGN-01A. This model
    exists specifically to give every eligible execution its own
    permanent, uniquely-identified row.

    Created inside the SAME transaction.atomic() as the Position write —
    never a nested savepoint, never best-effort. Unlike BrokerLedger/
    BrokerAuditEvent (deliberately fail-open — a write failure there must
    never block a trade), THIS row is the anchor future commission math
    depends on: a failure to write it must abort the whole execution
    (Position create/merge, balance, commission, spread — everything),
    not silently proceed without it.

    on_delete=SET_NULL (never PROTECT) on `position`: every Position ever
    opened will have at least one of these rows once this is wired in, so
    PROTECT would make every future Position close raise ProtectedError.
    SET_NULL preserves this row (and all its own snapshot fields —
    symbol/side/qty/execution_price/merged/entry_path — untouched)
    permanently, exactly the historical durability this model exists for,
    while leaving `position` nulled out once the Position is gone. No
    change to any existing close/delete path is required.

    No idempotency key of its own: neither insertion point that creates
    these rows is ever retried for the same logical execution
    (_db_open_position_atomic runs once per WS-processed order;
    _trigger_pending_order_core's own PendingOrder row lock already
    guarantees only one of its two callers — the live WS tick and the
    offline Celery daemon — ever reaches the Position write for a given
    PendingOrder). Duplicate-*payment* protection belongs one layer up,
    at a future IBCommissionObligation's own uniqueness constraint —
    not built here.
    """
    ENTRY_MANUAL_WS       = "manual_ws"
    ENTRY_PENDING_TRIGGER = "pending_trigger"
    ENTRY_PATH_CHOICES = [
        (ENTRY_MANUAL_WS,       "Manual WS order"),
        (ENTRY_PENDING_TRIGGER, "Pending/stop/limit trigger"),
    ]

    account = models.ForeignKey(
        TradingAccount, on_delete=models.PROTECT, related_name="lot_execution_events",
    )
    position = models.ForeignKey(
        Position, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="lot_execution_events",
    )
    symbol          = models.CharField(max_length=12)
    side            = models.CharField(max_length=4)
    qty             = models.DecimalField(max_digits=18, decimal_places=6)
    execution_price = models.DecimalField(max_digits=18, decimal_places=6)
    merged          = models.BooleanField()
    entry_path      = models.CharField(max_length=20, choices=ENTRY_PATH_CHOICES)
    # PendingOrder.id, entry_path=ENTRY_PENDING_TRIGGER only — plain
    # integer, not a FK (mirrors the same "plain id, not FK" choice
    # already used for IBCommissionObligation.source_event_id in
    # IB-COMMISSION-RULES-DESIGN-01, avoiding coupling to PendingOrder's
    # own lifecycle/on_delete semantics).
    source_order_id = models.BigIntegerField(null=True, blank=True)
    created_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["account", "created_at"]),
        ]

    def __str__(self):
        return (
            f"LotExecutionEvent(account={self.account_id} {self.symbol} "
            f"{self.side} qty={self.qty} merged={self.merged} path={self.entry_path})"
        )


class PendingOrder(models.Model):
    """ORDER-MANAGEMENT-V2A — Pending (limit/stop) orders. Never executes
    directly: only records intent + trigger condition. Execution always
    happens through the same market-open authority a real market order
    uses (see simulator/consumers.py::_trigger_pending_order_core) —
    trigger_price only decides WHEN to attempt the open, never the fill
    price (see that function's docstring)."""
    LIMIT = 'LIMIT'
    STOP = 'STOP'
    ORDER_TYPE_CHOICES = [(LIMIT, LIMIT), (STOP, STOP)]

    BUY = 'BUY'
    SELL = 'SELL'
    SIDE_CHOICES = [(BUY, BUY), (SELL, SELL)]

    PENDING = 'PENDING'
    TRIGGERED = 'TRIGGERED'
    CANCELLED = 'CANCELLED'
    EXPIRED = 'EXPIRED'
    REJECTED = 'REJECTED'
    STATUS_CHOICES = [
        (PENDING,   PENDING),
        (TRIGGERED, TRIGGERED),
        (CANCELLED, CANCELLED),
        (EXPIRED,   EXPIRED),
        (REJECTED,  REJECTED),
    ]

    account = models.ForeignKey(TradingAccount, on_delete=models.CASCADE, related_name='pending_orders')
    symbol = models.CharField(max_length=12)
    side = models.CharField(max_length=4, choices=SIDE_CHOICES)
    order_type = models.CharField(max_length=5, choices=ORDER_TYPE_CHOICES)
    qty = models.DecimalField(max_digits=18, decimal_places=6)
    trigger_price = models.DecimalField(max_digits=18, decimal_places=6)
    sl = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    tp = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(null=True, blank=True)   # null = GTC
    triggered_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    # Audited in ORDER-MANAGEMENT-V2A — DESIGN LOCK FINAL, section 11.A:
    # NOT a FK (Position rows can later close/disappear — same precedent
    # as Trade never keeping a live FK back to the Position it closed),
    # just a historical pointer set once, at the moment this order
    # TRIGGERED, to whichever Position absorbed the fill (new row, or an
    # existing row on a netting merge — see _trigger_pending_order_core).
    triggered_position_id = models.IntegerField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["account", "status"], name="pendord_acc_status_idx"),
            models.Index(fields=["symbol", "status"], name="pendord_sym_status_idx"),
            models.Index(fields=["status", "expires_at"], name="pendord_status_exp_idx"),
        ]

    def __str__(self):
        return f"{self.account_id} {self.symbol} {self.order_type} {self.side} qty={self.qty} trig={self.trigger_price} [{self.status}]"


class LedgerEntry(models.Model):
    """Libro mayor: cada evento contable."""
    EV_DEPOSIT = 'DEPOSIT'
    EV_WITHDRAW = 'WITHDRAW'
    EV_COMMISSION = 'COMMISSION'
    EV_REALIZED = 'REALIZED_PNL'
    EV_FEE = 'FEE'
    EV_ADJUST        = 'ADJUSTMENT'
    EV_FUNDED_PAYOUT = 'FUNDED_PAYOUT'   # debit on funded account when payout is approved (H.2/H.3)
    # MONEY-INTEGRITY-FIX-02 — dedicated event for owner_actions.
    # owner_trading_account_adjustment(), distinct from the generic
    # EV_ADJUST so this specific ledger entry type is unambiguously
    # attributable to an Owner Root manual correction, never confused
    # with any other adjustment source. Exactly 16 chars (max_length=16).
    EV_OWNER_CORRECTION = 'OWNER_CORRECTION'

    EVENT_CHOICES = [
        (EV_DEPOSIT,        EV_DEPOSIT),
        (EV_WITHDRAW,       EV_WITHDRAW),
        (EV_COMMISSION,     EV_COMMISSION),
        (EV_REALIZED,       EV_REALIZED),
        (EV_FEE,            EV_FEE),
        (EV_ADJUST,         EV_ADJUST),
        (EV_FUNDED_PAYOUT,  'Funded Payout'),
        (EV_OWNER_CORRECTION, 'Owner Correction'),
    ]

    account = models.ForeignKey(TradingAccount, on_delete=models.CASCADE, related_name='ledger')
    event_type = models.CharField(max_length=16, choices=EVENT_CHOICES)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    balance_after = models.DecimalField(max_digits=18, decimal_places=2)
    meta = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            # Covering index for daily PnL aggregate (account + event_type + range on created_at)
            models.Index(fields=["account", "event_type", "created_at"], name="ledger_acc_type_ts_idx"),
            # Standalone index for broker-wide date-range scans in exposure_engine
            models.Index(fields=["created_at"], name="ledger_created_at_idx"),
        ]

    def __str__(self):
        return f"[{self.created_at:%Y-%m-%d %H:%M:%S}] {self.account_id} {self.event_type} {self.amount}"


class Trade(models.Model):
    """Ejecuciones (fills)."""
    BUY = 'BUY'
    SELL = 'SELL'
    SIDE_CHOICES = [(BUY, BUY), (SELL, SELL)]

    account = models.ForeignKey(TradingAccount, on_delete=models.CASCADE)
    symbol = models.CharField(max_length=12, default='EUR/USD')
    trade_type = models.CharField(max_length=4, choices=SIDE_CHOICES)
    lot_size = models.DecimalField(max_digits=10, decimal_places=6)

    entry_price = models.DecimalField(max_digits=18, decimal_places=6)
    exit_price = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)

    stop_loss = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    take_profit = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)

    profit_loss = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)

    opened_at = models.DateTimeField(default=timezone.now)
    closed_at = models.DateTimeField(null=True, blank=True)

    # SPREAD-02 — pricing context (simulator/pricing_context.py). open is a
    # verbatim copy of Position.pricing_context taken at close time (never
    # recomputed, so a later BrokerSpreadConfig change can't retroactively
    # alter it); close is captured fresh with the tick used for exit_price.
    # null on both = this Trade was created by a path SPREAD-02 doesn't
    # cover (see docs/PRICING_CONTEXT.md) or is a historical row.
    execution_terms = models.JSONField(null=True, blank=True, editable=False)
    pricing_context_open  = models.JSONField(null=True, blank=True)
    pricing_context_close = models.JSONField(null=True, blank=True)

    # MARGIN-02 — quote-currency -> account-currency PnL conversion audit.
    # Deliberately separate from pricing_context_close: that field is about
    # the FILL (bid/ask, spread, provider) at close time; this one is about
    # how profit_loss (already in account currency) was derived from the
    # instrument's own quote-currency PnL. See simulator/pnl_engine.py.
    # null = pre-MARGIN-02 row, or a path this block doesn't cover.
    pnl_conversion = models.JSONField(null=True, blank=True)

    # BOOK-04c — verbatim copy of Position.routing_decision (the
    # PRINCIPAL decision, never a netting increment), taken at close time
    # while the Position is still locked, before Position.delete() —
    # same pattern as pricing_context_open above. Never recomputed. NULL
    # for every Trade closed before this block existed, and for every
    # close whose Position never had a principal decision (flag was off
    # at open time, or a pre-BOOK-04b Position) — never fabricated
    # retroactively. on_delete=SET_NULL is defensive only: RoutingDecision
    # rows are append-only and nothing in this codebase deletes them in
    # normal operation, unlike RoutingDecision.position (BOOK-04b), whose
    # SET_NULL is operationally required because Position rows themselves
    # ARE deleted on every real close.
    routing_decision = models.ForeignKey(
        "RoutingDecision", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        indexes = [
            models.Index(fields=["account", "closed_at"], name="trade_acc_closed_idx"),
        ]

    def __str__(self):
        return f"{self.trade_type} {self.symbol} — {self.lot_size} lotes"


class BrokerLedger(models.Model):
    """Broker-side ledger. Additive only — records are never modified or deleted.

    Most entry types (COMMISSION, SPREAD, CHALLENGE_FEE, WITHDRAW_FEE) are
    guaranteed non-negative broker revenue. COUNTERPARTY_PNL (BOOK-02) is
    NOT revenue in that sense — it is the broker's directional B-Book
    result for one closed Trade (broker_counterparty_pnl = -Trade.profit_loss),
    and is negative exactly when the trader won. Callers that sum "amount"
    across all revenue_type values to mean "money the broker is guaranteed
    to keep" must exclude COUNTERPARTY_PNL or handle its sign explicitly.
    """

    REV_COMMISSION   = 'COMMISSION'
    REV_PAMM_SUCCESS_FEE = 'PAMM_SUCCESS_FEE'
    REV_SPREAD       = 'SPREAD'
    REV_CHALLENGE_FEE = 'CHALLENGE_FEE'
    REV_WITHDRAW_FEE = 'WITHDRAW_FEE'
    REV_ADJUSTMENT   = 'ADJUSTMENT'
    REV_COUNTERPARTY_PNL = 'COUNTERPARTY_PNL'
    # BROKER-ECONOMICS-04B — the broker's contractual retained share
    # (FundedPayoutRequest.broker_cut) of a COMPLETED funded profit
    # cycle. A separate economic fact from REV_COUNTERPARTY_PNL (which
    # already recorded the full trading result as a directional broker
    # loss) — never a duplicate of it. See funded_economics.py.
    REV_FUNDED_PROFIT_SHARE = 'FUNDED_PROFIT_SHARE'
    # BROKER-ECONOMICS-04C.4 — a NEGATIVE-signed entry (amount <= 0):
    # the broker's real, ACTUAL + FINAL + USD-valued provider/network/
    # payment processing cost, normalized from ProviderCostRecord by
    # provider_cost_economics.py — the ONLY module that may ever create
    # one. Never a duplicate of, or netted against, any REV_* revenue
    # row above — revenue and cost stay separately auditable. See
    # provider_cost_economics.py for the full booking-gate/sign
    # discipline.
    REV_PROVIDER_COST = 'PROVIDER_COST'

    REVENUE_CHOICES = [
        (REV_COMMISSION,    'Commission'),
        (REV_SPREAD,        'Spread'),
        (REV_PAMM_SUCCESS_FEE, 'PAMM performance fee retained by broker'),
        (REV_CHALLENGE_FEE, 'Challenge Fee'),
        (REV_WITHDRAW_FEE,  'Withdrawal Fee'),
        (REV_ADJUSTMENT,    'Adjustment'),
        (REV_COUNTERPARTY_PNL, 'Counterparty PnL (B-Book)'),
        (REV_FUNDED_PROFIT_SHARE, 'Funded Profit Share'),
        (REV_PROVIDER_COST, 'Provider / Network Cost'),
    ]

    # max_length=24 — widened by BROKER-ECONOMICS-04B to fit
    # 'FUNDED_PROFIT_SHARE' (20 chars); was 16, sized exactly for the
    # previous longest value ('COUNTERPARTY_PNL'). Existing rows/values
    # unaffected — a widen-only change.
    revenue_type   = models.CharField(max_length=24, choices=REVENUE_CHOICES, db_index=True)
    amount         = models.DecimalField(max_digits=18, decimal_places=2)
    source_account = models.ForeignKey(
        TradingAccount, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='broker_ledger',
    )
    source_trade   = models.ForeignKey(
        'Trade', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='broker_ledger',
    )
    source_ledger  = models.ForeignKey(
        LedgerEntry, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='broker_ledger',
    )
    # CHALLENGE-REVENUE-WRITER-01 — links a REV_CHALLENGE_FEE row to the
    # ChallengeEnrollment it represents. Null for every other revenue_type
    # and for every row that predates this field. SET_NULL (not CASCADE):
    # a ledger row is an immutable financial fact and must survive the
    # deletion of its source enrollment.
    source_challenge_enrollment = models.ForeignKey(
        'ChallengeEnrollment', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='broker_ledger',
    )
    # WITHDRAWAL-ECONOMICS-01 — links a REV_WITHDRAW_FEE row to the
    # WithdrawalRequest it represents. Same rationale as
    # source_challenge_enrollment above: null for every other
    # revenue_type, SET_NULL so a ledger row survives deletion of its
    # source request.
    source_withdrawal = models.ForeignKey(
        'WithdrawalRequest', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='broker_ledger',
    )
    # BROKER-ECONOMICS-04B — links a REV_FUNDED_PROFIT_SHARE row to the
    # FundedPayoutRequest it represents. Same rationale as
    # source_challenge_enrollment/source_withdrawal above.
    source_funded_payout = models.ForeignKey(
        'FundedPayoutRequest', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='broker_ledger',
    )
    # BROKER-ECONOMICS-04C.4 — links a REV_PROVIDER_COST row to the
    # ProviderCostRecord it represents. Same rationale as
    # source_challenge_enrollment/source_withdrawal/source_funded_payout
    # above. A correction posts a NEW ProviderCostRecord (and therefore a
    # NEW BrokerLedger row pointing at that new record) — the original
    # row/link is never mutated or reused.
    source_provider_cost = models.ForeignKey(
        'ProviderCostRecord', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='broker_ledger',
    )
    symbol         = models.CharField(max_length=12, null=True, blank=True)
    meta           = models.JSONField(default=dict, blank=True)
    created_at     = models.DateTimeField(auto_now_add=True, db_index=True)
    # BROKER-ECONOMICS-05 — Backfill Safety Guard. The economic date this
    # revenue/cost actually belongs to, set explicitly by every writer at
    # creation time (never auto-derived from created_at). NULL means "no
    # economic date decision was ever made for this row" — which the IB
    # sweeps (ib_commission_triggers.py) treat as permanently ineligible,
    # by ordinary SQL NULL-comparison semantics (NULL >= x is never true).
    # This is what lets a future historical-data correction insert a
    # BrokerLedger row without it being silently swept as new IB-eligible
    # revenue: a correction script that does not explicitly set this field
    # produces a row the sweep can never pick up. Existing (pre-05) rows
    # are intentionally NOT backfilled — see BROKER-ECONOMICS-05A preflight,
    # Option B: a decision to leave legacy data untouched rather than
    # write to historical financial records for no safety benefit.
    economic_date  = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            # BOOK-02 — at most one entry of a given revenue_type per source
            # Trade (today only COUNTERPARTY_PNL ever sets source_trade; the
            # compound key leaves room for COMMISSION/SPREAD to also link to
            # source_trade later without colliding with this constraint).
            # Excludes NULL source_trade (unrelated entries, e.g. WITHDRAW_FEE)
            # from the uniqueness check — NULLs are never considered equal.
            models.UniqueConstraint(
                fields=['source_trade', 'revenue_type'],
                condition=models.Q(source_trade__isnull=False),
                name='uniq_brokerledger_source_trade_revenue_type',
            ),
            # CHALLENGE-REVENUE-WRITER-01 — at most one entry of a given
            # revenue_type per source ChallengeEnrollment (today only
            # REV_CHALLENGE_FEE ever sets this field). DB-enforced
            # idempotency floor for the writer: a second attempt to book
            # revenue for the same enrollment always raises IntegrityError,
            # regardless of application-level checks or concurrent races.
            models.UniqueConstraint(
                fields=['source_challenge_enrollment', 'revenue_type'],
                condition=models.Q(source_challenge_enrollment__isnull=False),
                name='uniq_brokerledger_source_challenge_enrollment_revenue_type',
            ),
            # WITHDRAWAL-ECONOMICS-01 — same DB-enforced idempotency floor,
            # same pattern, for the withdrawal fee writer.
            models.UniqueConstraint(
                fields=['source_withdrawal', 'revenue_type'],
                condition=models.Q(source_withdrawal__isnull=False),
                name='uniq_brokerledger_source_withdrawal_revenue_type',
            ),
            # BROKER-ECONOMICS-04B — same DB-enforced idempotency floor,
            # same pattern, for the funded broker-cut writer.
            models.UniqueConstraint(
                fields=['source_funded_payout', 'revenue_type'],
                condition=models.Q(source_funded_payout__isnull=False),
                name='uniq_brokerledger_source_funded_payout_revenue_type',
            ),
            # BROKER-ECONOMICS-04C.4 — same DB-enforced idempotency floor,
            # same pattern, for the provider-cost writer. At most one
            # REV_PROVIDER_COST row can ever exist per ProviderCostRecord
            # — a correction posts against a NEW ProviderCostRecord, so
            # this constraint never blocks a legitimate correction.
            models.UniqueConstraint(
                fields=['source_provider_cost', 'revenue_type'],
                condition=models.Q(source_provider_cost__isnull=False),
                name='uniq_brokerledger_source_provider_cost_revenue_type',
            ),
        ]

    def __str__(self):
        return f"[{self.created_at:%Y-%m-%d %H:%M:%S}] {self.revenue_type} {self.amount}"


class BrokerSpreadConfig(models.Model):
    """Per-symbol broker spread configuration. Controls the price markup seen by clients."""
    symbol      = models.CharField(max_length=12, unique=True, db_index=True)
    spread_pips = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal("1.00"),
        help_text="Additional markup per side in pips (1 pip = spec.pip_size for the symbol).",
    )
    is_dynamic  = models.BooleanField(
        default=False,
        help_text=(
            "SPREAD-05 opt-in: when on, effective spread is computed by the "
            "Dynamic Spread Engine (session/source/staleness/volatility/"
            "liquidity/manual multipliers on top of spread_pips+markup). "
            "When off (default), behavior is identical to SPREAD-04 — this "
            "flag alone controls the dynamic path, no separate flag needed."
        ),
    )
    manual_multiplier = models.DecimalField(
        max_digits=6, decimal_places=3, default=Decimal("1.000"),
        help_text=(
            "Manual override multiplier applied on top of the dynamic chain. "
            "Only has any effect when is_dynamic=True, the value is > 0, and "
            "manual_expires_at (if set) has not passed. 1.000 = no override."
        ),
    )
    manual_reason = models.CharField(
        max_length=200, blank=True, default="",
        help_text="Free-text audit note for why manual_multiplier was set. Never affects pricing.",
    )
    manual_expires_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When set and in the past, manual_multiplier is treated as 1.000 (expired).",
    )
    spread_bounds_enabled = models.BooleanField(
        default=False,
        help_text=(
            "min_spread/max_spread below are IGNORED unless this is on. "
            "Defaults to off so no existing or historical row silently "
            "clamps a symbol's spread — an admin must opt in explicitly."
        ),
    )
    min_spread  = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="Floor in pips. Null = no floor. Applied only when spread_bounds_enabled is on.",
    )
    max_spread  = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="Ceiling in pips. Null = no ceiling. Applied only when spread_bounds_enabled is on.",
    )
    enabled     = models.BooleanField(default=True, db_index=True)
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["symbol"]

    def clean(self):
        super().clean()
        if self.min_spread is not None and self.max_spread is not None and self.min_spread > self.max_spread:
            from django.core.exceptions import ValidationError
            raise ValidationError("min_spread must be <= max_spread.")

    def save(self, *args, **kwargs):
        from market_data.symbol_specs import normalize_symbol
        self.symbol = normalize_symbol(self.symbol)
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.symbol} spread={self.spread_pips}pip enabled={self.enabled}"


class WithdrawalFeeConfig(models.Model):
    """
    WITHDRAWAL-ECONOMICS-01 — the single, Owner-controlled source for the
    commercial withdrawal fee percentage. Singleton by construction: pk
    is always 1 (save() forces it), so there is exactly one row, ever,
    editable in place via the admin — never a second row, never deleted.

    Read only at WithdrawalRequest creation time (get_current()) to
    resolve the CURRENT percentage, which is then snapshotted onto that
    WithdrawalRequest (fee_rate/fee_amount/net_amount) and never
    consulted again for that request — changing percent here has zero
    retroactive effect on any already-created WithdrawalRequest.

    enabled=False means the fee is off: new withdrawals snapshot
    fee_rate=0.00 explicitly (never "no snapshot" — an explicit
    zero-rate decision is a real fact, distinct from a legacy row that
    predates this feature entirely and has fee_rate=None).
    """
    percent    = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("1.50"),
        help_text="Commercial withdrawal fee, as a percentage of the gross withdrawal amount (e.g. 1.50 = 1.5%).",
    )
    enabled    = models.BooleanField(
        default=True,
        help_text="When off, new withdrawals snapshot a 0.00% fee — the fee is not charged.",
    )
    reason     = models.TextField(
        blank=True, default="",
        help_text="Why this value was set — required by the admin form on every save, free-text audit note.",
    )
    updated_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="withdrawal_fee_config_changes",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Withdrawal Fee Config"
        verbose_name_plural = "Withdrawal Fee Config"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("WithdrawalFeeConfig is a singleton and cannot be deleted.")

    @classmethod
    def get_current(cls) -> "WithdrawalFeeConfig":
        obj, _ = cls.objects.get_or_create(pk=1, defaults={"percent": Decimal("1.50"), "enabled": True})
        return obj

    def __str__(self):
        return f"Withdrawal fee: {self.percent}% ({'enabled' if self.enabled else 'disabled'})"


class Deposit(models.Model):
    STATUS_PENDING = 'pending'
    STATUS_WAITING = 'waiting'
    STATUS_CONFIRMING = 'confirming'
    STATUS_CONFIRMED = 'confirmed'
    STATUS_SENDING = 'sending'
    STATUS_PARTIALLY_PAID = 'partially_paid'
    STATUS_FINISHED = 'finished'
    STATUS_FAILED = 'failed'
    STATUS_REFUNDED = 'refunded'
    STATUS_EXPIRED = 'expired'

    CREDITED_STATUSES = {STATUS_FINISHED, STATUS_CONFIRMED}

    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pendiente'),
        (STATUS_WAITING, 'Esperando pago'),
        (STATUS_CONFIRMING, 'Confirmando'),
        (STATUS_CONFIRMED, 'Confirmado'),
        (STATUS_SENDING, 'Enviando'),
        (STATUS_PARTIALLY_PAID, 'Pago parcial'),
        (STATUS_FINISHED, 'Completado'),
        (STATUS_FAILED, 'Fallido'),
        (STATUS_REFUNDED, 'Reembolsado'),
        (STATUS_EXPIRED, 'Expirado'),
    ]

    from .currencies import CRYPTO_CHOICES  # single source of truth in currencies.py

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='deposits')
    amount_usd = models.DecimalField(max_digits=12, decimal_places=2)
    crypto_currency = models.CharField(max_length=20, choices=CRYPTO_CHOICES)
    nowpayments_payment_id = models.CharField(max_length=64, null=True, blank=True, db_index=True)
    nowpayments_invoice_url = models.URLField(max_length=512, null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    # Payment details returned by NowPayments on creation
    pay_address  = models.CharField(max_length=128, null=True, blank=True)
    pay_amount   = models.DecimalField(max_digits=24, decimal_places=10, null=True, blank=True)
    expires_at   = models.DateTimeField(null=True, blank=True)

    # Idempotency gate — set to True atomically with the wallet credit.
    # Once True, NO subsequent callback, retry, or replay can credit funds again.
    # Only an admin correction can reset this (with a corresponding reversal ledger entry).
    credited              = models.BooleanField(default=False, db_index=True)
    credited_at           = models.DateTimeField(null=True, blank=True)
    confirmed_amount_usd  = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

    # Set when the Deposit is for purchasing a ChallengeProduct (not a wallet top-up).
    # Null = regular wallet deposit; non-null = challenge purchase.
    # The callback bifurcates on this field: wallet credit vs enrollment creation.
    challenge_product = models.ForeignKey(
        'ChallengeProduct',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='deposits',
    )

    # AUDIT-02 — institutional correlation id. Generated once at creation
    # (default=uuid.uuid4), never derived from this row's own pk, so every
    # BrokerAuditEvent produced across this deposit's lifecycle (created,
    # IPN callback, credited) can be found with one value even though they
    # span separate HTTP requests. NULL on rows created before AUDIT-02 —
    # deliberately not backfilled; there is no trail to reconstruct for them.
    correlation_id = models.UUIDField(
        null=True, blank=True, default=uuid.uuid4, editable=False, db_index=True,
    )

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.username} — ${self.amount_usd} {self.crypto_currency} [{self.status}]"


class WithdrawalRequest(models.Model):
    """
    User-initiated crypto withdrawal.

    Lifecycle:
      pending    — created; wallet already debited (funds reserved)
      approved   — admin approved, NP payout submitted
      processing — NP confirms the batch is in flight
      completed  — NP payout finished; crypto delivered to user
      rejected   — admin rejected; wallet refunded via TX_CORRECTION
      failed     — NP payout failed; wallet refunded automatically

    The wallet debit happens ATOMICALLY with the creation of this row.
    Rejection / failure credits back via credit_wallet(TX_CORRECTION).
    """

    STATUS_PENDING    = "pending"
    STATUS_APPROVED   = "approved"
    STATUS_REJECTED   = "rejected"
    STATUS_PROCESSING = "processing"
    STATUS_COMPLETED  = "completed"
    STATUS_FAILED     = "failed"

    STATUS_CHOICES = [
        (STATUS_PENDING,    "Pending"),
        (STATUS_APPROVED,   "Approved"),
        (STATUS_REJECTED,   "Rejected"),
        (STATUS_PROCESSING, "Processing"),
        (STATUS_COMPLETED,  "Completed"),
        (STATUS_FAILED,     "Failed"),
    ]

    from .currencies import WITHDRAWAL_CHOICES

    user            = models.ForeignKey(User, on_delete=models.CASCADE, related_name="withdrawals")
    amount_usd      = models.DecimalField(max_digits=12, decimal_places=2)
    crypto_currency = models.CharField(max_length=20, choices=WITHDRAWAL_CHOICES)
    wallet_address  = models.CharField(max_length=200)
    status          = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)

    # WITHDRAWAL-ECONOMICS-01 — commercial fee snapshot, resolved once
    # from WithdrawalFeeConfig at creation time (_finalize(), same
    # atomic block as the gross debit) and NEVER recomputed afterward —
    # same discipline as IBCommissionObligation.calculated_amount. All
    # three are NULL for every row created before this field existed
    # (legacy rows): null == "no fee policy was ever evaluated for this
    # withdrawal", never reinterpreted as "0% was charged". amount_usd
    # keeps its original meaning — the GROSS amount debited from the
    # Wallet — unchanged by this block (MODEL A). net_amount is what
    # actually gets converted to crypto and sent to the client;
    # fee_amount is what the broker keeps.
    fee_rate    = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    fee_amount  = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    net_amount  = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    # NowPayments payout references
    np_batch_id      = models.CharField(max_length=100, blank=True, default="", db_index=True)
    np_payout_id     = models.CharField(max_length=100, blank=True, default="", db_index=True)
    np_payout_status = models.CharField(max_length=40,  blank=True, default="")
    crypto_amount    = models.DecimalField(max_digits=24, decimal_places=10, null=True, blank=True)

    # Admin review
    admin_note  = models.TextField(blank=True, default="")
    reviewed_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="reviewed_withdrawals",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    # Wallet ledger reference (the TX_WITHDRAW row created at request time)
    debit_tx = models.OneToOneField(
        "WalletTransaction", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="withdrawal_request",
    )

    # WITHDRAWAL-SECURITY-EXTENSION-01 — the challenge whose congealed
    # payload produced this WithdrawalRequest (audit trail only; the
    # amount/asset/network/address written above are already final).
    otp_challenge = models.OneToOneField(
        "WithdrawalEmailOTPChallenge", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="withdrawal_request",
    )

    # WITHDRAWAL-SECURITY-EXTENSION-01 — dual approval. required_approvals is
    # computed once at creation time from the final amount_usd (>1000 -> 2,
    # <=1000 -> 1) and never recomputed. reviewed_by/reviewed_at above are
    # UNCHANGED — still written by payout_orchestrator.submit_withdrawal_to_provider()
    # and mean "the approver who triggered submission" (== second_approved_by
    # when required_approvals==2, == first_approved_by when ==1).
    required_approvals = models.PositiveSmallIntegerField(default=1)
    first_approved_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="withdrawals_first_approved",
    )
    first_approved_at = models.DateTimeField(null=True, blank=True)
    second_approved_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="withdrawals_second_approved",
    )
    second_approved_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "status"], name="wr_user_status_idx"),
            models.Index(fields=["created_at"],     name="wr_created_at_idx"),
        ]

    def __str__(self):
        return f"Withdrawal #{self.id} {self.user} ${self.amount_usd} {self.crypto_currency} [{self.status}]"


class Purchase(models.Model):
    """
    Código de compra del challenge para validar acceso/creación de cuenta.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    code = models.CharField(max_length=64, unique=True)
    tier = models.CharField(
        max_length=4,
        choices=TradingAccount.ACCOUNT_TIERS,
        help_text="El plan que el usuario compró"
    )
    used = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        estado = "usado" if self.used else "nuevo"
        return f"{self.user} – {self.code} ({estado})"


# ─────────────────────────────────────────────
# Product catalog (Phase 4B)
# ─────────────────────────────────────────────

class AccountProduct(models.Model):
    """
    Catalog entry for standard (non-challenge) trading accounts.
    Completely separate from ChallengeProduct — challenges are NOT sold via this model.
    Created by admin; referenced when opening DEMO/RETAIL/ECN/STANDARD/CRYPTO accounts.

    family:       user-facing grouping — DEMO or REAL.
    product_type: internal TradingAccount.account_type to create (DEMO/RETAIL/ECN/STANDARD/CRYPTO).
    code:         unique slug used by the creation flow and seed command.
    """
    TYPE_DEMO     = 'DEMO'
    TYPE_RETAIL   = 'RETAIL'
    TYPE_ECN      = 'ECN'
    TYPE_STANDARD = 'STANDARD'
    TYPE_CRYPTO   = 'CRYPTO'

    PRODUCT_TYPES = [
        (TYPE_DEMO,     'Demo'),
        (TYPE_RETAIL,   'Retail / USDT'),
        (TYPE_ECN,      'ECN'),
        (TYPE_STANDARD, 'Standard'),
        (TYPE_CRYPTO,   'Crypto'),
    ]

    FAMILY_DEMO = 'DEMO'
    FAMILY_REAL = 'REAL'
    FAMILY_CHOICES = [
        (FAMILY_DEMO, 'Demo'),
        (FAMILY_REAL, 'Real'),
    ]

    # ── Identity ───────────────────────────────────────────────────────────────
    name           = models.CharField(max_length=64)
    code           = models.CharField(max_length=32, unique=True, null=True, blank=True, db_index=True)
    product_type   = models.CharField(max_length=12, choices=PRODUCT_TYPES)
    family         = models.CharField(max_length=4, choices=FAMILY_CHOICES, default=FAMILY_REAL)
    platform_label = models.CharField(max_length=64, default='Money Broker')
    description    = models.TextField(blank=True)

    # ── Economics ──────────────────────────────────────────────────────────────
    min_deposit          = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('100.00'))
    default_balance      = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    max_leverage         = models.PositiveIntegerField(default=100)
    typical_spread_pips  = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.00'))
    commission_per_lot   = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('0.00'))
    commission_pct       = models.DecimalField(max_digits=5, decimal_places=4, default=Decimal('0.0000'))
    spread_markup        = models.DecimalField(max_digits=5, decimal_places=4, default=Decimal('0.0000'))

    # ── Risk parameters (Phase 6B) ─────────────────────────────────────────────
    allowed_symbols   = models.JSONField(null=True, blank=True)
    max_lot_size      = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    margin_call_level = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('100.00'))
    # FIX-03 — Money Broker V1 policy default is 100/70 (was 100/50).
    # Only governs an AccountProduct created WITHOUT an explicit value
    # from here on — never retroactive: existing AccountProduct rows
    # keep whatever value they already have, and every already-created
    # TradingAccount is fully insulated by its own frozen
    # stopout_level_snapshot regardless of this default (see
    # migrations/0036_product_runtime_rules.py, left untouched — its own
    # default=Decimal('50.00') is historically accurate and must not be
    # edited).
    stopout_level     = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('70.00'))

    # O.6c-1e — configurable margin-concentration policy. Defaults match the
    # values every account has used implicitly since Phase 6B.1
    # (simulator/consumers.py's _DEFAULT_MAX_MARGIN_PER_TRADE_PCT/
    # _DEFAULT_MAX_TOTAL_MARGIN_PCT) — creating/migrating a product with no
    # explicit override reproduces today's behavior exactly. See clean()
    # below for the one mathematical (not commercial) constraint enforced.
    max_margin_per_trade_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('10.00'))
    max_total_margin_pct     = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('50.00'))

    # ── Display ────────────────────────────────────────────────────────────────
    # O.6c-1g — blank=True fixes a latent Django Admin bug present since
    # this field's original creation (migration 0032): forms.Field's own
    # empty_values = (None, '', [], (), {}) treats an empty dict as
    # "nothing entered", so blank=False made Django Admin reject the
    # field's own legitimate default ({}) as "This field is required"
    # every time an existing AccountProduct was re-saved unchanged, or a
    # new one created without touching Features. null stays False and
    # default=dict is untouched — this only relaxes the FORM-level
    # requirement, never the DB column or programmatic creation (which
    # never went through this form validation path in the first place).
    features    = models.JSONField(default=dict, blank=True)
    is_popular  = models.BooleanField(default=False)
    sort_order  = models.PositiveIntegerField(default=0)
    is_active   = models.BooleanField(default=True)
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['family', 'sort_order', 'name']
        verbose_name = "Account Product"

    def __str__(self):
        return f"{self.name} ({self.product_type})"

    def clean(self):
        """O.6c-1e — purely mathematical sanity checks, never a commercial
        policy choice: no specific percentage is favored or forbidden here,
        only internally-contradictory/degenerate configurations. A single
        trade's margin is necessarily a subset of total margin used, so its
        cap cannot legitimately exceed the total cap it draws from; a
        zero-or-negative cap would make the account unable to trade at all,
        which is never a valid state to save silently. No upper bound
        (e.g. <=100%) is enforced — whether percentages above 100 are ever
        legitimate is a business decision this audit does not resolve, so
        none is assumed."""
        super().clean()
        errors = {}
        if self.product_type == self.TYPE_DEMO:
            if self.max_leverage is not None and self.max_leverage < 1:
                errors["max_leverage"] = "El apalancamiento debe ser positivo."
            if self.margin_call_level is not None and self.margin_call_level <= 0:
                errors["margin_call_level"] = "El aviso de margen debe ser positivo."
            if self.stopout_level is not None and (
                self.stopout_level <= 0 or
                (self.margin_call_level is not None and self.stopout_level >= self.margin_call_level)
            ):
                errors["stopout_level"] = "El cierre debe ser positivo e inferior al aviso de margen."
        if self.max_margin_per_trade_pct is not None and self.max_margin_per_trade_pct <= 0:
            errors["max_margin_per_trade_pct"] = "Debe ser mayor a 0."
        if self.max_total_margin_pct is not None and self.max_total_margin_pct <= 0:
            errors["max_total_margin_pct"] = "Debe ser mayor a 0."
        if (
            self.max_margin_per_trade_pct is not None
            and self.max_total_margin_pct is not None
            and self.max_margin_per_trade_pct > self.max_total_margin_pct
        ):
            errors["max_margin_per_trade_pct"] = (
                "No puede ser mayor que max_total_margin_pct — el margen de una "
                "sola operación es parte del margen total, nunca puede excederlo."
            )
        if errors:
            from django.core.exceptions import ValidationError
            raise ValidationError(errors)


class ChallengeProduct(models.Model):
    """
    Catalog entry for prop-firm challenge programs (2-phase evaluation).
    Completely separate from AccountProduct — challenges have their own purchase flow.
    Challenges are NOT created from the normal New Account modal.

    Tiers here are independent of TradingAccount.ACCOUNT_TIERS so that 25K can exist
    without migrating TradingAccount.
    """
    TIER_10K  = '10K'
    TIER_25K  = '25K'
    TIER_50K  = '50K'
    TIER_100K = '100K'

    TIERS = [
        (TIER_10K,  '$10,000'),
        (TIER_25K,  '$25,000'),
        (TIER_50K,  '$50,000'),
        (TIER_100K, '$100,000'),
    ]

    name          = models.CharField(max_length=64)
    # Stable slug used by external sales platforms to reference this product.
    # e.g. "challenge_100k", "challenge_10k_v2". Null = not sold externally.
    external_code = models.CharField(max_length=64, unique=True, null=True, blank=True, db_index=True)
    tier         = models.CharField(max_length=6, choices=TIERS)
    price_usd    = models.DecimalField(max_digits=10, decimal_places=2)
    account_size = models.DecimalField(max_digits=12, decimal_places=2)  # virtual capital assigned

    # Phase 1 evaluation rules
    p1_profit_target_pct  = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('8.00'))
    p1_max_drawdown_pct   = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('10.00'))
    p1_max_daily_loss_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('5.00'))
    p1_min_trading_days   = models.PositiveIntegerField(default=5)
    p1_max_duration_days  = models.PositiveIntegerField(default=30)

    # Phase 2 evaluation rules
    p2_profit_target_pct  = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('5.00'))
    p2_max_drawdown_pct   = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('10.00'))
    p2_max_daily_loss_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('5.00'))
    p2_min_trading_days   = models.PositiveIntegerField(default=5)
    p2_max_duration_days  = models.PositiveIntegerField(default=60)

    # Funded account terms (copied to FundedConfig at promotion time)
    profit_split_pct   = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('80.00'))
    max_lot_size       = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('5.00'))
    max_open_positions = models.PositiveIntegerField(default=30)

    # ── Commercial pricing policy (SPREAD-04) ───────────────────────────────
    # Applies to every TradingAccount created from this product (Phase 1,
    # Phase 2, and the eventual Funded account) — see
    # simulator/commercial_pricing.py. min/max_spread_pips are an OPTIONAL
    # per-product override of BrokerSpreadConfig's per-symbol floor/ceiling;
    # null = no override, use the symbol's own BrokerSpreadConfig row.
    spread_markup_pips = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.00'))
    commission_per_lot = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('0.00'))
    commission_pct     = models.DecimalField(max_digits=5, decimal_places=4, default=Decimal('0.0000'))
    min_spread_pips    = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    max_spread_pips    = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)

    is_active  = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['tier', 'price_usd']
        verbose_name = "Challenge Product"

    def __str__(self):
        return f"{self.name} ({self.tier}) — ${self.price_usd}"

    def p1_profit_target_amount(self) -> Decimal:
        """Absolute profit target in USD for Phase 1."""
        return (self.account_size * self.p1_profit_target_pct / Decimal('100')).quantize(Decimal('0.01'))

    def p2_profit_target_amount(self) -> Decimal:
        """Absolute profit target in USD for Phase 2."""
        return (self.account_size * self.p2_profit_target_pct / Decimal('100')).quantize(Decimal('0.01'))


class ChallengeEnrollment(models.Model):
    """
    Connects a verified payment (Deposit) to the sequence of TradingAccounts
    created across Phase 1 → Phase 2 → Funded.

    One enrollment per paid challenge. Each phase creates a new TradingAccount
    (account_type='CHALLENGE' for phases, 'FUNDED' for funded stage); the
    previous phase account is marked Completado when the next phase starts.

    deposit=None is allowed for admin-issued enrollments (no payment required).
    The UniqueConstraint on deposit prevents double-enrollment from the same payment.
    """
    ST_PHASE_1   = 'PHASE_1'
    ST_PHASE_2   = 'PHASE_2'
    ST_FUNDED    = 'FUNDED'
    ST_FAILED    = 'FAILED'
    ST_WITHDRAWN = 'WITHDRAWN'

    STATUS_CHOICES = [
        (ST_PHASE_1,   'Phase 1 — Active'),
        (ST_PHASE_2,   'Phase 2 — Active'),
        (ST_FUNDED,    'Funded'),
        (ST_FAILED,    'Failed'),
        (ST_WITHDRAWN, 'Withdrawn'),
    ]

    FAILED_AT_PHASE_1 = 'PHASE_1'
    FAILED_AT_PHASE_2 = 'PHASE_2'

    # BBOOK-CLOSE-01 FASE B.1 — explicit provenance. Before this field,
    # deposit=None was the ONLY signal for two structurally different
    # cases (a genuine wallet purchase vs. an administrative grant), which
    # is exactly why uniq_active_enrollment_per_user_product (below) could
    # not distinguish "must be exclusive" from "may deliberately coexist"
    # without this field. One value per real creator in the codebase —
    # see the FASE B.1-A audit for the full creator map.
    SRC_DEPOSIT     = 'DEPOSIT'
    SRC_WALLET      = 'WALLET'
    SRC_EXTERNAL    = 'EXTERNAL'
    SRC_ADMIN_GRANT = 'ADMIN_GRANT'
    SOURCE_CHOICES = [
        (SRC_DEPOSIT,     'NowPayments / Deposit'),
        (SRC_WALLET,      'Internal Wallet'),
        (SRC_EXTERNAL,    'External Platform'),
        (SRC_ADMIN_GRANT, 'Admin Grant'),
    ]

    user    = models.ForeignKey(User, on_delete=models.CASCADE, related_name='challenge_enrollments')
    product = models.ForeignKey(ChallengeProduct, on_delete=models.PROTECT, related_name='enrollments')
    deposit = models.ForeignKey(
        'Deposit', on_delete=models.PROTECT,
        null=True, blank=True, related_name='challenge_enrollments',
    )

    # One TradingAccount per phase — null until that phase is reached
    phase1_account = models.OneToOneField(
        TradingAccount, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='enrollment_phase1',
    )
    phase2_account = models.OneToOneField(
        TradingAccount, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='enrollment_phase2',
    )
    funded_account = models.OneToOneField(
        TradingAccount, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='enrollment_funded',
    )

    status          = models.CharField(max_length=12, choices=STATUS_CHOICES, default=ST_PHASE_1)
    failed_at_phase = models.CharField(max_length=8, null=True, blank=True)
    failure_reason  = models.CharField(max_length=256, null=True, blank=True)

    # BBOOK-CLOSE-01 FASE B.1 — default=SRC_ADMIN_GRANT is deliberate: it
    # is the exact, correct value for the one creator that is NOT updated
    # to pass this field explicitly — the plain Django admin "Add" form
    # (ChallengeEnrollmentAdmin has no custom save_model()). Every other
    # creator (_fulfill_challenge_purchase, challenge_wallet_purchase_view,
    # external_challenge_activate) sets this explicitly at creation time.
    enrollment_source = models.CharField(
        max_length=16, choices=SOURCE_CHOICES, default=SRC_ADMIN_GRANT,
    )

    # External webhook idempotency — set when enrollment originates from an external platform.
    # event_id: unique per webhook delivery (use for strict dedup).
    # external_payment_id: payment reference from the external platform.
    external_event_id   = models.CharField(max_length=128, unique=True, null=True, blank=True, db_index=True)
    external_payment_id = models.CharField(max_length=128, null=True, blank=True, db_index=True)

    enrolled_at      = models.DateTimeField(auto_now_add=True)
    phase1_passed_at = models.DateTimeField(null=True, blank=True)
    phase2_passed_at = models.DateTimeField(null=True, blank=True)
    funded_at        = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-enrolled_at']
        indexes = [
            models.Index(fields=['user', 'status'], name='enrollment_user_status_idx'),
        ]
        constraints = [
            # One enrollment per paid deposit; multiple admin-issued (deposit=None) are allowed.
            models.UniqueConstraint(
                fields=['deposit'],
                condition=models.Q(deposit__isnull=False),
                name='unique_enrollment_per_deposit',
            ),
            # BBOOK-CLOSE-01 — at most one ACTIVE, PURCHASED enrollment per
            # (user, product). Closes the Path B wallet-purchase concurrency
            # race: the wallet flow's own select_for_update().exists() check
            # locks nothing when zero rows match (there is nothing to lock),
            # so two concurrent requests could both pass it and each create
            # their own enrollment. This constraint is the authoritative,
            # DB-enforced backstop — enforced identically by SQLite and
            # PostgreSQL (unlike select_for_update(), which SQLite silently
            # no-ops), mirroring unique_enrollment_per_deposit's own proven
            # role for Path A. ACTIVE = the same three statuses
            # challenge_wallet_purchase_view's own idempotency check already
            # treats as active — not invented here. ST_FAILED/ST_WITHDRAWN
            # are terminal and deliberately excluded: a user may re-purchase
            # the same product after failing or withdrawing an earlier
            # attempt. Values are the literal strings of
            # ST_PHASE_1/ST_PHASE_2/ST_FUNDED defined above in this same
            # class — a nested Meta class body cannot reference sibling
            # class-body names directly (Python class bodies are not
            # closures), so the values are spelled out here verbatim rather
            # than via the constants themselves.
            #
            # BBOOK-CLOSE-01 FASE B.1 — PURCHASED excludes
            # enrollment_source='ADMIN_GRANT' by deliberate Owner decision:
            # an admin may knowingly grant a user a second active attempt at
            # the same product (proven historical capability — see
            # test_multiple_admin_enrollments_without_deposit_allowed /
            # test_activate_multiple_enrollments). Every real purchase path
            # (DEPOSIT/WALLET/EXTERNAL) remains fully protected — the
            # exclusion clause never matches any of them. Same literal-value
            # spelling rule applies to 'ADMIN_GRANT' as to the status values
            # above.
            models.UniqueConstraint(
                fields=['user', 'product'],
                condition=(
                    models.Q(status__in=['PHASE_1', 'PHASE_2', 'FUNDED'])
                    & ~models.Q(enrollment_source='ADMIN_GRANT')
                ),
                name='uniq_active_enrollment_per_user_product',
            ),
        ]
        verbose_name = "Challenge Enrollment"

    def __str__(self):
        return f"Enrollment #{self.pk} {self.user} {self.product.tier} [{self.status}]"

    @property
    def active_account(self):
        """Returns the TradingAccount currently active in this enrollment."""
        if self.status == self.ST_PHASE_1:
            return self.phase1_account
        if self.status == self.ST_PHASE_2:
            return self.phase2_account
        if self.status == self.ST_FUNDED:
            return self.funded_account
        return None


class FundedConfig(models.Model):
    """
    Payout rules and classification for the funded account produced after passing Phase 2.

    FUNDED_SIM:      virtual capital — simulated payouts, internal simulation only.
    FUNDED_INTERNAL: firm allocates internal capital; real payout process begins.

    All monetary terms are copied from ChallengeProduct at promotion time so that
    future product changes never retroactively affect existing funded traders.
    """
    FUNDED_SIM      = 'FUNDED_SIM'
    FUNDED_INTERNAL = 'FUNDED_INTERNAL'

    FUNDED_TYPES = [
        (FUNDED_SIM,      'Simulation Funded — virtual capital'),
        (FUNDED_INTERNAL, 'Internal Funded — firm capital assigned'),
    ]

    enrollment  = models.OneToOneField(
        ChallengeEnrollment, on_delete=models.CASCADE, related_name='funded_config',
    )
    funded_type = models.CharField(max_length=16, choices=FUNDED_TYPES, default=FUNDED_SIM)

    # Snapshot of product terms at the moment of funding — immutable after creation
    profit_split_pct         = models.DecimalField(max_digits=5,  decimal_places=2)
    min_payout_usd           = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('50.00'))
    min_trading_days         = models.PositiveIntegerField(default=5)
    payout_cycle_days        = models.PositiveIntegerField(default=14)
    max_monthly_drawdown_pct = models.DecimalField(max_digits=5,  decimal_places=2, default=Decimal('5.00'))

    is_active  = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Funded Account Config"

    def __str__(self):
        return f"FundedConfig #{self.enrollment_id} {self.funded_type} split={self.profit_split_pct}%"


# ─────────────────────────────────────────────
# Wallet ledger models
# ─────────────────────────────────────────────

class InternalTransfer(models.Model):
    """
    Records every movement of funds between a Wallet and a TradingAccount.

    Lifecycle:
      PENDING    — created, locks have not been applied yet
      PROCESSING — atomic section started (select_for_update held)
      COMPLETED  — both wallet debit/credit and account credit/debit committed
      FAILED     — atomic section failed; balances untouched
      REVERSED   — a COMPLETED transfer was administratively reversed

    The matching WalletTransaction row(s) reference this record via FK.
    """
    DIR_TO_ACCOUNT = "WALLET_TO_ACCOUNT"
    DIR_TO_WALLET  = "ACCOUNT_TO_WALLET"
    DIRECTION_CHOICES = [
        (DIR_TO_ACCOUNT, "Wallet → Trading Account"),
        (DIR_TO_WALLET,  "Trading Account → Wallet"),
    ]

    ST_PENDING    = "PENDING"
    ST_PROCESSING = "PROCESSING"
    ST_COMPLETED  = "COMPLETED"
    ST_FAILED     = "FAILED"
    ST_REVERSED   = "REVERSED"
    STATUS_CHOICES = [
        (ST_PENDING,    "Pending"),
        (ST_PROCESSING, "Processing"),
        (ST_COMPLETED,  "Completed"),
        (ST_FAILED,     "Failed"),
        (ST_REVERSED,   "Reversed"),
    ]

    wallet          = models.ForeignKey(Wallet, on_delete=models.PROTECT, related_name="transfers")
    trading_account = models.ForeignKey(TradingAccount, on_delete=models.PROTECT, related_name="wallet_transfers")
    direction       = models.CharField(max_length=20, choices=DIRECTION_CHOICES)
    amount          = models.DecimalField(max_digits=18, decimal_places=2)
    status          = models.CharField(max_length=12, choices=STATUS_CHOICES, default=ST_PENDING)
    note            = models.TextField(null=True, blank=True)
    initiated_by    = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="initiated_transfers"
    )
    failure_reason  = models.CharField(max_length=256, null=True, blank=True)
    created_at      = models.DateTimeField(auto_now_add=True)
    updated_at      = models.DateTimeField(auto_now=True)
    completed_at    = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["wallet", "status"],          name="itx_wallet_status_idx"),
            models.Index(fields=["trading_account", "status"], name="itx_acc_status_idx"),
            models.Index(fields=["created_at"],                name="itx_created_at_idx"),
        ]

    def __str__(self):
        return f"InternalTransfer #{self.id} {self.direction} ${self.amount} [{self.status}]"


class WalletTransaction(models.Model):
    """
    Append-only ledger for Wallet.available_balance.

    INVARIANT (verified by reconcile_wallet()):
        SUM(WalletTransaction.amount WHERE wallet=W) == W.available_balance

    amount sign convention:
        positive (+) = credit  (DEPOSIT, TRANSFER_IN, BONUS, REBATE, CORRECTION+)
        negative (-) = debit   (WITHDRAW, TRANSFER_OUT, COMMISSION, CORRECTION-)

    NEVER modify Wallet.available_balance directly.
    ALWAYS go through wallet_ledger.credit_wallet() or wallet_ledger.debit_wallet().
    """
    TX_DEPOSIT      = "DEPOSIT"       # + depósito crypto confirmado
    TX_WITHDRAW     = "WITHDRAW"      # - retiro al usuario
    TX_TRANSFER_OUT = "TRANSFER_OUT"  # - wallet → trading account
    TX_TRANSFER_IN  = "TRANSFER_IN"   # + trading account → wallet
    TX_BONUS        = "BONUS"         # + bono promocional
    TX_REBATE       = "REBATE"        # + rebate / cashback
    TX_COMMISSION   = "COMMISSION"    # - comisión de plataforma
    TX_CORRECTION    = "CORRECTION"     # ± corrección admin (firmada)
    TX_FUNDED_PAYOUT = "FUNDED_PAYOUT" # + crédito a wallet por payout fondeado (H.2 FUNDED_SIM)

    TX_CHOICES = [
        (TX_DEPOSIT,       "Deposit"),
        (TX_WITHDRAW,      "Withdraw"),
        (TX_TRANSFER_OUT,  "Transfer Out (→ Account)"),
        (TX_TRANSFER_IN,   "Transfer In (← Account)"),
        (TX_BONUS,         "Bonus"),
        (TX_REBATE,        "Rebate"),
        (TX_COMMISSION,    "Commission"),
        (TX_CORRECTION,    "Correction"),
        (TX_FUNDED_PAYOUT, "Funded Payout (← Funded Account)"),
    ]

    wallet            = models.ForeignKey(Wallet, on_delete=models.PROTECT, related_name="transactions")
    tx_type           = models.CharField(max_length=20, choices=TX_CHOICES)
    amount            = models.DecimalField(max_digits=18, decimal_places=2)   # signed
    balance_after     = models.DecimalField(max_digits=18, decimal_places=2)   # snapshot post-tx

    # At most one reference is set per transaction
    deposit           = models.ForeignKey(
        Deposit, null=True, blank=True, on_delete=models.SET_NULL, related_name="wallet_txs"
    )
    internal_transfer = models.ForeignKey(
        InternalTransfer, null=True, blank=True, on_delete=models.SET_NULL, related_name="wallet_txs"
    )

    initiated_by      = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="wallet_transactions"
    )
    note              = models.TextField(null=True, blank=True)
    created_at        = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["wallet", "created_at"], name="wtx_wallet_ts_idx"),
            models.Index(fields=["tx_type", "created_at"], name="wtx_type_ts_idx"),
        ]

    def __str__(self):
        sign = "+" if self.amount >= 0 else ""
        return f"WalletTx #{self.id} {self.tx_type} {sign}{self.amount} → bal={self.balance_after}"


# ─────────────────────────────────────────────
# Treasury Private Operations — O.2g-1
#
# Infrastructure-only block. This model is the central request/approval
# entity for the six movement operations approved in the frozen O.2g
# architecture (Credit Funds, Debit Funds, Refund, Bonus Credit,
# IB Commission, Manual Adjustment). Treasury Hold is deliberately NOT
# covered here — per the frozen design it is a structurally distinct
# entity (no WalletTransaction, its own ACTIVE/RELEASED/EXPIRED
# lifecycle) and gets its own model when Hold itself is authorized.
#
# No approval, rejection or execution logic lives here or anywhere yet —
# this migration only creates schema. Meta.permissions declares
# can_review_treasury_request / can_execute_treasury_request; Django's
# own post_migrate signal (django.contrib.auth) materializes them into
# auth_permission automatically — no data migration needed for that.
# Group creation/assignment is explicitly out of scope for this block.
#
# State machine (frozen, O.2g-1 architecture review):
#   PENDING    -> APPROVED | REJECTED | CANCELLED
#   APPROVED   -> EXECUTING
#   EXECUTING  -> EXECUTED | FAILED
#   REJECTED / EXECUTED / FAILED / CANCELLED are terminal.
# No code enforces these transitions yet (no approve/reject/execute
# service exists) — the state machine is schema-frozen so a future block
# implements it exactly as designed, not improvised at that time.
# ─────────────────────────────────────────────

class TreasuryOperationRequest(models.Model):
    """
    Central request/approval record for Treasury Private Operations.

    Every field beyond the operation-type-agnostic core (operation_type,
    wallet, amount, currency, status, actors/timestamps) is intentionally
    generic and optional at the schema level — reason/reference/category/
    comment/evidence/metadata apply differently per operation_type (e.g.
    reference+category are mandatory only for MANUAL_CREDIT/MANUAL_DEBIT), and
    that per-type requirement is enforced by the service layer that a
    future block adds, never by this schema. Same discipline already
    used by WalletTransaction.deposit/internal_transfer ("at most one
    reference is set per transaction").
    """
    OP_CREDIT_FUNDS       = "CREDIT_FUNDS"
    OP_DEBIT_FUNDS        = "DEBIT_FUNDS"
    OP_REFUND             = "REFUND"
    OP_BONUS_CREDIT       = "BONUS_CREDIT"
    OP_IB_COMMISSION      = "IB_COMMISSION"
    # O.3c-0a — MANUAL_ADJUSTMENT (single, direction-less type) was
    # replaced by two explicit types before any execution engine could
    # be built against it. The schema has no field to disambiguate
    # credit vs debit for a single "Manual Adjustment" type (amount is
    # always positive, CheckConstraint amount__gt=0) — same problem
    # CREDIT_FUNDS/DEBIT_FUNDS already solved by being two types
    # instead of one. Frozen decision (O.3c-0 architecture review): no
    # `direction` field, no inference from `category` — the type itself
    # is the direction, mirroring WalletTransaction's own convention
    # (tx_type + signed amount, never a separate direction flag).
    OP_MANUAL_CREDIT      = "MANUAL_CREDIT"
    OP_MANUAL_DEBIT       = "MANUAL_DEBIT"

    OPERATION_TYPE_CHOICES = [
        (OP_CREDIT_FUNDS,      "Credit Funds"),
        (OP_DEBIT_FUNDS,       "Debit Funds"),
        (OP_REFUND,            "Refund"),
        (OP_BONUS_CREDIT,      "Bonus Credit"),
        (OP_IB_COMMISSION,     "IB / Referral Commission"),
        (OP_MANUAL_CREDIT,     "Manual Credit Adjustment"),
        (OP_MANUAL_DEBIT,      "Manual Debit Adjustment"),
    ]

    ST_PENDING   = "PENDING"
    ST_APPROVED  = "APPROVED"
    ST_REJECTED  = "REJECTED"
    ST_EXECUTING = "EXECUTING"
    ST_EXECUTED  = "EXECUTED"
    ST_FAILED    = "FAILED"
    ST_CANCELLED = "CANCELLED"

    STATUS_CHOICES = [
        (ST_PENDING,   "Pending"),
        (ST_APPROVED,  "Approved"),
        (ST_REJECTED,  "Rejected"),
        (ST_EXECUTING, "Executing"),
        (ST_EXECUTED,  "Executed"),
        (ST_FAILED,    "Failed"),
        (ST_CANCELLED, "Cancelled"),
    ]

    CAT_SYSTEM_ERROR          = "SYSTEM_ERROR"
    CAT_PROVIDER_DUPLICATE    = "PROVIDER_DUPLICATE"
    CAT_INCIDENT_COMPENSATION = "INCIDENT_COMPENSATION"
    CAT_OTHER                 = "OTHER"

    CATEGORY_CHOICES = [
        (CAT_SYSTEM_ERROR,          "System Error"),
        (CAT_PROVIDER_DUPLICATE,    "Provider Duplicate"),
        (CAT_INCIDENT_COMPENSATION, "Incident Compensation"),
        (CAT_OTHER,                 "Other"),
    ]

    operation_type = models.CharField(max_length=20, choices=OPERATION_TYPE_CHOICES, db_index=True)
    wallet         = models.ForeignKey(
        Wallet, on_delete=models.PROTECT, related_name="treasury_requests",
    )
    amount   = models.DecimalField(max_digits=18, decimal_places=2)
    currency = models.CharField(max_length=6, blank=True, default="")

    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=ST_PENDING, db_index=True,
    )

    reason    = models.TextField(blank=True, default="")
    reference = models.CharField(max_length=120, blank=True, default="")
    category  = models.CharField(max_length=40, choices=CATEGORY_CHOICES, blank=True, default="")
    comment   = models.TextField(blank=True, default="")
    evidence  = models.FileField(upload_to="treasury/evidence/", null=True, blank=True)
    metadata  = models.JSONField(default=dict, blank=True)

    wallet_transaction = models.OneToOneField(
        WalletTransaction, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="treasury_request",
    )

    requested_by = models.ForeignKey(
        User, null=True, on_delete=models.SET_NULL, related_name="treasury_requests_made",
    )
    requested_at = models.DateTimeField(auto_now_add=True)

    approved_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="treasury_requests_approved",
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    rejected_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="treasury_requests_rejected",
    )
    rejected_at      = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, default="")

    # O.2g-1a — CANCELLED state audit completion. No cancelled_by: the
    # frozen architecture allows either requested_by (withdrawing their
    # own request) or a Supervisor (administrative cancellation) to
    # produce this transition — that distinction is recorded by
    # AuditLog/BrokerAuditEvent once the (not yet built) cancellation
    # service exists, same discipline AUDIT-03 already uses for
    # KYCProfile ("the audit event recorded who — the model doesn't
    # need to preserve that data itself"). See O.2g-1a's technical
    # decision for the full argument.
    cancelled_at = models.DateTimeField(null=True, blank=True)

    executed_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="treasury_requests_executed",
    )
    executed_at    = models.DateTimeField(null=True, blank=True)
    failure_reason = models.CharField(max_length=256, blank=True, default="")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-requested_at", "-id"]
        indexes = [
            models.Index(fields=["status", "requested_at"], name="treasury_req_status_ts_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount__gt=0),
                name="treasury_request_amount_positive",
            ),
        ]
        permissions = [
            # O.3a-1 — schema only. Not checked anywhere yet; the
            # submission view that will enforce it is a later block.
            ("can_submit_treasury_request", "Can submit (create) treasury request"),
            ("can_review_treasury_request", "Can review (approve/reject) treasury request"),
            ("can_execute_treasury_request", "Can execute treasury request"),
            # O.3c-4c — dedicated permission for recovering a stuck
            # EXECUTING request (Mark FAILED only). Deliberately separate
            # from can_execute_treasury_request (O.3c-4 Fase 0 decision):
            # recovery is incident response, not financial authorization.
            ("can_recover_treasury_execution", "Can recover (mark failed) stuck treasury execution"),
        ]

    def __str__(self):
        return f"TreasuryRequest #{self.id} {self.operation_type} ${self.amount} [{self.status}]"


# ─────────────────────────────────────────────
# Risk Engine models
# ─────────────────────────────────────────────

class RiskRule(models.Model):
    """Per-account risk limits. Auto-created with tier defaults if missing."""
    account = models.OneToOneField(
        TradingAccount, on_delete=models.CASCADE, related_name="risk_rule"
    )
    max_daily_loss_pct = models.DecimalField(max_digits=5, decimal_places=2, default=5.00)
    max_drawdown_pct   = models.DecimalField(max_digits=5, decimal_places=2, default=10.00)
    max_lot_size       = models.DecimalField(max_digits=8, decimal_places=2, default=5.00)
    max_open_positions = models.PositiveIntegerField(default=10)
    max_exposure_usd   = models.DecimalField(max_digits=12, decimal_places=2, default=5000.00)
    consistency_min_trades = models.PositiveIntegerField(default=5)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"RiskRule #{self.account_id} dd={self.max_drawdown_pct}% daily={self.max_daily_loss_pct}%"


class DrawdownSnapshot(models.Model):
    """Daily balance + drawdown snapshot. One row per account per calendar day."""
    account          = models.ForeignKey(TradingAccount, on_delete=models.CASCADE, related_name="dd_snapshots")
    date             = models.DateField()
    balance_start    = models.DecimalField(max_digits=12, decimal_places=2)
    balance_end      = models.DecimalField(max_digits=12, decimal_places=2)
    daily_pnl        = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    daily_pnl_pct    = models.DecimalField(max_digits=7,  decimal_places=2, default=0)
    peak_balance     = models.DecimalField(max_digits=12, decimal_places=2)
    drawdown_from_peak = models.DecimalField(max_digits=7, decimal_places=2, default=0)

    class Meta:
        unique_together = [("account", "date")]
        indexes = [models.Index(fields=["account", "date"], name="dd_snap_acc_date_idx")]
        ordering = ["-date"]

    def __str__(self):
        return f"DD #{self.account_id} {self.date} pnl={self.daily_pnl}"


class TradingViolation(models.Model):
    """Recorded whenever a risk rule is breached."""
    MAX_DRAWDOWN   = "MAX_DRAWDOWN"
    MAX_DAILY_LOSS = "MAX_DAILY_LOSS"
    MAX_LOT_SIZE   = "MAX_LOT_SIZE"
    MAX_EXPOSURE   = "MAX_EXPOSURE"
    RATE_LIMITED   = "RATE_LIMITED"
    MARTINGALE     = "MARTINGALE_PATTERN"

    VIOLATION_CHOICES = [
        (MAX_DRAWDOWN,   "Max Drawdown"),
        (MAX_DAILY_LOSS, "Max Daily Loss"),
        (MAX_LOT_SIZE,   "Max Lot Size"),
        (MAX_EXPOSURE,   "Max Exposure"),
        (RATE_LIMITED,   "Rate Limited"),
        (MARTINGALE,     "Martingale Pattern"),
    ]

    account            = models.ForeignKey(TradingAccount, on_delete=models.CASCADE, related_name="violations")
    violation_type     = models.CharField(max_length=24, choices=VIOLATION_CHOICES)
    value_at_violation = models.DecimalField(max_digits=12, decimal_places=4)
    limit_value        = models.DecimalField(max_digits=12, decimal_places=4)
    meta               = models.JSONField(null=True, blank=True)
    created_at         = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["account", "created_at"], name="violation_acc_ts_idx")]
        ordering = ["-created_at"]

    def __str__(self):
        return f"Violation #{self.account_id} {self.violation_type} {self.value_at_violation}"


class TraderScore(models.Model):
    """Current trader classification + behavioral metrics. Updated after each trade close."""
    NORMAL      = "NORMAL"
    RISKY       = "RISKY"
    MARTINGALE  = "MARTINGALE"
    TOXIC       = "TOXIC"
    CONSISTENT  = "CONSISTENT"
    ELITE       = "ELITE"
    GAMBLER     = "GAMBLER"
    SCALPER     = "SCALPER"

    CLASS_CHOICES = [
        (NORMAL,     "Normal"),
        (RISKY,      "Risky"),
        (MARTINGALE, "Martingale"),
        (TOXIC,      "Toxic"),
        (CONSISTENT, "Consistent"),
        (ELITE,      "Elite"),
        (GAMBLER,    "Gambler"),
        (SCALPER,    "Scalper"),
    ]

    ROUTING_INTERNAL        = "INTERNAL"
    ROUTING_REVIEW          = "REVIEW"
    ROUTING_HEDGE_CANDIDATE = "HEDGE_CANDIDATE"
    ROUTING_ELITE           = "ELITE"

    ROUTING_CHOICES = [
        (ROUTING_INTERNAL,        "Internal"),
        (ROUTING_REVIEW,          "Review"),
        (ROUTING_HEDGE_CANDIDATE, "Hedge Candidate"),
        (ROUTING_ELITE,           "Elite"),
    ]

    account           = models.OneToOneField(TradingAccount, on_delete=models.CASCADE, related_name="trader_score")

    # Classification
    trader_class      = models.CharField(max_length=12, choices=CLASS_CHOICES, default=NORMAL)
    routing_profile   = models.CharField(max_length=20, choices=ROUTING_CHOICES, default=ROUTING_INTERNAL)

    # Basic performance
    win_rate          = models.DecimalField(max_digits=5,  decimal_places=2, default=0)
    profit_factor     = models.DecimalField(max_digits=8,  decimal_places=2, default=0)
    avg_lot_size      = models.DecimalField(max_digits=10, decimal_places=4, default=0)
    consistency_score = models.DecimalField(max_digits=5,  decimal_places=2, default=0)
    avg_rr            = models.DecimalField(max_digits=8,  decimal_places=3, default=0)
    pnl_volatility    = models.DecimalField(max_digits=8,  decimal_places=3, default=0)

    # Behavioral signals
    martingale_rate        = models.DecimalField(max_digits=5, decimal_places=3, default=0)
    lot_growth_rate        = models.DecimalField(max_digits=8, decimal_places=4, default=0)
    scalping_ratio         = models.DecimalField(max_digits=5, decimal_places=3, default=0)
    avg_hold_time_seconds  = models.DecimalField(max_digits=10, decimal_places=1, default=0)
    toxicity_score         = models.DecimalField(max_digits=5,  decimal_places=2, default=0)
    gambler_score          = models.DecimalField(max_digits=5,  decimal_places=2, default=0)
    trade_frequency        = models.DecimalField(max_digits=8,  decimal_places=2, default=0)
    max_consecutive_losses = models.PositiveIntegerField(default=0)
    max_consecutive_wins   = models.PositiveIntegerField(default=0)

    last_evaluated    = models.DateTimeField(null=True, blank=True)

    # ─────────────────────────────────────────────────────────────────
    # BOOK-06k.1 — Routing Profile Policy V2 foundation. Purely additive,
    # nullable/defaulted fields — zero impact on any existing row, zero
    # change to how routing_profile itself is read or written today.
    # The legacy engine (intelligence_engine.py::update_intelligence(),
    # unchanged by this block) remains the SOLE writer of routing_profile
    # until a future, separately-authorized activation block. See
    # simulator/routing_profile_policy.py for the pure engine that
    # produces the values these fields would eventually store.
    #
    # v2_routing_profile is deliberately NOT the same field as
    # routing_profile: during shadow mode, routing_profile keeps being
    # overwritten by the legacy engine on every close with no hysteresis
    # (unchanged, documented behavior) — comparing V2's own candidate
    # against that constantly-moving field would make V2's histéresis
    # meaningless. v2_routing_profile is V2's own, self-referential
    # "confirmed" state, decoupled from the legacy column.
    candidate_routing_profile = models.CharField(
        max_length=20, choices=ROUTING_CHOICES, null=True, blank=True, default=None,
    )
    candidate_streak = models.PositiveSmallIntegerField(default=0)
    v2_routing_profile = models.CharField(
        max_length=20, choices=ROUTING_CHOICES, null=True, blank=True, default=None,
    )
    v2_routing_profile_changed_at = models.DateTimeField(null=True, blank=True)
    routing_profile_evidence_snapshot = models.JSONField(default=dict, blank=True)
    # 0 = never evaluated by V2 (every existing row today). >=1 = the V2
    # engine_version that produced the last evaluation — independent axis
    # from routing_profile itself, never reused to version the legacy
    # engine (which has no version field of its own).
    routing_profile_engine_version = models.PositiveSmallIntegerField(default=0)

    def __str__(self):
        return f"Score #{self.account_id} {self.trader_class} win={self.win_rate}%"


# ─────────────────────────────────────────────
# Exposure / Dealer Analytics models
# ─────────────────────────────────────────────

class BrokerSnapshot(models.Model):
    """Point-in-time broker-wide exposure analytics. Created on demand or periodically."""

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    risk_scope = models.CharField(max_length=12, default="legacy", db_default="legacy", editable=False)

    # Global exposure
    total_accounts           = models.PositiveIntegerField(default=0)
    total_open_positions     = models.PositiveIntegerField(default=0)
    total_long_usd           = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total_short_usd          = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    net_exposure_usd         = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total_unrealized_pnl     = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total_realized_pnl_today = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    # Routing-profile breakdown
    internal_exposure_usd    = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    review_exposure_usd      = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    hedge_candidate_usd      = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    # Broker's simulated P&L (counter-party to INTERNAL traders)
    broker_pnl_unrealized    = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    broker_pnl_today         = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    # Risk flags as JSON list of {type, severity, msg}
    risk_flags               = models.JSONField(default=list)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Broker Snapshot"
        verbose_name_plural = "Broker Snapshots"

    def __str__(self):
        return f"Snapshot {self.created_at:%Y-%m-%d %H:%M} | net=${self.net_exposure_usd}"


class SymbolExposure(models.Model):
    """Per-symbol exposure breakdown within a BrokerSnapshot."""

    snapshot          = models.ForeignKey(
        BrokerSnapshot, on_delete=models.CASCADE, related_name="symbol_exposures"
    )
    symbol            = models.CharField(max_length=12)
    long_qty          = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    short_qty         = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    net_qty           = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    long_usd          = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    short_usd         = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    net_usd           = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    trader_count      = models.PositiveIntegerField(default=0)
    concentration_pct = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    unrealized_pnl    = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    current_price     = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    is_high_risk      = models.BooleanField(default=False)

    class Meta:
        unique_together = [("snapshot", "symbol")]
        ordering = ["-concentration_pct"]

    def __str__(self):
        return f"{self.symbol} net=${self.net_usd}"


class TraderClassExposure(models.Model):
    """Per-trader-class exposure breakdown within a BrokerSnapshot."""

    snapshot         = models.ForeignKey(
        BrokerSnapshot, on_delete=models.CASCADE, related_name="class_exposures"
    )
    trader_class     = models.CharField(max_length=12)
    routing_profile  = models.CharField(max_length=20, default="INTERNAL")
    account_count    = models.PositiveIntegerField(default=0)
    long_usd         = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    short_usd        = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    net_usd          = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    unrealized_pnl   = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    class Meta:
        unique_together = [("snapshot", "trader_class", "routing_profile")]
        ordering = ["trader_class"]

    def __str__(self):
        return f"{self.trader_class} ({self.account_count} accts) net=${self.net_usd}"


# ─────────────────────────────────────────────
# Equity / Financial time-series snapshots
# Separate from BrokerSnapshot (dealer analytics).
# These are lightweight minute-by-minute financial state rows
# written by the Celery snapshot task and kept for SNAPSHOT_RETENTION_DAYS.
# ─────────────────────────────────────────────

class BrokerEquitySnapshot(models.Model):
    """
    Broker-wide financial state at a point in time.
    Written every minute by simulator.take_snapshots task.
    Pruned by simulator.cleanup_snapshots after SNAPSHOT_RETENTION_DAYS.
    """
    taken_at          = models.DateTimeField(db_index=True)
    active_accounts   = models.PositiveIntegerField(default=0)
    open_positions    = models.PositiveIntegerField(default=0)
    total_balance     = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    total_equity      = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    floating_pnl      = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    total_margin_used = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    total_free_margin = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    gross_long_usd    = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    gross_short_usd   = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    net_exposure_usd  = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))

    class Meta:
        indexes = [models.Index(fields=["taken_at"], name="brokerequitysnap_ts_idx")]
        ordering = ["-taken_at"]
        verbose_name = "Broker Equity Snapshot"

    def __str__(self):
        return f"BrokerEquitySnap {self.taken_at:%Y-%m-%d %H:%M} equity={self.total_equity}"


class AccountEquitySnapshot(models.Model):
    """
    Per-account financial state at a point in time.
    Written every minute (alongside BrokerEquitySnapshot) for every active account.
    Pruned alongside BrokerEquitySnapshot.
    """
    account        = models.ForeignKey(
        TradingAccount, on_delete=models.CASCADE, related_name="equity_snapshots"
    )
    taken_at       = models.DateTimeField()
    balance        = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    equity         = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    floating_pnl   = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    margin_used    = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    free_margin    = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    drawdown       = models.DecimalField(max_digits=7,  decimal_places=2, default=Decimal("0"))
    open_positions = models.PositiveSmallIntegerField(default=0)

    class Meta:
        indexes = [
            models.Index(fields=["account", "taken_at"], name="accequitysnap_acc_ts_idx"),
            models.Index(fields=["taken_at"],             name="accequitysnap_ts_idx"),
        ]
        ordering = ["-taken_at"]
        verbose_name = "Account Equity Snapshot"

    def __str__(self):
        return f"AccEquitySnap #{self.account_id} {self.taken_at:%Y-%m-%d %H:%M} eq={self.equity}"


class BrokerRevenueSnapshot(models.Model):
    """
    Point-in-time snapshot of cumulative broker revenue + operational state.
    Written every 5 minutes by simulator.take_revenue_snapshot task.
    Source of truth for equity-curve rendering and trend analytics.

    Design:
    - `total_*` fields are monotonically increasing cumulative sums (equity curve points).
    - `period_*` fields are the incremental delta since the PREVIOUS snapshot (trend rate).
    - Exposure fields are copied from the latest BrokerEquitySnapshot to avoid
      recomputing live analytics on every 5-min tick.
    - No JSON blobs — top-N breakdowns are always queried live from BrokerLedger
      (table stays small: ~1 row/trade).

    Retention: REVENUE_SNAPSHOT_RETENTION_DAYS (default 90).
    At 288 snapshots/day × 90 days = 25,920 rows max — trivial storage.

    Future cold-storage path: export rows older than N days to a data warehouse
    (S3 Parquet, BigQuery, Redshift) using the `taken_at` index as the cursor.
    The table never needs to grow beyond the configured retention window.
    """
    taken_at = models.DateTimeField(auto_now_add=True, db_index=True)

    # ── Cumulative all-time totals ─────────────────────────────────────
    # These form the broker's revenue equity curve. Each row is one point.
    total_revenue    = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    total_commission = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    total_spread     = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    total_challenge  = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    total_withdraw   = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    total_adjustment = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))

    # ── Incremental delta since previous snapshot ─────────────────────
    # Used for trend rate and sparklines without arithmetic in templates.
    period_revenue    = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    period_commission = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    period_spread     = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))

    # ── Operational state at snapshot time ────────────────────────────
    active_accounts = models.PositiveIntegerField(default=0)
    open_positions  = models.PositiveIntegerField(default=0)

    # ── Lightweight exposure summary ──────────────────────────────────
    # Copied from latest BrokerEquitySnapshot — no recomputation needed.
    net_exposure_usd = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    gross_long_usd   = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    gross_short_usd  = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))

    class Meta:
        ordering = ["-taken_at"]
        indexes  = [models.Index(fields=["taken_at"], name="brokerrevsnap_ts_idx")]
        verbose_name = "Broker Revenue Snapshot"
        verbose_name_plural = "Broker Revenue Snapshots"

    def __str__(self):
        return f"RevSnap {self.taken_at:%Y-%m-%d %H:%M} total=${self.total_revenue}"


# ─────────────────────────────────────────────
# Audit Trail
# ─────────────────────────────────────────────

class TOTPDevice(models.Model):
    """
    One TOTP device per user. Secrets are stored encrypted (see two_factor.py).
    confirmed=False means setup started but QR not yet scanned and verified.
    Only confirmed=True devices are enforced.
    """
    user        = models.OneToOneField(User, on_delete=models.CASCADE, related_name="totp_device")
    secret      = models.CharField(max_length=512)   # encrypted; never raw base32 in prod
    confirmed   = models.BooleanField(default=False)
    created_at  = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    # Login-only counters: independent of withdrawal/dashboard verification.
    login_last_step = models.BigIntegerField(default=-1)
    login_failures = models.PositiveIntegerField(default=0)
    login_locked_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["user"], name="totpdevice_user_idx")]

    def __str__(self):
        return f"TOTPDevice(user={self.user_id}, confirmed={self.confirmed})"


class EmailVerification(models.Model):
    """
    Tracks whether a user's email address has been confirmed via a signed link.
    One record per user — created at registration with verified=False.
    """
    user        = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="email_verification"
    )
    verified    = models.BooleanField(default=False)
    verified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulator_email_verification"

    def __str__(self):
        return f"EmailVerification(user={self.user_id}, verified={self.verified})"


# ── Legal acceptance ──────────────────────────────────────────────────────────

TERMS_VERSION            = "2026-06-v1"
RISK_DISCLOSURE_VERSION  = "2026-06-v1"


class TermsAcceptance(models.Model):
    """
    Immutable record that a user accepted the current terms and risk disclaimer.
    A new record is required whenever TERMS_VERSION or RISK_DISCLOSURE_VERSION bumps.
    """
    user                    = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="terms_acceptances"
    )
    terms_version           = models.CharField(max_length=32)
    risk_disclaimer_version = models.CharField(max_length=32)
    accepted_at             = models.DateTimeField(auto_now_add=True)
    ip_address              = models.GenericIPAddressField(null=True, blank=True)
    user_agent              = models.CharField(max_length=512, blank=True, default="")

    class Meta:
        db_table = "simulator_terms_acceptance"

    def __str__(self):
        return (
            f"TermsAcceptance(user={self.user_id}, "
            f"terms={self.terms_version}, risk={self.risk_disclaimer_version})"
        )


class AuditLogManager(models.Manager):
    def create(self, *, _audit_insert=False, **fields):
        if _audit_insert:
            return super().create(**fields)
        # Direct writers get the same isolated insert as log_audit. Exceptions
        # still propagate so atomic business operations retain their semantics.
        from .retention import persist
        return persist(self.model, **fields)


class AuditLog(models.Model):
    """
    Append-only operational audit log.
    Records who did what, from where, and the before/after state for every
    sensitive action (deposits, withdrawals, account funding, admin actions).

    Rules:
    - NEVER update or delete rows (append-only)
    - NEVER call from model save() — only from views/tasks
    - All FK fields are nullable so log survives user/account deletion
    """
    objects = AuditLogManager()

    # Event classification
    event_type  = models.CharField(max_length=80, db_index=True)   # e.g. "deposit.credited"
    # BBOOK-PGFIX02 — was CharField(max_length=120). Real callers build this
    # as free-form, interpolated prose (error reasons, amounts, references),
    # not a bounded structured key — event_type is the queryable/filterable
    # identifier; this field's whole purpose is human-readable narrative.
    # Confirmed no caller, admin list_display/search_fields, form, or test
    # depends on a fixed length. A CharField ceiling here only ever caused
    # PostgreSQL to reject legitimate audit rows that SQLite silently
    # accepted (StringDataRightTruncation) — see BBOOK-PGFIX02 FASE A.
    action      = models.TextField()                                # human-readable label, unbounded

    # Who
    user        = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    account     = models.ForeignKey(TradingAccount, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    # Where / how
    ip          = models.GenericIPAddressField(null=True, blank=True)
    endpoint    = models.CharField(max_length=200, blank=True)
    method      = models.CharField(max_length=10, blank=True)
    request_id  = models.CharField(max_length=40, blank=True, db_index=True)

    # Payload — flexible JSON (before/after state, params, IDs)
    detail      = models.JSONField(default=dict, blank=True)

    created_at  = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=["event_type", "created_at"], name="auditlog_type_ts_idx"),
            models.Index(fields=["request_id"],               name="auditlog_reqid_idx"),
            models.Index(fields=["user", "created_at"],       name="auditlog_user_ts_idx"),
        ]
        ordering = ["-created_at"]

    def __str__(self):
        return f"AuditLog[{self.event_type}] user={self.user_id} {self.created_at:%Y-%m-%d %H:%M:%S}"


# ─────────────────────────────────────────────
# Broker Ecosystem Modules
# ─────────────────────────────────────────────

class CalendarEvent(models.Model):
    IMPACT_CHOICES = [
        ('LOW',    'Low'),
        ('MEDIUM', 'Medium'),
        ('HIGH',   'High'),
    ]
    title      = models.CharField(max_length=200)
    currency   = models.CharField(max_length=8)
    country    = models.CharField(max_length=60, blank=True)
    event_date = models.DateTimeField()
    impact     = models.CharField(max_length=10, choices=IMPACT_CHOICES, default='MEDIUM')
    actual     = models.CharField(max_length=40, blank=True)
    forecast   = models.CharField(max_length=40, blank=True)
    previous   = models.CharField(max_length=40, blank=True)
    published  = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['event_date']
        indexes  = [models.Index(fields=['event_date', 'published'], name='calendar_date_pub_idx')]
        verbose_name        = 'Calendar Event'
        verbose_name_plural = 'Calendar Events'

    def __str__(self):
        return f"[{self.impact}] {self.title} {self.event_date:%Y-%m-%d %H:%M}"

    @property
    def is_past(self):
        return timezone.now() > self.event_date


class Referral(models.Model):
    RISK_ACTIVE  = "ACTIVE"
    RISK_FROZEN  = "FROZEN"
    RISK_STATUS_CHOICES = [
        (RISK_ACTIVE, "Active"),
        (RISK_FROZEN, "Frozen"),
    ]

    user                 = models.OneToOneField(User, on_delete=models.CASCADE, related_name='referral')
    code                 = models.CharField(max_length=20, unique=True)
    clicks               = models.PositiveIntegerField(default=0)
    # IB-ATTRIBUTION-FOUNDATION-01 — this stored counter is no longer the
    # source of truth for registrations (see ReferralAttribution below);
    # it is kept, frozen/unused, to avoid a RemoveField migration in this
    # block — real counts come from referral.attributions.count(). Never
    # written by any code path (already true before this block too).
    registrations        = models.PositiveIntegerField(default=0)
    estimated_commission = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0'))
    created_at           = models.DateTimeField(auto_now_add=True)

    # IB-RISK-HOLDS-07B — approved design: IB-RISK-HOLDS-07A section F
    # (Option B: separate control fields, not a status-enum expansion).
    # These fields reflect the CURRENT freeze episode only — reset to
    # blank/null by unfreeze_referral(); permanent history lives in
    # IBRiskEvent (append-only), never here. Freeze/unfreeze are staff
    # actions performed exclusively via simulator/ib_risk_holds.py.
    risk_status   = models.CharField(
        max_length=10, choices=RISK_STATUS_CHOICES, default=RISK_ACTIVE, db_index=True,
    )
    frozen_at     = models.DateTimeField(null=True, blank=True)
    frozen_by     = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="referrals_frozen",
    )
    frozen_reason = models.TextField(blank=True, default="")

    class Meta:
        verbose_name = 'Referral / IB Link'

    def __str__(self):
        return f"Referral({self.user_id}) code={self.code}"


class ReferralAttribution(models.Model):
    """
    IB-ATTRIBUTION-FOUNDATION-01 — durable, append-only, tamper-evident
    record binding a newly registered User to the Referral whose link
    they first arrived through.

    Created exactly once, at registration (simulator/views.py::
    register_view) — never updated, never deleted by application code.
    referred_user is a OneToOneField so a second attribution attempt for
    the same user is an IntegrityError at the DB level, not merely an
    unenforced convention (see referral_attribution.py::attribute_user()).

    referral uses PROTECT: a Referral can never be deleted once it has
    attributed users, preserving this audit trail permanently.

    This model stores attribution only. Network links and multilevel
    accruals are managed separately in ib_network.py. registrations counts should read referral.attributions.count(),
    never Referral.registrations (see that field's own comment above).
    """
    SOURCE_COOKIE  = "cookie"
    SOURCE_SESSION = "session"
    SOURCE_CHOICES = [(SOURCE_COOKIE, "Cookie"), (SOURCE_SESSION, "Session")]

    referred_user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="referral_attribution",
    )
    referral      = models.ForeignKey(
        Referral, on_delete=models.PROTECT, related_name="attributions",
    )
    attributed_at = models.DateTimeField(auto_now_add=True)
    source        = models.CharField(max_length=10, choices=SOURCE_CHOICES)

    class Meta:
        verbose_name        = "Referral Attribution"
        verbose_name_plural = "Referral Attributions"
        indexes = [models.Index(fields=["referral"])]

    def __str__(self):
        return f"ReferralAttribution(user={self.referred_user_id} -> referral={self.referral_id})"


class IBCommissionRule(models.Model):
    """
    IB-COMMISSION-ENGINE-01 — configurable IB/Associates commission rule.
    Approved design: IB-COMMISSION-RULES-DESIGN-01.

    Scope model: `referral` NULL = global default rule; non-null = a
    per-IB override for that specific Referral. One nullable FK is the
    entire scope model — no separate boolean needed.

    Rate history is preserved by NEVER mutating an old row's economic
    fields once obligations may have been generated against it — a rate
    change is a NEW row (effective_from = now, closing the old row's
    effective_until). Enforced by convention here (this block implements
    the engine only, not the future admin workflow) and structurally by
    IBCommissionObligation snapshotting applied_fixed_rate/
    applied_percentage_rate at generation time — never re-read from this
    table after the fact.
    """
    RULE_SUB_IB_PER_LOT = "SUB_IB_PER_LOT"
    RULE_SUB_IB_BUDGET = "SUB_IB_BUDGET"
    RULE_PER_LOT                        = "PER_LOT"
    RULE_CHALLENGE_PERCENT              = "CHALLENGE_PERCENT"
    RULE_DEPOSIT_PERCENT                = "DEPOSIT_PERCENT"
    RULE_SPREAD_REVENUE_SHARE           = "SPREAD_REVENUE_SHARE"
    RULE_TRADING_COMMISSION_REVENUE_SHARE = "TRADING_COMMISSION_REVENUE_SHARE"
    RULE_CPA_BONUS                      = "CPA_BONUS"

    RULE_TYPE_CHOICES = [
        (RULE_SUB_IB_PER_LOT, "Sub-IB: tarifa primer nivel"),
        (RULE_SUB_IB_BUDGET, "Sub-IB: presupuesto superiores por lote"),
        (RULE_PER_LOT,                          "Per Lot"),
        (RULE_CHALLENGE_PERCENT,                "Challenge Percent"),
        (RULE_DEPOSIT_PERCENT,                  "Deposit Percent"),
        (RULE_SPREAD_REVENUE_SHARE,             "Spread Revenue Share"),
        (RULE_TRADING_COMMISSION_REVENUE_SHARE, "Trading Commission Revenue Share"),
        (RULE_CPA_BONUS,                        "CPA Bonus"),
    ]

    # rule_types priced as a percentage of some real revenue/purchase figure.
    PERCENTAGE_RULE_TYPES = (
        RULE_CHALLENGE_PERCENT, RULE_DEPOSIT_PERCENT,
        RULE_SPREAD_REVENUE_SHARE, RULE_TRADING_COMMISSION_REVENUE_SHARE,
    )
    # rule_types priced as a flat dollar amount.
    FIXED_AMOUNT_RULE_TYPES = (RULE_PER_LOT, RULE_CPA_BONUS, RULE_SUB_IB_PER_LOT, RULE_SUB_IB_BUDGET)

    rule_type = models.CharField(max_length=40, choices=RULE_TYPE_CHOICES, db_index=True)
    referral  = models.ForeignKey(
        Referral, null=True, blank=True, on_delete=models.PROTECT,
        related_name="commission_rules",
    )
    enabled = models.BooleanField(default=True)

    fixed_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    percentage   = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True)

    cpa_trigger_event = models.CharField(max_length=64, blank=True, default="")

    effective_from  = models.DateTimeField()
    effective_until = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ib_commission_rules_created",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    notes      = models.TextField(blank=True, default="")

    class Meta:
        verbose_name        = "IB Commission Rule"
        verbose_name_plural  = "IB Commission Rules"
        indexes = [
            models.Index(fields=["rule_type", "referral"]),
        ]
        constraints = [
            models.CheckConstraint(
                check=models.Q(fixed_amount__isnull=True) | models.Q(fixed_amount__gte=0),
                name="ibrule_fixed_amount_gte_0",
            ),
            models.CheckConstraint(
                check=models.Q(percentage__isnull=True) | models.Q(percentage__gte=0),
                name="ibrule_percentage_gte_0",
            ),
            # IB-COMMISSION-PARITY-09B.1 — 0% is a valid, real contract
            # (zero payout, not "unconfigured" — NULL already means
            # "no rule"); >100% must be structurally impossible (an IB
            # can never be owed more than 100% of a revenue amount the
            # broker itself captured). Additive, separate from the
            # gte_0 constraint above so the lower-bound guarantee is
            # never touched by this change.
            models.CheckConstraint(
                check=models.Q(percentage__isnull=True) | models.Q(percentage__lte=100),
                name="ibrule_percentage_lte_100",
            ),
            models.CheckConstraint(
                check=models.Q(effective_until__isnull=True) | models.Q(effective_until__gt=models.F("effective_from")),
                name="ibrule_effective_until_after_from",
            ),
            models.CheckConstraint(
                check=~models.Q(rule_type="PER_LOT") | models.Q(fixed_amount__isnull=False),
                name="ibrule_per_lot_requires_fixed_amount",
            ),
            models.CheckConstraint(
                check=~models.Q(rule_type__in=['SUB_IB_PER_LOT', 'SUB_IB_BUDGET']) | models.Q(fixed_amount__isnull=False),
                name='ibrule_network_requires_fixed',
            ),
            models.CheckConstraint(
                check=~models.Q(rule_type="CPA_BONUS") | models.Q(fixed_amount__isnull=False),
                name="ibrule_cpa_bonus_requires_fixed_amount",
            ),
            models.CheckConstraint(
                check=(
                    ~models.Q(rule_type__in=[
                        "CHALLENGE_PERCENT", "DEPOSIT_PERCENT",
                        "SPREAD_REVENUE_SHARE", "TRADING_COMMISSION_REVENUE_SHARE",
                    ])
                    | models.Q(percentage__isnull=False)
                ),
                name="ibrule_percentage_types_require_percentage",
            ),
            # DESIGN-01's overlap guard — at most one currently-open-ended
            # rule per (rule_type, scope). SQLite has no range-exclusion
            # constraint; this is the strongest guard it can express.
            models.UniqueConstraint(
                fields=["rule_type", "referral"],
                condition=models.Q(effective_until__isnull=True),
                name="ibrule_one_open_ended_per_type_scope",
            ),
        ]

    def clean(self):
        """Friendlier validation than the raw DB constraints above (which
        still apply unconditionally regardless of whether this is ever
        called — see the class docstring). Not invoked automatically by
        .save(); callers (a future admin workflow / management command)
        should call full_clean() explicitly before saving."""
        from django.core.exceptions import ValidationError
        errors = {}
        if self.fixed_amount is not None and self.fixed_amount < 0:
            errors["fixed_amount"] = "fixed_amount must be >= 0."
        if self.percentage is not None and self.percentage < 0:
            errors["percentage"] = "percentage must be >= 0."
        if self.percentage is not None and self.percentage > 100:
            errors["percentage"] = "percentage must be <= 100."
        if self.rule_type in self.FIXED_AMOUNT_RULE_TYPES and self.fixed_amount is None:
            errors["fixed_amount"] = f"{self.rule_type} requires fixed_amount."
        if self.rule_type in self.PERCENTAGE_RULE_TYPES and self.percentage is None:
            errors["percentage"] = f"{self.rule_type} requires percentage."
        if (
            self.effective_until is not None
            and self.effective_from is not None
            and self.effective_until <= self.effective_from
        ):
            errors["effective_until"] = "effective_until must be after effective_from."
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        scope = f"referral={self.referral_id}" if self.referral_id else "GLOBAL"
        return f"IBCommissionRule({self.rule_type}, {scope}, enabled={self.enabled})"


class IBCommissionObligation(models.Model):
    """
    IB-COMMISSION-ENGINE-01 — a single, permanent, calculated IB
    commission liability generated from one real economic event.
    Approved design: IB-COMMISSION-RULES-DESIGN-01.

    Creating a row here NEVER moves money — see PENDING in STATUS_CHOICES
    below. Only a future block's Treasury integration
    (TreasuryOperationRequest / OP_IB_COMMISSION / credit_wallet()) can
    ever credit a wallet; this model only calculates and records the
    liability, with a durable, unique-constrained snapshot of the exact
    rate applied at generation time (applied_fixed_rate/
    applied_percentage_rate/calculated_amount) — never recomputed later,
    even if the originating IBCommissionRule subsequently changes.
    """
    ST_PENDING   = "PENDING"
    ST_APPROVED  = "APPROVED"
    ST_CREDITED  = "CREDITED"
    ST_CANCELLED = "CANCELLED"
    ST_REVERSED  = "REVERSED"

    ST_ACCRUED = "ACCRUED"

    STATUS_CHOICES = [
        (ST_ACCRUED,   "Fracción acumulada"),
        (ST_PENDING,   "Pending"),
        (ST_APPROVED,  "Approved"),
        (ST_CREDITED,  "Credited"),
        (ST_CANCELLED, "Cancelled"),
        (ST_REVERSED,  "Reversed"),
    ]

    attribution = models.ForeignKey(
        ReferralAttribution, on_delete=models.PROTECT,
        related_name="commission_obligations",
    )
    referral = models.ForeignKey(
        Referral, on_delete=models.PROTECT, db_index=True,
        related_name="commission_obligations",
    )
    rule = models.ForeignKey(
        IBCommissionRule, on_delete=models.PROTECT,
        related_name="obligations",
    )
    rule_type = models.CharField(max_length=40, choices=IBCommissionRule.RULE_TYPE_CHOICES)

    source_event_type = models.CharField(max_length=40)
    source_event_id   = models.BigIntegerField()
    source_reference  = models.CharField(max_length=120, blank=True, default="")

    basis_amount   = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    basis_quantity = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)

    applied_fixed_rate      = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    applied_percentage_rate = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True)
    calculated_amount       = models.DecimalField(max_digits=12, decimal_places=2)
    currency                = models.CharField(max_length=6, default="USD")

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=ST_PENDING, db_index=True)

    created_at   = models.DateTimeField(auto_now_add=True)
    approved_at  = models.DateTimeField(null=True, blank=True)
    credited_at  = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    reversed_at  = models.DateTimeField(null=True, blank=True)

    approved_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ib_commission_obligations_approved",
    )
    treasury_operation = models.OneToOneField(
        "TreasuryOperationRequest", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ib_commission_obligation",
    )
    metadata = models.JSONField(default=dict, blank=True)

    # IB-RISK-HOLDS-07B — approved design: IB-RISK-HOLDS-07A section G
    # (Option B: separate boolean flag, orthogonal to `status`, not a
    # status-enum expansion). Blocks approve_obligation()/
    # link_treasury_request() only (simulator/ib_treasury_settlement.py)
    # — never blocks reconciliation or IB-REVERSALS-FRAUD-05's
    # adjustment/reversal path, both deliberately untouched by this
    # block. Reset to blank/null by release_obligation(); permanent
    # history lives in IBRiskEvent, never here. Hold/release are staff
    # actions performed exclusively via simulator/ib_risk_holds.py.
    is_held     = models.BooleanField(default=False, db_index=True)
    held_at     = models.DateTimeField(null=True, blank=True)
    held_by     = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ib_obligations_held",
    )
    hold_reason = models.TextField(blank=True, default="")

    class Meta:
        verbose_name        = "IB Commission Obligation"
        verbose_name_plural  = "IB Commission Obligations"
        indexes = [
            models.Index(fields=["referral", "status"]),
            models.Index(fields=["source_event_type", "source_event_id"]),
            models.Index(fields=["status", "created_at"]),
        ]
        constraints = [
            # IB-COMMISSION-RULES-DESIGN-01A — keyed on rule_type, NEVER
            # on the specific `rule` row: a retry/replay of the same
            # underlying event after the active rule has since rolled
            # over must still resolve to the SAME obligation, not create
            # a second one under the new rule. `rule` itself is still
            # stored (below) for full traceability, just not part of
            # this guarantee.
            models.UniqueConstraint(
                fields=["referral", "rule_type", "source_event_type", "source_event_id"],
                name="ib_commission_one_obligation_per_event",
            ),
        ]

    def __str__(self):
        return (
            f"IBCommissionObligation(referral={self.referral_id}, {self.rule_type}, "
            f"${self.calculated_amount}, status={self.status})"
        )


class IBCommissionAdjustment(models.Model):
    """
    IB-REVERSALS-FRAUD-05B — reversal/adjustment accounting foundation.

    A compensating record against a single, already-CREDITED
    IBCommissionObligation — never an edit of that obligation's own
    snapshot fields (basis_amount/applied_fixed_rate/
    applied_percentage_rate/calculated_amount/status/credited_at all
    remain exactly as generated/credited, permanently). "IB received X
    for event Y, and Z of it was later reversed/adjusted for reason R"
    is reconstructed by reading the original obligation plus its
    related adjustments — never by mutating the original.

    Multiple partial adjustments against the same obligation are
    explicitly supported (FK, not OneToOneField) — the sum of every
    PENDING/APPROVED/EXECUTED adjustment against one obligation can
    never exceed that obligation's own calculated_amount (enforced in
    simulator/ib_commission_reversal.py under a row lock on the
    obligation, re-validated again at approval time — see that
    module's _remaining_reversible()). A REJECTED adjustment releases
    its reserved amount back.

    Money never moves directly from this model or its service layer:
    the only path to an actual wallet debit is the same, unmodified
    Treasury pipeline every other IB block already uses —
    treasury_operation links to a TreasuryOperationRequest
    (operation_type=OP_MANUAL_DEBIT, the existing debit-capable type;
    no new operation type was created for this), and only Treasury's
    own existing execution service ever calls wallet_ledger.debit_wallet().

    status intentionally does NOT include CANCELLED: unlike
    TreasuryOperationRequest (which supports self-withdrawal of a
    request the submitter themselves created), an adjustment here is
    always staff-initiated review of someone else's historical
    obligation — REJECTED (a reviewer's decision) is the only terminal
    non-execution outcome needed; adding a separate self-cancel path
    would be inventing a state this block's own design lock
    (IB-REVERSALS-FRAUD-05A section O: "do not invent unnecessary
    states") explicitly cautioned against.
    """
    TYPE_REVERSAL   = "REVERSAL"
    TYPE_ADJUSTMENT = "ADJUSTMENT"
    ADJUSTMENT_TYPE_CHOICES = [
        (TYPE_REVERSAL,   "Reversal"),
        (TYPE_ADJUSTMENT, "Adjustment"),
    ]

    ST_PENDING  = "PENDING"
    ST_APPROVED = "APPROVED"
    ST_EXECUTED = "EXECUTED"
    ST_REJECTED = "REJECTED"
    STATUS_CHOICES = [
        (ST_PENDING,  "Pending"),
        (ST_APPROVED, "Approved"),
        (ST_EXECUTED, "Executed"),
        (ST_REJECTED, "Rejected"),
    ]

    obligation = models.ForeignKey(
        IBCommissionObligation, on_delete=models.PROTECT, related_name="adjustments",
    )
    # Denormalized from obligation.referral, same discipline
    # IBCommissionObligation.referral itself already uses relative to
    # attribution.referral — set once, at creation, from the locked
    # obligation; never independently settable.
    referral = models.ForeignKey(
        Referral, on_delete=models.PROTECT, related_name="commission_adjustments",
    )

    adjustment_type = models.CharField(
        max_length=16, choices=ADJUSTMENT_TYPE_CHOICES, default=TYPE_REVERSAL,
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    reason = models.TextField()

    status = models.CharField(
        max_length=10, choices=STATUS_CHOICES, default=ST_PENDING, db_index=True,
    )

    created_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ib_commission_adjustments_created",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    approved_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ib_commission_adjustments_approved",
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    rejected_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ib_commission_adjustments_rejected",
    )
    rejected_at       = models.DateTimeField(null=True, blank=True)
    rejection_reason  = models.TextField(blank=True, default="")

    treasury_operation = models.OneToOneField(
        "TreasuryOperationRequest", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ib_commission_adjustment",
    )
    executed_at = models.DateTimeField(null=True, blank=True)

    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name        = "IB Commission Adjustment"
        verbose_name_plural  = "IB Commission Adjustments"
        indexes = [
            models.Index(fields=["obligation", "status"]),
            models.Index(fields=["referral", "status"]),
        ]
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount__gt=0),
                name="ib_adjustment_amount_positive",
            ),
        ]

    def __str__(self):
        return (
            f"IBCommissionAdjustment(#{self.pk}, obligation=#{self.obligation_id}, "
            f"{self.adjustment_type}, ${self.amount}, status={self.status})"
        )


class IBRiskEvent(models.Model):
    """
    IB-RISK-HOLDS-07B — append-only audit trail for IB freeze/unfreeze
    and obligation hold/release transitions.

    Approved design: IB-RISK-HOLDS-07A section H. The bare current-state
    fields (Referral.risk_status/frozen_*, IBCommissionObligation.
    is_held/held_*) are overwritten on every transition and cannot alone
    reconstruct history across a freeze->unfreeze->freeze cycle — this
    model is the permanent record, mirroring the existing AuditLog /
    BrokerAuditEvent append-only convention already proven elsewhere in
    this codebase. Written exclusively, and only ever created (never
    updated or deleted), by simulator/ib_risk_holds.py, in the same
    atomic transaction as the state change itself.

    referral is always set (denormalized even for obligation-scoped
    events, from obligation.referral, same discipline as
    IBCommissionAdjustment.referral). obligation is null for the two
    referral-scoped event types (FROZEN/UNFROZEN) and set for the two
    obligation-scoped event types (OBLIGATION_HELD/OBLIGATION_RELEASED).
    """
    EVENT_FROZEN              = "FROZEN"
    EVENT_UNFROZEN            = "UNFROZEN"
    EVENT_OBLIGATION_HELD     = "OBLIGATION_HELD"
    EVENT_OBLIGATION_RELEASED = "OBLIGATION_RELEASED"
    EVENT_TYPE_CHOICES = [
        (EVENT_FROZEN,              "Frozen"),
        (EVENT_UNFROZEN,            "Unfrozen"),
        (EVENT_OBLIGATION_HELD,     "Obligation Held"),
        (EVENT_OBLIGATION_RELEASED, "Obligation Released"),
    ]

    event_type = models.CharField(max_length=32, choices=EVENT_TYPE_CHOICES, db_index=True)
    referral   = models.ForeignKey(
        Referral, on_delete=models.PROTECT, related_name="risk_events",
    )
    obligation = models.ForeignKey(
        IBCommissionObligation, null=True, blank=True, on_delete=models.PROTECT,
        related_name="risk_events",
    )
    actor = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ib_risk_events_actioned",
    )
    reason     = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name        = "IB Risk Event"
        verbose_name_plural  = "IB Risk Events"
        indexes = [
            models.Index(fields=["referral", "created_at"]),
            models.Index(fields=["obligation", "created_at"]),
        ]

    def __str__(self):
        return f"IBRiskEvent(#{self.pk}, {self.event_type}, referral={self.referral_id})"


class Bonus(models.Model):
    BONUS_TYPES = [
        ('CREDIT',     'Bono de crédito'),
        ('PERCENTAGE', 'Porcentaje sobre depósito'),
        ('REBATE',     'Rebate / cashback'),
    ]
    title       = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    bonus_type  = models.CharField(max_length=20, choices=BONUS_TYPES, default='CREDIT')
    value       = models.DecimalField(max_digits=12, decimal_places=2)
    active      = models.BooleanField(default=True)
    expires_at  = models.DateTimeField(null=True, blank=True)
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering            = ['-created_at']
        verbose_name        = 'Bonus'
        verbose_name_plural = 'Bonuses'

    def __str__(self):
        status = 'ON' if self.active else 'OFF'
        return f"[{status}] {self.title}"

    @property
    def is_expired(self):
        return bool(self.expires_at and timezone.now() > self.expires_at)


class BrokerDocument(models.Model):
    CATEGORIES = [
        ('CONTRACT',    'Contratos'),
        ('GUIDE',       'Guías'),
        ('CERTIFICATE', 'Certificados'),
        ('REPORT',      'Reportes'),
    ]
    title       = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    file        = models.FileField(upload_to='broker_documents/')
    category    = models.CharField(max_length=20, choices=CATEGORIES, default='GUIDE')
    public      = models.BooleanField(default=True, help_text="Visible to all logged-in users")
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering            = ['category', 'title']
        verbose_name        = 'Broker Document'
        verbose_name_plural = 'Broker Documents'

    def __str__(self):
        return f"[{self.category}] {self.title}"

    @property
    def filename(self):
        import os
        return os.path.basename(self.file.name) if self.file else ''

    @property
    def extension(self):
        name = self.filename
        return name.rsplit('.', 1)[-1].upper() if '.' in name else ''

    @property
    def secure_url(self):
        # O.5e-1 — never `.file.url` (raw MEDIA_URL, unauthenticated and
        # unauthorized under any config that actually serves it); this
        # always resolves through secure_media.secure_broker_document_view,
        # which re-checks `public`/staff permissions on every request.
        from django.urls import reverse
        return reverse("simulator:secure_broker_document", args=[self.pk])


class ExpertAdvisor(models.Model):
    EA_CATEGORIES = [
        ('TREND',      'Tendencia'),
        ('SCALPING',   'Scalping'),
        ('GRID',       'Grid'),
        ('HEDGING',    'Cobertura'),
        ('CUSTOM',     'Personalizado'),
    ]
    name         = models.CharField(max_length=120)
    description  = models.TextField(blank=True)
    category     = models.CharField(max_length=20, choices=EA_CATEGORIES, default='TREND')
    version      = models.CharField(max_length=20, blank=True)
    download_url = models.URLField(blank=True, help_text="External link or leave blank for future upload")
    active       = models.BooleanField(default=True)
    coming_soon  = models.BooleanField(default=False)
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering            = ['category', 'name']
        verbose_name        = 'Expert Advisor'
        verbose_name_plural = 'Expert Advisors'

    def __str__(self):
        v = f" v{self.version}" if self.version else ""
        return f"{self.name}{v} [{self.category}]"


# ─────────────────────────────────────────────────────────────────────────────
# KYC — Know Your Customer (manual review)
# ─────────────────────────────────────────────────────────────────────────────

class KYCProfile(models.Model):
    STATUS_NOT_STARTED = "not_started"
    STATUS_PENDING     = "pending"
    STATUS_APPROVED    = "approved"
    STATUS_REJECTED    = "rejected"

    STATUS_CHOICES = [
        (STATUS_NOT_STARTED, "Not Started"),
        (STATUS_PENDING,     "Pending Review"),
        (STATUS_APPROVED,    "Approved"),
        (STATUS_REJECTED,    "Rejected"),
    ]

    DOCUMENT_TYPE_CHOICES = [
        ("passport",         "Passport"),
        ("national_id",      "National ID"),
        ("drivers_license",  "Driver's License"),
        ("residence_permit", "Residence Permit"),
    ]

    user             = models.OneToOneField(User, on_delete=models.CASCADE,
                                            related_name="kyc_profile")
    status           = models.CharField(max_length=20, choices=STATUS_CHOICES,
                                        default=STATUS_NOT_STARTED, db_index=True)
    legal_name       = models.CharField(max_length=200, blank=True)
    country          = models.CharField(max_length=100, blank=True)
    document_type    = models.CharField(max_length=30, choices=DOCUMENT_TYPE_CHOICES,
                                        blank=True)
    document_number  = models.CharField(max_length=100, blank=True)
    document_front   = models.FileField(upload_to="kyc/documents/", blank=True, null=True)
    document_back    = models.FileField(upload_to="kyc/documents/", blank=True, null=True)
    selfie           = models.FileField(upload_to="kyc/selfies/",   blank=True, null=True)
    submitted_at     = models.DateTimeField(null=True, blank=True)
    reviewed_at      = models.DateTimeField(null=True, blank=True)
    reviewed_by      = models.ForeignKey(User, on_delete=models.SET_NULL,
                                         null=True, blank=True,
                                         related_name="kyc_reviews")
    rejection_reason = models.TextField(blank=True)
    created_at       = models.DateTimeField(auto_now_add=True)
    updated_at       = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "KYC Profile"
        verbose_name_plural = "KYC Profiles"
        ordering            = ["-submitted_at", "-created_at"]

    def __str__(self):
        return f"KYC({self.user.username}) [{self.status}]"

    @property
    def is_approved(self) -> bool:
        return self.status == self.STATUS_APPROVED

    @property
    def is_pending(self) -> bool:
        return self.status == self.STATUS_PENDING


# Separate tables; Django discovers their migrations and permissions here.
from .aml_models import (  # noqa: E402, F401
    ComplianceAlert, ComplianceEntry, ComplianceRun, CountryRule, DueDiligence, AMLSource, AMLCheck, AMLProposal,
)


class ResidenceProof(models.Model):
    """One immutable submission per attempt. Identity verification is separate."""
    class State(models.TextChoices):
        PENDING = "pending", "En revisión"
        APPROVED = "approved", "Aprobado"
        REJECTED = "rejected", "Rechazado"

    profile = models.ForeignKey(KYCProfile, on_delete=models.PROTECT, related_name="residence_proofs")
    issued = models.DateField()
    valid_until = models.DateField()
    submitted_at = models.DateTimeField(auto_now_add=True)
    # Keep personal details and images out of public media, audit logs and list views.
    evidence = models.BinaryField(editable=False)
    state = models.CharField(max_length=10, choices=State.choices, default=State.PENDING)
    reviewer = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name="+")
    reviewed_at = models.DateTimeField(null=True)
    reason = models.CharField(max_length=24, blank=True)

    class Meta:
        verbose_name = "comprobante de domicilio"
        verbose_name_plural = "comprobantes de domicilio"
        ordering = ["-id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(valid_until__gte=models.F("issued")),
                                   name="residence_date_order"),
            models.CheckConstraint(
                condition=(models.Q(state="pending", reviewer=None, reviewed_at=None, reason="") |
                           (models.Q(reviewer__isnull=False, reviewed_at__isnull=False) &
                            (models.Q(state="approved", reason="") |
                             models.Q(state="rejected", reason__in=["unclear", "mismatch", "date"])))),
                name="residence_decision_fields"),
        ]

    def __str__(self):
        return f"Domicilio #{self.pk}"


# ─────────────────────────────────────────────────────────────────────────────
# Support Tickets
# ─────────────────────────────────────────────────────────────────────────────

class SupportTicket(models.Model):
    CATEGORY_DEPOSIT    = "deposit_issue"
    CATEGORY_WITHDRAWAL = "withdrawal_issue"
    CATEGORY_KYC        = "kyc_issue"
    CATEGORY_ACCOUNT    = "account_issue"
    CATEGORY_CHALLENGE  = "challenge_issue"
    CATEGORY_TRADING    = "trading_issue"
    CATEGORY_BUG        = "bug"
    CATEGORY_OTHER      = "other"

    CATEGORY_CHOICES = [
        (CATEGORY_DEPOSIT,    "Problema con depósito"),
        (CATEGORY_WITHDRAWAL, "Problema con retiro"),
        (CATEGORY_KYC,        "Verificación KYC"),
        (CATEGORY_ACCOUNT,    "Problema con cuenta"),
        (CATEGORY_CHALLENGE,  "Problema con challenge"),
        (CATEGORY_TRADING,    "Problema de trading"),
        (CATEGORY_BUG,        "Reporte de bug"),
        (CATEGORY_OTHER,      "Otro"),
    ]

    # CUSTOMER-SUPPORT-01A / Design Lock Correction 1 — STATUS_PENDING is
    # LEGACY ONLY: no new ticket may ever be created with it, and no
    # future transition may target it (only PENDING_CUSTOMER/
    # PENDING_SUPPORT are live destinations going forward). It is kept as
    # a real, valid choice — not silently dropped — because existing
    # rows may still carry it and must keep displaying/filtering
    # correctly. Existing rows are NOT rewritten by this block.
    STATUS_OPEN             = "open"
    STATUS_PENDING          = "pending"           # LEGACY ONLY — see above
    STATUS_PENDING_CUSTOMER = "pending_customer"
    STATUS_PENDING_SUPPORT  = "pending_support"
    STATUS_ESCALATED        = "escalated"
    STATUS_RESOLVED         = "resolved"
    STATUS_CLOSED           = "closed"

    STATUS_CHOICES = [
        (STATUS_OPEN,             "Abierto"),
        (STATUS_PENDING,          "En revisión (legacy)"),
        (STATUS_PENDING_CUSTOMER, "Esperando cliente"),
        (STATUS_PENDING_SUPPORT,  "Esperando soporte"),
        (STATUS_ESCALATED,        "Escalado a OPS"),
        (STATUS_RESOLVED,         "Resuelto"),
        (STATUS_CLOSED,           "Cerrado"),
    ]

    # Design Lock Correction 1 — pure data, no behavior: statuses that
    # must be treated as equivalent wherever transition-legality logic
    # is EVENTUALLY implemented (not in 01A — no state-machine/view code
    # exists yet). Legacy PENDING reads exactly like PENDING_SUPPORT;
    # nothing ever writes PENDING again, and nothing may transition INTO
    # PENDING from any state.
    PENDING_EQUIVALENT_STATUSES = frozenset({STATUS_PENDING, STATUS_PENDING_SUPPORT})

    PRIORITY_LOW    = "low"
    PRIORITY_NORMAL = "normal"
    PRIORITY_HIGH   = "high"
    PRIORITY_URGENT = "urgent"

    PRIORITY_CHOICES = [
        (PRIORITY_LOW,    "Baja"),
        (PRIORITY_NORMAL, "Normal"),
        (PRIORITY_HIGH,   "Alta"),
        (PRIORITY_URGENT, "Urgente"),
    ]

    user        = models.ForeignKey(User, on_delete=models.CASCADE, related_name="support_tickets")
    category    = models.CharField(max_length=30, choices=CATEGORY_CHOICES, default=CATEGORY_OTHER)
    subject     = models.CharField(max_length=200)
    message     = models.TextField()
    status      = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_OPEN, db_index=True)
    priority    = models.CharField(max_length=10, choices=PRIORITY_CHOICES, default=PRIORITY_NORMAL, db_index=True)
    admin_note  = models.TextField(blank=True)
    created_at  = models.DateTimeField(auto_now_add=True)
    updated_at  = models.DateTimeField(auto_now=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    # CUSTOMER-SUPPORT-01A — data foundation only. None of these fields
    # are written or read by any view/admin action yet (assignment UI is
    # 01B, escalation flow is 01D) — this block only prepares the
    # schema, additively, with zero visible behavior change.
    assigned_to = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="assigned_support_tickets",
    )
    assigned_at = models.DateTimeField(null=True, blank=True)

    escalated_to_ops  = models.BooleanField(default=False)
    escalated_at      = models.DateTimeField(null=True, blank=True)
    escalated_by      = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    escalation_reason = models.TextField(blank=True)

    first_response_at = models.DateTimeField(null=True, blank=True)
    closed_at         = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name        = "Support Ticket"
        verbose_name_plural = "Support Tickets"
        ordering            = ["-created_at"]
        permissions = [
            # MONEY-INTEGRITY-FIX-02 — marker-only permission for now.
            # Grantable to multiple agents (no singleton semantics, unlike
            # Owner Root / Ops Admin) via TreasuryHardenedUserAdmin's normal
            # user_permissions widget. Not yet checked anywhere — the
            # support panel that will enforce it is CUSTOMER-SUPPORT-01,
            # deliberately out of scope here.
            ("is_customer_support", "Is Customer Support agent"),
        ]

    def __str__(self):
        return f"Ticket #{self.pk} [{self.status}] {self.subject[:40]}"


def _support_attachment_upload_path(instance, filename):
    """
    Deterministic, per-ticket storage path. Never derives the stored
    name from the client-supplied filename beyond its extension — the
    original name is kept only as the `filename` metadata column for
    display, never trusted for storage (path traversal / collision
    avoidance). Matches the storage layout the Design Lock's secure
    download view (added in a later block, via secure_media.py) expects.
    """
    import os
    import uuid

    ext = os.path.splitext(filename)[1][:10]  # bounded, defensive
    return f"support_attachments/{instance.ticket_id}/{uuid.uuid4().hex}{ext}"


class SupportMessage(models.Model):
    """
    CUSTOMER-SUPPORT-01A — data foundation only. One row per message in
    a ticket's conversation thread. No view/admin action reads or
    writes this model yet — the customer/staff thread UI is 01C/01B.

    author_role is a SNAPSHOT of the author's permission_levels.py
    PermissionLevel (or CLIENT) at the moment the message was posted —
    never re-derived later, so history reads correctly even after
    someone's role changes afterward (same rationale
    ManualBalanceAdjustment uses for freezing before/after state rather
    than re-deriving it).

    visibility=INTERNAL rows must never be readable by the ticket's
    owning customer or emailed to them — that boundary is enforced by
    the (not-yet-built) query/view layer in 01B/01C, not by this model.
    """
    ROLE_OWNER   = "OWNER"
    ROLE_OPS     = "OPS"
    ROLE_SUPPORT = "SUPPORT"
    ROLE_CLIENT  = "CLIENT"
    ROLE_CHOICES = [
        (ROLE_OWNER,   "Owner"),
        (ROLE_OPS,     "Ops"),
        (ROLE_SUPPORT, "Support"),
        (ROLE_CLIENT,  "Client"),
    ]

    VISIBILITY_CUSTOMER = "CUSTOMER_VISIBLE"
    VISIBILITY_INTERNAL = "INTERNAL"
    VISIBILITY_CHOICES = [
        (VISIBILITY_CUSTOMER, "Customer visible"),
        (VISIBILITY_INTERNAL, "Internal only"),
    ]

    ticket      = models.ForeignKey(SupportTicket, on_delete=models.CASCADE, related_name="messages")
    author      = models.ForeignKey(User, on_delete=models.PROTECT, related_name="support_messages_authored")
    author_role = models.CharField(max_length=10, choices=ROLE_CHOICES)
    body        = models.TextField()
    visibility  = models.CharField(max_length=20, choices=VISIBILITY_CHOICES)
    created_at  = models.DateTimeField(auto_now_add=True)
    edited_at   = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"SupportMessage #{self.pk} ticket={self.ticket_id} [{self.visibility}]"


class SupportAttachment(models.Model):
    """
    CUSTOMER-SUPPORT-01A — data foundation only. No upload/download view
    exists yet (01E adds those, via a secure_media.py extension — Design
    Lock §J) — this model may only be created directly (tests/shell)
    until then.

    Invariant (Design Lock Correction 1 §2): if `message` is set, it
    MUST belong to the same `ticket` as this attachment. Enforced in
    clean() — this is PYTHON/DOMAIN-LAYER validation ONLY, NOT a
    database constraint: a SQL CHECK cannot span the join from
    message_id to that message's own ticket_id, so this invariant holds
    only for callers that run full_clean() before save(). Every future
    creation path (01E's upload view) MUST call full_clean() first — a
    bare .objects.create() would silently bypass this check.
    """
    ticket       = models.ForeignKey(SupportTicket, on_delete=models.CASCADE, related_name="attachments")
    message      = models.ForeignKey(
        SupportMessage, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="attachments",
    )
    uploaded_by  = models.ForeignKey(User, on_delete=models.PROTECT, related_name="support_attachments_uploaded")
    file         = models.FileField(upload_to=_support_attachment_upload_path)
    filename     = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100)
    size_bytes   = models.PositiveIntegerField()
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]

    def clean(self):
        super().clean()
        if self.message_id is not None and self.message.ticket_id != self.ticket_id:
            from django.core.exceptions import ValidationError
            raise ValidationError(
                "SupportAttachment.message must belong to the same ticket as the attachment."
            )

    def __str__(self):
        return f"SupportAttachment #{self.pk} ticket={self.ticket_id} file={self.filename}"


# ─────────────────────────────────────────────────────────────────────────────
# Funded payout request (H.1 foundation — H.2/H.3 add approval flows)
# ─────────────────────────────────────────────────────────────────────────────

class FundedPayoutRequest(models.Model):
    """
    User-initiated request to receive a funded-account profit payout.

    Lifecycle (H.1 creates; H.2/H.3 advance):
      pending    — created by user; no money moved yet
      approved   — admin approved; funded_account debited (H.2/H.3)
      processing — NowPayments batch in flight (FUNDED_INTERNAL only, H.3)
      completed  — payout delivered + cycle reset done
      rejected   — admin rejected; no funds moved
      failed     — NP payout failed; reversa executed (FUNDED_INTERNAL, H.3)
      cancelled  — user cancelled before approval; no funds moved

    Monetary snapshot (cycle_profit, trader_cut, broker_cut, balance_snapshot,
    initial_balance_snapshot) is frozen at request time and must never be updated.
    """

    ST_PENDING    = "pending"
    ST_APPROVED   = "approved"
    ST_PROCESSING = "processing"
    ST_COMPLETED  = "completed"
    ST_REJECTED   = "rejected"
    ST_FAILED     = "failed"
    ST_CANCELLED  = "cancelled"

    STATUS_CHOICES = [
        (ST_PENDING,    "Pending"),
        (ST_APPROVED,   "Approved"),
        (ST_PROCESSING, "Processing"),
        (ST_COMPLETED,  "Completed"),
        (ST_REJECTED,   "Rejected"),
        (ST_FAILED,     "Failed"),
        (ST_CANCELLED,  "Cancelled"),
    ]

    # ── Relations ─────────────────────────────────────────────────────────────
    enrollment     = models.ForeignKey(
        ChallengeEnrollment, on_delete=models.PROTECT, related_name="payout_requests",
    )
    funded_account = models.ForeignKey(
        TradingAccount, on_delete=models.PROTECT, related_name="payout_requests",
    )
    funded_config  = models.ForeignKey(
        FundedConfig, on_delete=models.PROTECT, related_name="payout_requests",
    )
    user = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="funded_payout_requests",
    )

    # ── Monetary snapshot — immutable after creation ──────────────────────────
    cycle_profit             = models.DecimalField(max_digits=12, decimal_places=2)
    trader_cut               = models.DecimalField(max_digits=12, decimal_places=2)
    broker_cut               = models.DecimalField(max_digits=12, decimal_places=2)
    profit_split_pct         = models.DecimalField(max_digits=5,  decimal_places=2)
    balance_snapshot         = models.DecimalField(max_digits=12, decimal_places=2)
    initial_balance_snapshot = models.DecimalField(max_digits=12, decimal_places=2)
    funded_type              = models.CharField(max_length=16)  # snapshot of FundedConfig.funded_type

    # ── Crypto destination — required for FUNDED_INTERNAL only ───────────────
    crypto_currency = models.CharField(max_length=20, blank=True, default="")
    wallet_address  = models.CharField(max_length=200, blank=True, default="")

    # ── Ledger/wallet references — filled by H.2 (FUNDED_SIM) / H.3 (FUNDED_INTERNAL) ──
    ledger_entry = models.OneToOneField(
        LedgerEntry, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="funded_payout_request",
    )
    wallet_credit_tx = models.OneToOneField(
        WalletTransaction, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="funded_payout_sim",
    )
    withdrawal_request = models.OneToOneField(
        WithdrawalRequest, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="funded_payout_internal",
    )

    # ── Cycle reset tracking — set only when status reaches completed ─────────
    cycle_reset_at = models.DateTimeField(null=True, blank=True)

    # ── Lifecycle ─────────────────────────────────────────────────────────────
    status      = models.CharField(
        max_length=12, choices=STATUS_CHOICES, default=ST_PENDING, db_index=True,
    )
    reviewed_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="reviewed_funded_payouts",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    admin_note  = models.TextField(blank=True, default="")

    # AUDIT-02 — institutional correlation id. Generated once at creation
    # (default=uuid.uuid4), never derived from this row's own pk, so every
    # BrokerAuditEvent produced across this payout's lifecycle (approved,
    # submitted to NowPayments, completed/failed via webhook — each a
    # separate HTTP request or Celery-triggered call) can be found with one
    # value. NULL on rows created before AUDIT-02 — deliberately not
    # backfilled; there is no trail to reconstruct for them.
    correlation_id = models.UUIDField(
        null=True, blank=True, default=uuid.uuid4, editable=False, db_index=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Funded Payout Request"
        verbose_name_plural = "Funded Payout Requests"
        ordering            = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "status"],  name="fpr_user_status_idx"),
            models.Index(fields=["enrollment"],       name="fpr_enrollment_idx"),
        ]
        # BBOOK-CLOSE-02 (F-01) — DB-level defense-in-depth, on top of the
        # existing select_for_update()+.exists() guard in
        # funded_payout_request_view. Active = ST_PENDING/ST_APPROVED/
        # ST_PROCESSING — the same set FASE A identified as "money not yet
        # fully settled." ST_COMPLETED/ST_REJECTED/ST_CANCELLED/ST_FAILED
        # are all terminal and must not block a new request.
        # Literal strings, not ST_PENDING/ST_APPROVED/ST_PROCESSING: a nested
        # Meta class cannot reference sibling class-body constants (Python
        # class bodies are not closures — confirmed via the same 4-line
        # repro used in BBOOK-CLOSE-01/ChallengeEnrollment). Values verified
        # against the ST_* constants above at the time this was written.
        constraints = [
            models.UniqueConstraint(
                fields=["enrollment"],
                condition=models.Q(status__in=["pending", "approved", "processing"]),
                name="fpr_one_active_request_per_enrollment",
            ),
        ]

    def __str__(self):
        return f"FundedPayoutRequest #{self.pk} {self.user} ${self.trader_cut} [{self.status}]"


# ─────────────────────────────────────────────
# Instrument Catalog (Bloque A — foundation only)
#
# Central, DB-backed registry of tradeable instruments. This model does NOT
# replace market_data/symbol_specs.py yet — that remains the single source of
# truth consumed by consumers.py, spread_engine.py, risk_engine.py, and
# exposure_engine.py. Instrument exists so the catalog can eventually be
# admin-managed; wiring it into the runtime is a separate, future block.
# ─────────────────────────────────────────────

class Instrument(models.Model):
    """Catalog entry describing one tradeable instrument's static specification."""

    ASSET_FOREX  = 'forex'
    ASSET_METAL  = 'metal'
    ASSET_ENERGY = 'energy'
    ASSET_CRYPTO = 'crypto'
    ASSET_INDEX  = 'index'
    ASSET_CLASS_CHOICES = [
        (ASSET_FOREX,  'Forex'),
        (ASSET_METAL,  'Metal'),
        (ASSET_ENERGY, 'Energy'),
        (ASSET_CRYPTO, 'Crypto'),
        (ASSET_INDEX,  'Index'),
    ]

    SPREAD_PIPS    = 'pips'
    SPREAD_POINTS  = 'points'
    SPREAD_PERCENT = 'percent'
    SPREAD_UNIT_CHOICES = [
        (SPREAD_PIPS,    'Pips'),
        (SPREAD_POINTS,  'Points'),
        (SPREAD_PERCENT, 'Percent'),
    ]

    PROVIDER_BINANCE = 'binance'
    PROVIDER_KRAKEN  = 'kraken'
    PROVIDER_FINNHUB = 'finnhub'
    PROVIDER_SIM     = 'sim'
    MARKET_DATA_PROVIDER_CHOICES = [
        (PROVIDER_BINANCE, 'Binance'),
        (PROVIDER_KRAKEN,  'Kraken'),
        (PROVIDER_FINNHUB, 'Finnhub'),
        (PROVIDER_SIM,     'Simulated'),
    ]

    MARGIN_LEVERAGE = 'leverage'
    MARGIN_PERCENT  = 'percent'
    MARGIN_MODE_CHOICES = [
        (MARGIN_LEVERAGE, 'Leverage-based'),
        (MARGIN_PERCENT,  'Fixed percentage'),
    ]

    PNL_STANDARD = 'STANDARD'
    PNL_INVERSE  = 'INVERSE'
    PNL_MODE_CHOICES = [
        (PNL_STANDARD, 'Standard (quote currency = account currency)'),
        (PNL_INVERSE,  'Inverse (quote currency differs, requires conversion)'),
    ]

    # ── Identity ──────────────────────────────────────────────────────────
    symbol       = models.CharField(max_length=12, unique=True, db_index=True,
                                     help_text="Compact ticker, e.g. 'EURUSD', 'BTCUSD'.")
    display_name = models.CharField(max_length=32,
                                     help_text="Human-readable form, e.g. 'EUR/USD'.")
    asset_class  = models.CharField(max_length=16, choices=ASSET_CLASS_CHOICES, db_index=True)

    base_currency  = models.CharField(max_length=8)
    quote_currency = models.CharField(max_length=8, default='USD')

    # ── Pricing ───────────────────────────────────────────────────────────
    pip_size       = models.DecimalField(max_digits=14, decimal_places=6, default=Decimal("0.0001"))
    tick_size      = models.DecimalField(max_digits=14, decimal_places=6, default=Decimal("0.00001"))
    price_decimals = models.PositiveSmallIntegerField(default=5)

    # ── Contract definition ──────────────────────────────────────────────
    lot_step      = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal("0.01"))
    min_lot       = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal("0.01"))
    max_lot       = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal("100.00"))
    contract_size = models.DecimalField(max_digits=16, decimal_places=4, default=Decimal("100000.0000"))

    # ── Execution costs ───────────────────────────────────────────────────
    default_spread      = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal("1.0000"),
                                               help_text="Typical spread, expressed in spread_unit.")
    spread_unit          = models.CharField(max_length=8, choices=SPREAD_UNIT_CHOICES, default=SPREAD_PIPS)
    commission_per_lot   = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    commission_pct        = models.DecimalField(max_digits=9, decimal_places=6, default=Decimal("0.000000"))

    # ── Margin ────────────────────────────────────────────────────────────
    max_leverage = models.PositiveIntegerField(default=100)
    margin_mode  = models.CharField(max_length=16, choices=MARGIN_MODE_CHOICES, default=MARGIN_LEVERAGE)
    pnl_mode     = models.CharField(max_length=16, choices=PNL_MODE_CHOICES, default=PNL_STANDARD)

    # ── Market-data routing ──────────────────────────────────────────────
    market_data_provider = models.CharField(max_length=16, choices=MARKET_DATA_PROVIDER_CHOICES,
                                              default=PROVIDER_SIM)
    provider_symbol       = models.CharField(max_length=32, blank=True, default='',
                                              help_text="Provider-specific symbol, e.g. 'FX:EURUSD', 'BTCUSDT'.")

    # ── Trading gate ──────────────────────────────────────────────────────
    trading_enabled = models.BooleanField(default=False, db_index=True)
    session         = models.CharField(max_length=32, blank=True, default='',
                                        help_text="Trading session hours, e.g. '24/5', '24/7'.")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['asset_class', 'symbol']
        verbose_name        = "Instrument"
        verbose_name_plural = "Instruments"
        indexes = [
            models.Index(fields=['asset_class', 'trading_enabled'], name='instr_class_enabled_idx'),
        ]

    def __str__(self):
        state = 'enabled' if self.trading_enabled else 'disabled'
        return f"{self.symbol} ({self.display_name}) [{self.asset_class}/{state}]"


class BrokerRiskLock(models.Model):
    """
    RISK-02 — singleton row used ONLY as a select_for_update() mutex to
    serialize broker-wide risk-limit evaluation (simulator/broker_risk.py)
    against new Position creation. Holds no business data — nothing here
    is ever read for its value, only locked.

    Exactly one row (id=1) exists, created by this migration's data step.
    Never create a second row; the whole point is a single, global
    contention point.

    Global lock order (see the module-level LOCK ORDER note in
    consumers.py, updated by RISK-02):

        BrokerRiskLock -> TradingAccount -> Position

    Acquired FIRST — before TradingAccount, before Position — by
    TradingConsumer._db_open_position_atomic (the only code path that
    both evaluates RISK-02 rules and opens a new Position). Never
    acquired by any close path (closing only ever reduces broker-wide
    exposure, so closes do not need to serialize against the risk gate)
    and never acquired AFTER TradingAccount/Position anywhere — doing so
    would invert the order and create a deadlock against this same path.

    RISK-03 — last_recreated_at is stamped (non-null) the moment the
    self-healing get_or_create() in _db_open_position_atomic finds the
    row MISSING and has to recreate it (normally only possible after a
    table truncation outside the normal migration flow — see the
    get_or_create() call site). Left null forever on a row that has only
    ever existed via the original migration seed. Read-only signal for
    simulator/broker_alerts.py's SYSTEM category — never cleared
    automatically, since its entire value is as a durable "this
    happened" marker for operators to investigate.
    """
    id = models.SmallIntegerField(primary_key=True, default=1)
    updated_at = models.DateTimeField(auto_now=True)
    last_recreated_at = models.DateTimeField(null=True, blank=True, default=None)

    def __str__(self):
        return f"BrokerRiskLock singleton (id={self.id})"


class BrokerAuditEvent(models.Model):
    """
    AUDIT-01 — the broker's institutional, cross-engine chronological
    audit trail. Append-only: rows are created by simulator/broker_audit.py
    and NEVER updated or deleted afterward — same discipline as
    BrokerLedger (BOOK-02) and AuditLog (Phase B).

    This is deliberately NOT a replacement for AuditLog (simulator/audit.py
    — HTTP-request-scoped security events: logins, deposits, withdrawals,
    admin panel actions) or for BrokerLedger (BOOK-02 — accounting rows
    with a Decimal amount) or for TradingViolation (risk_engine.py —
    per-account RiskRule breaches). Those three remain the systems of
    record for their own narrow domains. BrokerAuditEvent exists for
    everything those three don't cover: the trading/risk lifecycle events
    (position open/close, RISK-02 rejections, RISK-03 alerts becoming
    active) that, per AUDIT-01's FASE 1 audit, currently leave either no
    durable record at all or only a scrolling text log line.

    Categories, severities, actor types, and event_type constants are
    defined in simulator/broker_audit.py — this model stays a plain
    schema, exactly like BrokerRiskAlert (RISK-03) keeps its Severity/
    Category classes in broker_alerts.py rather than on the model.
    """
    event_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)

    # Classification (constants in simulator/broker_audit.py)
    event_type = models.CharField(max_length=80, db_index=True)   # e.g. "position.opened"
    category   = models.CharField(max_length=20, db_index=True)   # e.g. "TRADING"
    severity   = models.CharField(max_length=10, db_index=True)   # e.g. "INFO"

    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)

    # Who/what caused this event
    actor_type = models.CharField(max_length=20, db_index=True)   # e.g. "TRADER", "SYSTEM", "ADMIN"
    actor_id   = models.PositiveIntegerField(null=True, blank=True)

    # What it happened to — all optional, an event may touch any subset
    account = models.ForeignKey(
        TradingAccount, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    trade = models.ForeignKey(
        Trade, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    symbol = models.CharField(max_length=20, blank=True)

    # AUDIT-02 — Payments domain FKs. Optional, additive, same SET_NULL
    # discipline as account/trade above: deleting the underlying row nulls
    # the FK here, it never removes the historical event.
    funded_payout_request = models.ForeignKey(
        "FundedPayoutRequest", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    deposit = models.ForeignKey(
        "Deposit", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    # AUDIT-03 — Compliance domain. `user` is the SUBJECT of the event (the
    # KYCProfile owner), distinct from `actor_id` (who performed the action —
    # a staff PK, or absent for a TRADER self-service action). Needed because
    # KYC anchors to User, not TradingAccount — a user may have no
    # TradingAccount yet at KYC time. No FK to KYCProfile: volume is low
    # (2-3 events per user, ever) and events_for_user() already answers
    # "all compliance events for this user" without a second access path.
    user = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    # AUDIT-02 — institutional correlation id (see Deposit/FundedPayoutRequest
    # docstrings). Distinct from request_id below: request_id correlates
    # events within ONE HTTP request/Celery task; correlation_id correlates
    # every event belonging to the SAME business operation across however
    # many requests/tasks/webhooks it actually took. NULL for AUDIT-01-era
    # rows and for any event not yet wired to a correlation-bearing root
    # entity — never fabricated.
    correlation_id = models.UUIDField(null=True, blank=True, db_index=True)

    # AUDIT-02 — versions the shape of `metadata` for THIS event_type only
    # (same rationale as pricing_context.py's schema_version / broker_ledger
    # .py's _SCHEMA_VERSION) — not a version of the table or the engine as a
    # whole. Every event_type starts at 1; bump only when that specific
    # event_type's metadata shape changes in a future block.
    event_version = models.PositiveSmallIntegerField(default=1)

    description = models.CharField(max_length=240)
    metadata    = models.JSONField(default=dict, blank=True)

    source_module = models.CharField(max_length=80, blank=True)   # e.g. "simulator.consumers"
    request_id    = models.CharField(max_length=40, blank=True)   # present only when applicable

    class Meta:
        ordering = ["-timestamp", "-id"]
        get_latest_by = "timestamp"
        indexes = [
            models.Index(fields=["account", "-timestamp"], name="audit_evt_account_ts_idx"),
            models.Index(fields=["trade", "-timestamp"], name="audit_evt_trade_ts_idx"),
            models.Index(fields=["symbol", "-timestamp"], name="audit_evt_symbol_ts_idx"),
            models.Index(fields=["category", "-timestamp"], name="audit_evt_category_ts_idx"),
            models.Index(fields=["severity", "-timestamp"], name="audit_evt_severity_ts_idx"),
            models.Index(fields=["funded_payout_request", "-timestamp"], name="audit_evt_fpr_ts_idx"),
            models.Index(fields=["deposit", "-timestamp"], name="audit_evt_deposit_ts_idx"),
            models.Index(fields=["correlation_id"], name="audit_evt_correlation_idx"),
            models.Index(fields=["user", "-timestamp"], name="audit_evt_user_ts_idx"),
        ]

    def __str__(self):
        return f"[{self.severity}] {self.event_type} @ {self.timestamp:%Y-%m-%d %H:%M:%S}"


class BrokerAuditObservationLock(models.Model):
    """
    AUDIT-01 correction — singleton row used ONLY as a select_for_update()
    mutex to serialize the check-then-create dedup sequence in
    simulator/broker_audit.py's record_alert_event(). Holds no business
    data — nothing here is ever read for its value, only locked.

    Same pattern as BrokerRiskLock (RISK-02), reused deliberately rather
    than inventing a new mechanism: a plain existence check followed by
    a create (SELECT ... EXISTS then INSERT) has a TOCTOU race under
    concurrent callers (e.g. two Celery workers both picking up
    observe_broker_risk_alerts_task around the same tick) — two
    concurrent calls can each see "not recorded yet" and both insert,
    duplicating the observation. Holding this lock across the whole
    check+create sequence closes that race, exactly as BrokerRiskLock
    closes the equivalent race for RISK-02's broker-wide limit
    evaluation. A prior review of this codebase explicitly rejected a
    Redis/cache-only lock for this class of problem in favor of a small
    DB singleton — this follows that same precedent.

    Exactly one row (id=1) exists, created by this migration's data
    step. Never create a second row.
    """
    id = models.SmallIntegerField(primary_key=True, default=1)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"BrokerAuditObservationLock singleton (id={self.id})"


class RoutingDecision(models.Model):
    """
    BOOK-04a — Routing Decision Foundation.

    Persisted, historical record of a single Routing Engine decision —
    the immutable contract approved in FASE 3 of docs/BOOK_04_IMPLEMENTATION_PLAN.md.
    A decision is never recalculated after the fact (see FASE 2's
    persist-vs-recompute analysis): once written, a row here is a fact
    about what was decided at that moment, not a value a reader
    recomputes from current state.

    BOOK-04a was foundation only — zero integration with the Trading
    Engine. BOOK-04b (this block's sibling addition) wires the first real
    integration: `position` below, plus Position.routing_decision (the
    "principal" decision for a Position, set once, never overwritten by a
    netting merge). Trade.routing_decision — a verbatim copy of the
    principal decision, mirrored at close — is BOOK-04c, not yet added.

    Dual versioning (FASE 3): `engine_version` and `schema_version` are
    deliberately independent axes, same rationale as
    BrokerAuditEvent.event_version / pricing_context.py's SCHEMA_VERSION:
      - schema_version versions the SHAPE of `inputs_snapshot` for a
        given `reason_code` — bump when the captured input fields change.
      - engine_version versions the DECISION LOGIC that produced `book`/
        `reason_code` — bump when the routing algorithm itself changes,
        independent of whether the snapshot shape changed.

    `book` is a plain, open string (no `choices=` at the DB level) —
    same pattern as broker_audit.py's Category: adding a new book value
    in a future block never requires a migration. Constants live in
    simulator/routing_engine.py, not on this model.
    """
    decision_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)

    # The decision itself (constants in simulator/routing_engine.py)
    book        = models.CharField(max_length=20, db_index=True)   # e.g. "INTERNAL"
    reason_code = models.CharField(max_length=60, db_index=True)   # e.g. "TRIVIAL_INTERNAL_DEFAULT"
    reason_message = models.CharField(max_length=240, blank=True, default="")

    # Dual versioning — see class docstring.
    engine_version = models.PositiveSmallIntegerField(default=1)
    schema_version = models.PositiveSmallIntegerField(default=1)

    decided_at = models.DateTimeField(auto_now_add=True, db_index=True)

    # BOOK-04b — the Position this specific decision was taken for. Every
    # increment (a brand-new Position, or an order that merges into an
    # existing one via netting) gets its OWN RoutingDecision row linked
    # here — see Position.routing_decision for the separate "principal"
    # pointer that never changes across merges. on_delete=SET_NULL is not
    # a defensive default: Position rows are physically deleted at close
    # time (_db_close_position_atomic, consumers.py — converted into a
    # Trade, not archived), so this WILL fire on every real close. CASCADE
    # would silently destroy this evidence on every close — the same
    # destroy-evidence-on-legitimate-action bug already fixed twice
    # (KYC in AUDIT-03, 2FA in AUDIT-04a). With SET_NULL the row survives
    # intact; only its link to the now-gone Position is cleared.
    position = models.ForeignKey(
        "Position", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="routing_decisions",
    )

    # BOOK-04e — denormalized so a decision remains queryable by account
    # after the Position above is gone (SET_NULL fires on every real
    # close, see the docstring above). Set exactly once, at creation
    # time, in record_routing_decision() — never recalculated, never
    # updated afterwards, never backfilled for rows created before this
    # field existed (those keep account=None, an honest "predates
    # BOOK-04e" signal, same discipline as every other nullable field on
    # this model).
    account = models.ForeignKey(
        "TradingAccount", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="routing_decisions",
    )

    # Snapshot of the VALUES the decision was based on, not references to
    # them — same discipline as pricing_context.py — so the row remains
    # meaningful even if the underlying source data (e.g. TraderScore)
    # is later overwritten or deleted.
    inputs_snapshot = models.JSONField(default=dict, blank=True)

    # FASE 3 optional fields — all nullable, none populated by any real
    # flow yet (no external LP, no override UI exists in BOOK-04a..04f).
    external_reference = models.CharField(max_length=120, blank=True, default="")
    parent_decision = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="child_decisions",
    )
    override_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    override_reason = models.CharField(max_length=240, blank=True, default="")

    # Same institutional correlation semantics as BrokerAuditEvent.correlation_id
    # — NULL until a future block wires this to a correlation-bearing root
    # entity or a deterministic get-or-create key. Never fabricated here.
    correlation_id = models.UUIDField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ["-decided_at", "-id"]
        get_latest_by = "decided_at"
        indexes = [
            models.Index(fields=["book", "-decided_at"], name="routing_dec_book_ts_idx"),
            models.Index(fields=["reason_code", "-decided_at"], name="routing_dec_reason_ts_idx"),
            models.Index(fields=["correlation_id"], name="routing_dec_correlation_idx"),
        ]

    def __str__(self):
        return f"RoutingDecision[{self.book}] {self.reason_code} @ {self.decided_at:%Y-%m-%d %H:%M:%S}"


class LiquidityProvider(models.Model):
    """
    BOOK-05a — Liquidity Engine Foundation.

    Simulated liquidity provider profile — configuration, not a real
    connection. This project is a simulator (trx_sim): no code anywhere
    connects to a real LP, sends a real order externally, or settles
    real money against one. Staff-configured via the admin (plain CRUD,
    same pattern as BrokerSpreadConfig/Instrument) — not append-only,
    not audited, because it is configuration, not a recorded fact.

    enabled defaults to False — same "off until explicit activation"
    discipline as every flag in this project; a disabled provider is
    never selected by a future hedge-selection service (BOOK-05b).
    """
    name = models.CharField(max_length=80, unique=True)

    # JSONField, not ArrayField: ArrayField is Postgres-only and this
    # project runs SQLite in dev/test, Postgres in production (see
    # trx_simulator/settings.py) — ArrayField would break the local
    # suite outright. Same pattern already used twice in this project
    # for exactly this kind of data: AccountProduct.allowed_symbols,
    # TradingAccount.allowed_symbols_snapshot.
    symbols_covered = models.JSONField(default=list, blank=True)

    simulated_spread_markup_pips = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal("0.00"),
    )
    max_capacity_usd = models.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal("0.00"),
    )
    enabled = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"LiquidityProvider[{self.name}] enabled={self.enabled}"


class LiquidityInstrumentRule(models.Model):
    """Optional terms for DEMO shadow pricing and isolated rehearsals only."""
    provider = models.ForeignKey(LiquidityProvider, on_delete=models.CASCADE, related_name="instrument_rules")
    symbol = models.CharField("Instrumento", max_length=12)
    enabled = models.BooleanField("Disponible", default=True)
    spread_pips = models.DecimalField("Spread (pips)", max_digits=8, decimal_places=2)
    slippage_pips = models.DecimalField("Deslizamiento (pips)", max_digits=8, decimal_places=2, default=0)
    commission_usd = models.DecimalField("USD por lote", max_digits=12, decimal_places=4, default=0)
    capacity_usd = models.DecimalField("Tope por orden (USD)", max_digits=18, decimal_places=2)
    min_lots = models.DecimalField("Mín. lotes", max_digits=14, decimal_places=6, default=Decimal("0.01"))
    step_lots = models.DecimalField("Paso", max_digits=14, decimal_places=6, default=Decimal("0.01"))
    max_lots = models.DecimalField("Máx. lotes", max_digits=14, decimal_places=6)

    class Meta:
        verbose_name = "condición DEMO de liquidez"
        verbose_name_plural = "Condiciones por instrumento · solo simulación DEMO"
        constraints = [
            models.UniqueConstraint(fields=["provider", "symbol"], name="lp_rule_provider_symbol"),
            models.CheckConstraint(
                condition=models.Q(spread_pips__gte=0, slippage_pips__gte=0, commission_usd__gte=0,
                                   capacity_usd__gt=0, min_lots__gt=0, step_lots__gt=0,
                                   max_lots__gte=models.F("min_lots")),
                name="lp_rule_valid_limits",
            ),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError
        from market_data.symbol_specs import normalize_symbol
        from .demo_terms import DEMO_SYMBOLS
        self.symbol = normalize_symbol(self.symbol.strip()) if self.symbol else ""
        if self.symbol not in DEMO_SYMBOLS:
            raise ValidationError({"symbol": "Selecciona un instrumento admitido."})

    def __str__(self):
        return self.symbol


class LiquidityDecision(models.Model):
    """
    BOOK-05a — Liquidity Engine Foundation.

    Records a simulated hedge evaluation for a real Position/RoutingDecision
    — never a real hedge, never a real order, never a real LP interaction.
    Architectural rule (docs/BOOK_05_IMPLEMENTATION_PLAN.md, Principio
    rector, approved FASE 2): NEVER modify an existing RoutingDecision.
    Every simulation lives exclusively here, linked via `routing_decision`
    — a read-only FK. No code in this model, or anywhere in BOOK-05a,
    writes to RoutingDecision.

    No `account` field: routing_decision.account (BOOK-04e) is already a
    durable, denormalized pointer that survives Position being deleted at
    close (RoutingDecision itself is append-only, never deleted) — adding
    a second copy here would be redundant denormalization with no
    durability benefit, only a second field to keep in sync.

    No `parent_decision` here — no confirmed use case in BOOK-05a-05g for
    chaining simulations to each other (unlike RoutingDecision.parent_decision,
    which exists but has zero real callers since BOOK-04a — not replicated
    speculatively).

    Foundation only: BOOK-05a creates this table empty. The real writer
    (record_liquidity_decision(), BOOK-05c) and the calculation engine
    (evaluate_simulated_hedge()/select_simulated_provider(), BOOK-05b) do
    not exist yet — no uniqueness constraint is imposed here because the
    exact shape of that future writer call is not yet known; deferred to
    BOOK-05c, when the real writer exists.
    """
    decision_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)

    # The single, read-only point of contact with BOOK-04 — see class
    # docstring. SET_NULL, not CASCADE: RoutingDecision is append-only
    # and never deleted in normal operation, but if it ever were, the
    # simulation evidence here must survive, same discipline as every
    # other SET_NULL in this project.
    routing_decision = models.ForeignKey(
        "RoutingDecision", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="liquidity_decisions",
    )

    # SET_NULL, not CASCADE: LiquidityProvider is plain CRUD (staff can
    # delete a provider) — deleting it must never delete the historical
    # simulations made against it. Same destroy-evidence-on-legitimate-
    # action bug already fixed twice before in this project (KYC in
    # AUDIT-03, 2FA in AUDIT-04a).
    provider = models.ForeignKey(
        "LiquidityProvider", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="decisions",
    )

    # Operationally required SET_NULL, not defensive: Position rows are
    # physically deleted at close time (same fact already documented on
    # RoutingDecision.position) — this WILL fire on every real close.
    position = models.ForeignKey(
        "Position", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="liquidity_decisions",
    )

    # Denormalized, typed column — not read from position.symbol (SET_NULL
    # at close) or unpacked from inputs_snapshot — needs to be filtered/
    # indexed directly, same discipline already documented in BOOK-04's
    # "Consideraciones transversales" (typed column for anything filtered/
    # indexed, JSON only for opaque snapshots).
    symbol = models.CharField(max_length=12, db_index=True)

    exposure_usd = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    simulated_spread = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("0.00"))
    simulated_cost = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))

    # Snapshot of the VALUES the decision was based on, not references —
    # same discipline as RoutingDecision.inputs_snapshot.
    inputs_snapshot = models.JSONField(default=dict, blank=True)

    # Same dual-versioning rationale as RoutingDecision — present from
    # day one so a future BOOK-05b/05c algorithm change never needs a
    # migration to retrofit versioning onto already-written rows.
    engine_version = models.PositiveSmallIntegerField(default=1)
    schema_version = models.PositiveSmallIntegerField(default=1)

    decided_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-decided_at", "-id"]
        indexes = [
            models.Index(fields=["symbol", "-decided_at"], name="liquidity_dec_symbol_ts_idx"),
            models.Index(fields=["provider", "-decided_at"], name="liquidity_dec_provider_ts_idx"),
        ]

    def __str__(self):
        return f"LiquidityDecision[{self.symbol}] cost={self.simulated_cost} @ {self.decided_at:%Y-%m-%d %H:%M:%S}"


class LiquidityLedger(models.Model):
    """
    BOOK-05d — Liquidity Ledger Foundation.

    Records the simulated counterparty result a Liquidity Provider would
    have had, as a hedge, for one real closed Trade — the close-time
    mirror of what LiquidityDecision already captures at open-time
    (simulated_cost). Same relationship BrokerLedger.REV_COUNTERPARTY_PNL
    has to BrokerLedger's own open-time spread/commission rows, but for
    the simulated LP instead of the real broker.

    Never a row of BrokerLedger — a separate table, by design (FASE 2
    architecture decision), precisely so no real Sum('amount') can ever
    absorb simulated money by accident. Never modifies Trade,
    LiquidityDecision, RoutingDecision, or BrokerLedger — this model's
    own foundation (BOOK-05d.1) has no writer yet; when one is added
    (BOOK-05d.2), it only ever creates rows here.

    Append-only, same regime as RoutingDecision/LiquidityDecision/
    BrokerLedger — a close is a definitive, unrepeatable fact; a row
    here is never updated after creation.

    No `account` field — same reasoning already applied to
    LiquidityDecision in BOOK-05a: Trade.account is a solid, required FK
    (on_delete=CASCADE, never null), so source_trade.account is already
    a durable, direct path; a denormalized account field here would be
    redundant.

    Deliberately no UniqueConstraint and no get_or_create in its future
    writer (FASE 2 architectural decision, approved after verifying the
    three real close writers' own already_closed guard already makes a
    duplicate row for the same Trade unreachable in the current flow —
    same reasoning BrokerLedger's own writer documents as its "real
    guarantee", upstream of its own belt-and-suspenders constraint).
    """
    source_trade = models.ForeignKey(
        "Trade", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="liquidity_ledger",
    )
    liquidity_decision = models.ForeignKey(
        "LiquidityDecision", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="ledger_entries",
    )
    symbol = models.CharField(max_length=12, db_index=True)
    simulated_pnl = models.DecimalField(max_digits=18, decimal_places=2)
    meta = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["symbol", "-created_at"], name="liquidity_ledger_symbol_ts_idx"),
            # Shortened from "liquidity_ledger_decision_ts_idx" (32 chars)
            # to fit Django's 30-character index name limit (E034).
            models.Index(fields=["liquidity_decision", "-created_at"], name="liquidity_ledger_dec_ts_idx"),
        ]

    def __str__(self):
        return f"LiquidityLedger[{self.symbol}] pnl={self.simulated_pnl} @ {self.created_at:%Y-%m-%d %H:%M:%S}"


class DealingDeskDecision(models.Model):
    """
    BOOK-06a — Dealing Desk Foundation.

    Records the internal risk-treatment classification for a real
    Position/RoutingDecision — never a real hedge, never a real order,
    never any external LP interaction. Same architectural rule as
    LiquidityDecision (docs/BOOK_05_IMPLEMENTATION_PLAN.md, Principio
    rector, extended explicitly to BOOK-06 in its own FASE 0, approved
    2026-07-26): NEVER modify an existing RoutingDecision. Every
    classification lives exclusively here, linked via read-only FKs.
    `Book.ALL` (routing_engine.py) is untouched by this model — its only
    value remains `Book.INTERNAL`.

    is_simulated_hedge is a risk classification, not an event: it never
    represents a real hedge executed against a real liquidity provider —
    same "simulated_" naming discipline already used by
    LiquidityDecision.simulated_cost/simulated_spread and
    LiquidityLedger.simulated_pnl.

    routing_profile_snapshot captures the VALUE of
    TraderScore.routing_profile at the moment this decision was made —
    never a live reference, since routing_profile can change afterwards
    and this decision must remain an honest historical record of what
    was true when it was decided (same discipline as
    RoutingDecision/LiquidityDecision's own inputs_snapshot).

    No `inputs_snapshot` here (deliberately, approved during BOOK-06a's
    own design review): the decision engine that would populate it does
    not exist yet (BOOK-06b) — its exact shape is unknown today, so no
    field is added speculatively. Will be added, if a real need
    materializes, as an additive migration alongside the engine that
    writes it, never before.

    Foundation only: BOOK-06a creates this table empty. No writer, no
    engine, no integration with consumers.py/tasks.py/admin.py::force_close/
    broker_risk.py/broker_audit.py exists yet — those are BOOK-06b/06c
    and beyond. No uniqueness constraint is imposed here, same Option A
    precedent already closed in BOOK-05d (idempotency deferred until the
    real writer's call pattern is known).
    """
    decision_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)

    routing_decision = models.ForeignKey(
        "RoutingDecision", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="dealing_desk_decisions",
    )
    position = models.ForeignKey(
        "Position", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="dealing_desk_decisions",
    )
    liquidity_decision = models.ForeignKey(
        "LiquidityDecision", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="dealing_desk_decisions",
    )

    symbol = models.CharField(max_length=12, db_index=True)
    is_simulated_hedge = models.BooleanField(default=False)
    routing_profile_snapshot = models.CharField(max_length=20, db_index=True)

    engine_version = models.PositiveSmallIntegerField(default=1)
    schema_version = models.PositiveSmallIntegerField(default=1)

    decided_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-decided_at", "-id"]
        indexes = [
            models.Index(fields=["symbol", "-decided_at"], name="ddesk_dec_symbol_ts_idx"),
            models.Index(fields=["routing_decision", "-decided_at"], name="ddesk_dec_routing_ts_idx"),
        ]

    def __str__(self):
        return (
            f"DealingDeskDecision[{self.symbol}] "
            f"is_simulated_hedge={self.is_simulated_hedge} "
            f"@ {self.decided_at:%Y-%m-%d %H:%M:%S}"
        )


# ─────────────────────────────────────────────
# FIX-02A.1 — Payout Safety & Provider Abstraction Foundation
#
# WithdrawalRequest = the economic obligation (unchanged, see that class's
# own docstring). PayoutAttempt = one concrete attempt to settle that
# obligation through a provider. 1 WithdrawalRequest : N PayoutAttempt.
#
# This model is purely additive foundation — no provider is integrated
# yet (FIX-02A.2), admin/views/callback are not rewired to use it yet
# (FIX-02A.3), and there is no reconciliation service yet (FIX-02A.4).
# See "FIX-02A — Design Lock Correction Final" for the full rationale.
# ─────────────────────────────────────────────

# Module-level (not class-level) so Meta.constraints' condition=Q(...) can
# see it — a nested Meta class body cannot resolve names from the outer
# class's own body, only module-level and its own names.
_PAYOUT_ATTEMPT_NON_TERMINAL_STATUSES = ("created", "submitted", "processing", "unknown")
_PAYOUT_ATTEMPT_TERMINAL_STATUSES     = ("completed", "failed")


class PayoutAttempt(models.Model):
    """
    One concrete attempt to pay out a WithdrawalRequest through a provider.

    Status semantics (provider-agnostic — see payout_state_machine.py for
    the authoritative transition table):
      CREATED    — logical starting point. Never durably committed on its
                   own in the normal flow: create_and_submit_payout_attempt()
                   inserts the row already as SUBMITTED in one write, so no
                   other process ever observes a row sitting at CREATED.
                   Kept in the enum for state-machine completeness and for
                   a future provider whose validation step genuinely takes
                   time before submission.
      SUBMITTED  — persisted BEFORE any outbound network call. Means "we
                   cannot prove the provider did NOT receive this" — never
                   "the provider received it". This is the deliberately
                   conservative point-of-no-return marker that lets a crash
                   at any point during/after the network call still find
                   pre-existing evidence in the DB.
      PROCESSING — provider acknowledged receipt (HTTP 2xx + a reference).
      UNKNOWN    — our own code caught a timeout/connection/parse error
                   AFTER submitted_at was already committed. Never treated
                   as FAILED. Same operational handling as a SUBMITTED row
                   that has gone stale past an age threshold (see the
                   reconciliation service, FIX-02A.4 — not built here).
      COMPLETED  — terminal, confirmed success.
      FAILED     — terminal, confirmed failure (by callback or by explicit
                   human reconciliation with evidence — never automatic
                   from UNKNOWN, never automatic from a timeout).

    Invariants enforced at the DB level (see Meta.constraints):
      - idempotency_key is globally unique.
      - (withdrawal_request, attempt_number) is unique.
      - At most one NON-terminal PayoutAttempt (CREATED/SUBMITTED/
        PROCESSING/UNKNOWN) may exist per withdrawal_request at a time —
        a partial unique index, condition=Q(status__in=NON_TERMINAL_STATUSES).

    Never touches Wallet directly. Creating or transitioning a
    PayoutAttempt never calls credit_wallet()/debit_wallet() and never
    creates a WalletTransaction — the wallet was already debited once,
    at WithdrawalRequest creation time, and refunds (future blocks) only
    ever happen through credit_wallet(TX_CORRECTION) triggered by a
    CONFIRMED FAILED, never from here.
    """

    STATUS_CREATED    = "created"
    STATUS_SUBMITTED  = "submitted"
    STATUS_PROCESSING = "processing"
    STATUS_COMPLETED  = "completed"
    STATUS_FAILED     = "failed"
    STATUS_UNKNOWN    = "unknown"

    STATUS_CHOICES = [
        (STATUS_CREATED,    "Created"),
        (STATUS_SUBMITTED,  "Submitted"),
        (STATUS_PROCESSING, "Processing"),
        (STATUS_COMPLETED,  "Completed"),
        (STATUS_FAILED,     "Failed"),
        (STATUS_UNKNOWN,    "Unknown"),
    ]

    NON_TERMINAL_STATUSES = _PAYOUT_ATTEMPT_NON_TERMINAL_STATUSES
    TERMINAL_STATUSES     = _PAYOUT_ATTEMPT_TERMINAL_STATUSES

    withdrawal_request = models.ForeignKey(
        "WithdrawalRequest", on_delete=models.PROTECT,
        related_name="payout_attempts",
    )

    provider       = models.CharField(max_length=32)
    attempt_number = models.PositiveIntegerField()
    idempotency_key = models.CharField(max_length=128, unique=True)

    # Provider references — populated only once the provider acknowledges
    # (PROCESSING). Empty string, not null, mirrors WithdrawalRequest's own
    # np_batch_id/np_payout_id convention.
    provider_reference = models.CharField(max_length=100, blank=True, default="", db_index=True)
    provider_batch_id  = models.CharField(max_length=100, blank=True, default="", db_index=True)

    # FIX-02A.4 — durable external identity PREPARED to be sent to the
    # provider (as opposed to idempotency_key, which is internal-only —
    # never sent to, never recognized by, any provider; see that field's
    # own docstring). Persisted at creation time, immutable afterward.
    # Deliberately a SEPARATE field/semantics from idempotency_key even
    # though it is generated from the same deterministic string by
    # default — a future adapter that needs a different external format
    # (length/charset constraints, provider-issued UUID, etc.) writes
    # its own value here without ever touching idempotency_key. Empty
    # for every row created before this field existed, and for any
    # provider whose adapter never populates it (NowPayments today never
    # sends it — capabilities["supports_external_idempotency"] is False).
    # ALWAYS scoped by `provider` in lookups — see the partial unique
    # constraint below: the same request_id string is a different
    # external instruction under a different provider.
    provider_request_id = models.CharField(max_length=128, blank=True, default="", db_index=True)

    # What we asked for — immutable once created, never overwritten by a
    # provider response (that goes in provider_amount instead).
    requested_amount_usd = models.DecimalField(max_digits=12, decimal_places=2)
    requested_asset      = models.CharField(max_length=20)
    requested_network     = models.CharField(max_length=20, blank=True, default="")
    destination_address  = models.CharField(max_length=200)

    # What the provider confirmed — null until acknowledged.
    provider_amount = models.DecimalField(max_digits=24, decimal_places=10, null=True, blank=True)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_CREATED, db_index=True)

    submitted_at    = models.DateTimeField(null=True, blank=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    completed_at    = models.DateTimeField(null=True, blank=True)
    failed_at       = models.DateTimeField(null=True, blank=True)

    # WITHDRAWAL-E2E-02C — set the moment NowPayments' own Verify Payout
    # endpoint (POST /v1/payout/{batch_id}/verify) confirms the provider-
    # side 2FA code, via payout_orchestrator.submit_payout_verification().
    # Never holds the code itself — only the fact and moment of a
    # confirmed verification. Deliberately NOT a new PayoutAttempt.status
    # value (see WITHDRAWAL-E2E-02C design report §F/G): status==PROCESSING
    # already correctly represents "in flight, no terminal confirmation
    # yet" whether or not provider-side verification is pending — this
    # field only adds the one new, auditable fact ("did we already verify
    # this batch") the admin UI needs to decide whether to show the
    # Verify action, without touching ALLOWED_TRANSITIONS or
    # derive_withdrawal_status() at all.
    verified_at     = models.DateTimeField(null=True, blank=True)

    # WITHDRAWAL-E2E-02G — set ONLY at the moment this attempt actually
    # reaches STATUS_COMPLETED from real terminal provider evidence
    # (webhook FINISHED or reconciliation GET FINISHED), from that same
    # evidence's own payload — never from provider_amount (the pre-send
    # estimate) and never from anything create_payout()/verify_payout()
    # returned on their own. Both stay null for every other status,
    # including a normal in-flight PROCESSING attempt.
    confirmed_amount = models.DecimalField(max_digits=24, decimal_places=10, null=True, blank=True)
    tx_hash          = models.CharField(max_length=128, blank=True, default="")

    last_error          = models.TextField(blank=True, default="")
    raw_provider_status  = models.CharField(max_length=40, blank=True, default="")

    reconciliation_checked_at = models.DateTimeField(null=True, blank=True)
    reconciled_at              = models.DateTimeField(null=True, blank=True)

    # Both set together by create_and_submit_payout_attempt() today (CREATED
    # and SUBMITTED happen in the same call) — kept as separate fields for a
    # future async submission flow where they could diverge.
    created_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="created_payout_attempts",
    )
    submitted_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="submitted_payout_attempts",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["withdrawal_request", "status"], name="pa_wr_status_idx"),
            models.Index(fields=["created_at"], name="pa_created_at_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["withdrawal_request", "attempt_number"],
                name="pa_unique_wr_attempt_number",
            ),
            models.UniqueConstraint(
                fields=["withdrawal_request"],
                condition=models.Q(status__in=_PAYOUT_ATTEMPT_NON_TERMINAL_STATUSES),
                name="pa_one_active_attempt_per_wr",
            ),
            # FIX-02A.4 — namespaced by provider, NOT globally unique:
            # provider="nowpayments", request_id="123" and
            # provider="our_treasury", request_id="123" are different
            # external instructions and must be allowed to coexist.
            models.UniqueConstraint(
                fields=["provider", "provider_request_id"],
                condition=~models.Q(provider_request_id=""),
                name="pa_unique_provider_request_id",
            ),
        ]

    def __str__(self):
        return (
            f"PayoutAttempt #{self.id} wr={self.withdrawal_request_id} "
            f"attempt={self.attempt_number} provider={self.provider} [{self.status}]"
        )


class PayoutWebhookEvent(models.Model):
    """
    FIX-02A.4 — durable, provider-agnostic inbox for every HMAC-valid
    payout webhook event, not just ones that fail to correlate.

    Written by views.py::withdraw_payout_callback for EVERY event
    parsed out of a signature-verified webhook body (Design Lock: "no
    persistir primero y verificar HMAC después — HMAC siempre primero"
    — an invalid signature never reaches this model at all). Whether
    the event correlates immediately (the common case) or not, it is
    persisted BEFORE correlation is attempted — closing the crash
    window between "we verified this is a real provider event" and
    "we finished applying it" that existed before this block (a webhook
    that WOULD have correlated, but whose process died mid-request, was
    previously lost exactly like an orphan).

    correlation_status:
      PENDING        — not yet resolved (or resolved but the transition
                        hasn't been confirmed applied yet — see
                        process_webhook_event() in payout_orchestrator.py).
                        Eligible for periodic automatic replay.
      RESOLVED       — the underlying financial transition (or explicit
                        no-op — Funded/legacy/Ambiguous paths, or a
                        genuinely already-terminal PayoutAttempt) has
                        been confirmed APPLIED. Set only by
                        process_webhook_event() AFTER the authoritative
                        handler returns successfully — never before.
      MANUAL_REVIEW  — automatic replay paused after
                        settings.PAYOUT_WEBHOOK_MAX_AUTO_RETRIES.
                        Means ONLY "stop auto-retrying" — still durable,
                        still visible, still replayable if re-queued,
                        NEVER purged, NEVER treated as resolved/ignored.

    PENDING and MANUAL_REVIEW rows are NEVER purged by any retention
    job, regardless of age — only RESOLVED rows, older than
    settings.PAYOUT_WEBHOOK_EVENT_RESOLVED_RETENTION_DAYS, are ever
    cleanup-eligible (Design Lock — "UNRESOLVED VALID FINANCIAL EVENTS
    MUST NOT BE LOST").

    Provider-agnostic by construction: no NowPayments-specific field or
    status name anywhere in this model — raw_status/raw_payload carry
    whatever the concrete provider sent, verbatim.
    """
    STATUS_PENDING       = "pending"
    STATUS_RESOLVED       = "resolved"
    STATUS_MANUAL_REVIEW  = "manual_review"

    STATUS_CHOICES = [
        (STATUS_PENDING,      "Pending"),
        (STATUS_RESOLVED,     "Resolved"),
        (STATUS_MANUAL_REVIEW, "Manual Review"),
    ]

    provider            = models.CharField(max_length=32)
    # Deterministic fingerprint of (provider, refs, status, canonical
    # payload) — see payout_providers.py::compute_webhook_event_fingerprint().
    # NEVER derived from a local timestamp (must survive redelivery,
    # restarts, multiple workers). unique=True is what makes durable
    # inbox insertion race-safe (create + IntegrityError -> fetch).
    event_fingerprint    = models.CharField(max_length=64, unique=True)

    provider_reference   = models.CharField(max_length=100, blank=True, default="", db_index=True)
    provider_batch_id    = models.CharField(max_length=100, blank=True, default="", db_index=True)
    provider_request_id  = models.CharField(max_length=128, blank=True, default="", db_index=True)

    raw_status         = models.CharField(max_length=40, blank=True, default="")
    # Already-normalized PayoutAttempt.STATUS_* value (computed once by
    # the adapter's parse_webhook(), same as ProviderPayoutEvent.normalized_status)
    # — stored so replay can reconstruct the event without re-deriving
    # provider-specific raw-status mappings.
    normalized_status  = models.CharField(max_length=20, blank=True, default="")
    raw_payload        = models.JSONField(default=dict, blank=True)

    received_at = models.DateTimeField(auto_now_add=True)

    correlation_status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True,
    )
    # PROTECT — resolving/replaying must never be able to silently lose
    # the link to the PayoutAttempt it ultimately affected, and deleting
    # a PayoutAttempt is already blocked everywhere else in this system.
    correlated_attempt = models.ForeignKey(
        "PayoutAttempt", null=True, blank=True, on_delete=models.PROTECT,
        related_name="webhook_events",
    )

    retry_count    = models.PositiveIntegerField(default=0)
    next_retry_at  = models.DateTimeField(null=True, blank=True, db_index=True)
    last_error      = models.TextField(blank=True, default="")

    resolved_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-received_at"]
        indexes = [
            models.Index(fields=["provider", "correlation_status"], name="pwe_provider_status_idx"),
            models.Index(fields=["provider_reference"], name="pwe_provider_reference_idx"),
            models.Index(fields=["provider_batch_id"], name="pwe_provider_batch_idx"),
            models.Index(fields=["correlation_status", "next_retry_at"], name="pwe_status_next_retry_idx"),
        ]

    def __str__(self):
        return (
            f"PayoutWebhookEvent #{self.id} provider={self.provider} "
            f"ref={self.provider_reference or self.provider_batch_id or '(none)'} "
            f"[{self.correlation_status}]"
        )


class PaymentWebhookEvent(models.Model):
    """
    BROKER-ECONOMICS-04C.3 — durable, immutable inbox for every signature-
    valid, JSON-parseable inbound PAYMENT (deposit/challenge) webhook
    event. The payment-side counterpart to PayoutWebhookEvent, deliberately
    smaller: this is evidence capture only, never a processing/correlation
    engine — no correlation_status, no retry machinery, no linkage FK.

    Written by views.py::deposit_callback for every event that has already
    passed HMAC-SHA512 verification and successfully parsed as JSON — an
    invalid signature or malformed body never reaches this model, same
    Design Lock discipline PayoutWebhookEvent already documents for
    itself ("HMAC siempre primero"). Written BEFORE the Deposit lookup, so
    an unrecognized/orphan payment_id is preserved rather than lost, and
    BEFORE the existing transaction.atomic() block that credits the
    Wallet/activates a challenge — a later rollback in that block can
    never erase evidence already durably captured here.

    raw_payload is the complete parsed JSON payload NowPayments sent
    (the output of json.loads(request.body)) — not a byte-for-byte
    capture of the raw HTTP body itself, which this model does not store.

    Zero economic semantics: this model has no fee/cost field of any
    kind. A `fee` key, if NowPayments ever includes one, is preserved
    exactly as parsed inside raw_payload — never inspected, interpreted,
    or promoted into any BrokerLedger row by this model or its writer.
    """
    provider           = models.CharField(max_length=32, default="nowpayments")
    # Deterministic fingerprint of (provider, payment_id, order_id,
    # payment_status, canonical raw_payload) — see
    # payment_webhook_inbox.py::_compute_fingerprint(). NEVER derived
    # from a local timestamp. unique=True makes durable inbox insertion
    # race-safe (create + IntegrityError -> fetch), same pattern already
    # certified for PayoutWebhookEvent.event_fingerprint. Content-based,
    # NOT payment_id-based — the same payment_id legitimately recurs
    # across its lifecycle (waiting -> confirming -> finished), and each
    # distinct delivery deserves its own row.
    event_fingerprint  = models.CharField(max_length=64, unique=True)
    payment_id         = models.CharField(max_length=64, blank=True, default="", db_index=True)
    order_id           = models.CharField(max_length=64, blank=True, default="", db_index=True)
    payment_status     = models.CharField(max_length=40, blank=True, default="")
    raw_payload        = models.JSONField(default=dict, blank=True)
    received_at        = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-received_at"]

    def __str__(self):
        return (
            f"PaymentWebhookEvent #{self.id} provider={self.provider} "
            f"payment_id={self.payment_id or '(none)'} status={self.payment_status or '(none)'}"
        )


class ProviderCostRecord(models.Model):
    """
    BROKER-ECONOMICS-04C.4 — normalized, provider-agnostic evidence of a
    provider/network/payment processing cost. Represents NORMALIZED
    PROVIDER COST EVIDENCE only. It is NOT client fee revenue, NOT a
    Wallet movement, NOT Treasury balance, NOT customer principal, and
    NOT BrokerLedger itself.

    Populated exclusively by provider_cost_inbox.py::
    capture_provider_cost_candidate(), from a ProviderCostCandidate an
    adapter (provider_cost_adapters.py) produced by interpreting
    PaymentWebhookEvent/PayoutWebhookEvent evidence. Never written
    directly by an adapter, a view, or any other caller.

    Immutable after creation — never UPDATE'd, matching BrokerLedger's
    own "Additive only" convention. A provider correction is represented
    as a NEW row (`corrects` pointing at the row it supersedes), never a
    mutation of an existing one.

    Whether a row has ever become a booked BrokerLedger expense is
    derived entirely from BrokerLedger.source_provider_cost (a reverse
    lookup) — this model carries no "posted" boolean of its own, the
    same pattern ChallengeEnrollment/WithdrawalRequest/FundedPayoutRequest
    already use for their own revenue writers.

    The booking gate (provider_cost_economics.py, the ONLY module that
    may ever read this model to create a BrokerLedger row):
        quality == ACTUAL AND is_final == True AND usd_value IS NOT NULL
    ESTIMATED and UNKNOWN are captured, queryable, staff-visible — and
    structurally unbookable. A usd_value == 0.00 ACTUAL+final row is a
    legitimate confirmed zero, fully distinct from UNKNOWN, but — matching
    challenge_revenue.py/funded_economics.py's own "never write a $0.00
    BrokerLedger row" convention — produces no ledger entry on its own
    (a correction's delta may still be non-zero even when its own
    usd_value is exactly 0.00 — see provider_cost_economics.py).
    """
    OP_DEPOSIT    = 'DEPOSIT'
    OP_WITHDRAWAL = 'WITHDRAWAL'
    OP_OTHER      = 'OTHER'
    OPERATION_TYPE_CHOICES = [
        (OP_DEPOSIT,    'Deposit'),
        (OP_WITHDRAWAL, 'Withdrawal'),
        (OP_OTHER,      'Other'),
    ]

    COST_PROVIDER_SERVICE = 'PROVIDER_SERVICE'
    COST_NETWORK          = 'NETWORK'
    COST_CONVERSION_FX    = 'CONVERSION_FX'
    COST_OTHER            = 'OTHER'
    COST_TYPE_CHOICES = [
        (COST_PROVIDER_SERVICE, 'Provider Service Fee'),
        (COST_NETWORK,          'Network Fee'),
        (COST_CONVERSION_FX,    'Conversion / FX'),
        (COST_OTHER,            'Other'),
    ]

    QUALITY_ACTUAL    = 'ACTUAL'
    QUALITY_ESTIMATED = 'ESTIMATED'
    QUALITY_UNKNOWN   = 'UNKNOWN'
    QUALITY_CHOICES = [
        (QUALITY_ACTUAL,    'Actual'),
        (QUALITY_ESTIMATED, 'Estimated'),
        (QUALITY_UNKNOWN,   'Unknown'),
    ]

    provider           = models.CharField(max_length=32)
    operation_type     = models.CharField(max_length=12, choices=OPERATION_TYPE_CHOICES)
    cost_type          = models.CharField(max_length=20, choices=COST_TYPE_CHOICES)
    provider_reference = models.CharField(max_length=100, blank=True, default="", db_index=True)

    # Evidence linkage — typed nullable FKs, not GenericForeignKey (zero
    # precedent for GFK/ContentType anywhere in this codebase). Mirrors
    # BrokerLedger's own source_challenge_enrollment/source_withdrawal/
    # source_funded_payout pattern. Neither PaymentWebhookEvent nor
    # PayoutWebhookEvent is modified by this field — the dependency runs
    # only this direction.
    source_payment_webhook_event = models.ForeignKey(
        'PaymentWebhookEvent', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='provider_cost_records',
    )
    source_payout_webhook_event = models.ForeignKey(
        'PayoutWebhookEvent', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='provider_cost_records',
    )

    # Original provider-currency amount/currency — preserved verbatim,
    # never overwritten by a USD conversion. Same precision convention
    # as Deposit.pay_amount (crypto-precision capable).
    amount   = models.DecimalField(max_digits=24, decimal_places=10)
    currency = models.CharField(max_length=20)
    # USD economic value — populated ONLY when the evidence itself
    # carries an authoritative USD figure for this exact cost. NULL is a
    # common, legitimate state (never fabricated via a fetched/invented
    # FX rate — see provider_cost_adapters.py).
    usd_value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

    quality  = models.CharField(max_length=10, choices=QUALITY_CHOICES)
    is_final = models.BooleanField(default=False)

    # When the provider says this cost occurred (from evidence) — distinct
    # from received_at (when Money Broker normalized/captured it).
    occurred_at = models.DateTimeField()
    received_at = models.DateTimeField(auto_now_add=True)

    # Deterministic content fingerprint — see provider_cost_inbox.py::
    # _compute_fingerprint(). unique=True makes durable-inbox insertion
    # race-safe (create + IntegrityError -> fetch), the same pattern
    # already certified for PaymentWebhookEvent/PayoutWebhookEvent.
    cost_fingerprint = models.CharField(max_length=64, unique=True)

    # Append-only correction chain. A provider correction is new evidence
    # producing a NEW row with `corrects` set to the row it supersedes —
    # the original row is never edited or deleted.
    corrects = models.ForeignKey(
        'self', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='corrected_by',
    )

    # Bounded, adapter-produced normalization detail only (e.g. which raw
    # fee sub-field was read) — never the full raw payload duplicated.
    meta = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['-received_at']

    def __str__(self):
        return (
            f"ProviderCostRecord #{self.id} provider={self.provider} "
            f"{self.operation_type}/{self.cost_type} quality={self.quality} "
            f"usd_value={self.usd_value}"
        )


class LastKnownMarketPrice(models.Model):
    """
    GOLDEN-WEEKEND-RISK-01 — durable last-good market price, one row per
    symbol. Written only from a validated live tick (see
    market_data/feeds.py::FeedManager._update_price_state, the single
    choke point every provider's tick already passes through) — never a
    synthetic/simulated price, never a broker execution price, never
    backfilled or inferred. Survives a Redis restart; the 60s Redis
    price cache remains the hot/live path and is untouched by this model.

    Read by simulator/broker_exposure.py ONLY when the symbol's market
    session is officially MARKET_CLOSED (via
    market_data.sessions.service.evaluate_market_session_for_symbol) —
    never as a generic fallback for a live feed failure during open
    market hours. See docs Design Lock GOLDEN-WEEKEND-RISK-01.
    """

    VALID_SOURCES = ("massive", "binance", "kraken", "finnhub")

    symbol      = models.CharField(max_length=12, unique=True, db_index=True)
    bid         = models.DecimalField(max_digits=18, decimal_places=6)
    ask         = models.DecimalField(max_digits=18, decimal_places=6)
    mid         = models.DecimalField(max_digits=18, decimal_places=6)
    source      = models.CharField(max_length=16)
    observed_at = models.DateTimeField()
    updated_at  = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"LastKnownMarketPrice({self.symbol})={self.mid} source={self.source} observed_at={self.observed_at}"


# ─────────────────────────────────────────────
# WITHDRAWAL-SECURITY-EXTENSION-01
# ─────────────────────────────────────────────

_WOTP_NON_TERMINAL_STATUSES = ("pending", "verified")


class WithdrawalEmailOTPChallenge(models.Model):
    """
    Email one-time-code challenge, gating either a new withdrawal request
    (purpose=WITHDRAWAL) or a new/changed withdrawal wallet address
    (purpose=ADDRESS_CHANGE) — Design Lock section C.

    The WITHDRAWAL payload (amount/withdraw_all/asset/network/wallet_address)
    is congealed here at creation time. The WithdrawalRequest created after a
    successful verification uses EXACTLY these frozen values — never data
    re-read from the verification POST. No money moves while only a
    challenge exists: debit_wallet() only runs after verification succeeds
    (see withdraw_otp_verify_view), so an expired/locked/abandoned challenge
    needs no refund logic at all.

    code_hash is sha256(code) — NEVER the plaintext code (same primitive
    already used identically at auth_password_views.py for one-time
    password-reset tokens). Verified with hmac.compare_digest (constant-time).
    """
    PURPOSE_WITHDRAWAL     = "WITHDRAWAL"
    PURPOSE_ADDRESS_CHANGE = "ADDRESS_CHANGE"
    PURPOSE_CHOICES = [
        (PURPOSE_WITHDRAWAL,     "Withdrawal"),
        (PURPOSE_ADDRESS_CHANGE, "Address Change"),
    ]

    STATUS_PENDING  = "pending"
    STATUS_VERIFIED = "verified"
    STATUS_USED     = "used"
    STATUS_EXPIRED  = "expired"
    STATUS_LOCKED   = "locked"
    STATUS_CHOICES = [
        (STATUS_PENDING,  "Pending"),
        (STATUS_VERIFIED, "Verified"),
        (STATUS_USED,     "Used"),
        (STATUS_EXPIRED,  "Expired"),
        (STATUS_LOCKED,   "Locked"),
    ]

    NON_TERMINAL_STATUSES = _WOTP_NON_TERMINAL_STATUSES

    user   = models.ForeignKey(User, on_delete=models.CASCADE, related_name="withdrawal_otp_challenges")
    purpose = models.CharField(max_length=20, choices=PURPOSE_CHOICES)

    # Congealed WITHDRAWAL payload (blank/zero for purpose=ADDRESS_CHANGE)
    amount_usd     = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    withdraw_all   = models.BooleanField(default=False)
    asset          = models.CharField(max_length=10)
    network        = models.CharField(max_length=20)
    wallet_address = models.CharField(max_length=200)

    code_hash    = models.CharField(max_length=64)
    expires_at   = models.DateTimeField()
    attempts     = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField()

    created_at   = models.DateTimeField(auto_now_add=True)
    last_sent_at = models.DateTimeField()
    verified_at  = models.DateTimeField(null=True, blank=True)
    used_at      = models.DateTimeField(null=True, blank=True)

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=["user", "status"], name="wotp_user_status_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["user"],
                condition=models.Q(status__in=_WOTP_NON_TERMINAL_STATUSES),
                name="wotp_one_active_per_user",
            ),
        ]

    def __str__(self):
        return f"WithdrawalEmailOTPChallenge #{self.id} user={self.user_id} purpose={self.purpose} [{self.status}]"


class VerifiedWithdrawalWallet(models.Model):
    """
    A user's whitelisted withdrawal destination for a given (asset, network)
    — Design Lock section D. Rows are created ONLY after their own
    WithdrawalEmailOTPChallenge(purpose=ADDRESS_CHANGE) has been verified —
    a row never exists in an "unverified" state, it is born PENDING_COOLDOWN.

    Activation (PENDING_COOLDOWN -> ACTIVE once cooldown_until has passed,
    deactivating any prior ACTIVE row for the same user+asset+network) is
    lazy-on-read plus a periodic Celery sweep — see verified_wallets.py.
    """
    STATUS_PENDING_COOLDOWN = "pending_cooldown"
    STATUS_ACTIVE           = "active"
    STATUS_DEACTIVATED      = "deactivated"
    STATUS_REJECTED         = "rejected"
    STATUS_CHOICES = [
        (STATUS_PENDING_COOLDOWN, "Pending Cooldown"),
        (STATUS_ACTIVE,           "Active"),
        (STATUS_DEACTIVATED,      "Deactivated"),
        (STATUS_REJECTED,         "Rejected"),
    ]

    user    = models.ForeignKey(User, on_delete=models.CASCADE, related_name="verified_withdrawal_wallets")
    asset   = models.CharField(max_length=10)
    network = models.CharField(max_length=20)
    address = models.CharField(max_length=200)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING_COOLDOWN, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    verified_at     = models.DateTimeField(null=True, blank=True)
    cooldown_until  = models.DateTimeField(null=True, blank=True)
    activated_at    = models.DateTimeField(null=True, blank=True)
    deactivated_at  = models.DateTimeField(null=True, blank=True)

    created_by_challenge = models.ForeignKey(
        "WithdrawalEmailOTPChallenge", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="verified_wallets_created",
    )

    class Meta:
        indexes = [
            models.Index(fields=["user", "asset", "network", "status"], name="vww_user_route_status_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "asset", "network"],
                condition=models.Q(status="active"),
                name="vww_one_active_per_route",
            ),
            models.UniqueConstraint(
                fields=["user", "asset", "network"],
                condition=models.Q(status="pending_cooldown"),
                name="vww_one_pending_per_route",
            ),
        ]

    def __str__(self):
        return f"VerifiedWithdrawalWallet #{self.id} user={self.user_id} {self.asset}/{self.network} [{self.status}]"


# ─────────────────────────────────────────────────────────────────────────────
# MONEY-INTEGRITY-FIX-02 — Owner Root + Ops Admin + Owner Financial Control
#
# Closes Finding #2 of MONEY-INTEGRITY-AND-FRAUD-SURFACE-AUDIT-01
# (TradingAccount.balance/.equity editable directly in Django admin) and
# establishes an explicit authority hierarchy: OWNER ROOT > OPS ADMIN >
# CUSTOMER SUPPORT (marker permission only, see SupportTicket.Meta above)
# > future staff. See:
#   - MONEY-INTEGRITY-FIX-02 Design Lock (final)
#   - Design Lock Correction #2 (OwnerWalletAdjustment idempotency,
#     OpsAdminProfile singleton replacing the earlier is_ops_admin
#     permission idea)
#   - Design Lock Correction #3 (CheckConstraint hardening — a bare
#     UniqueConstraint(singleton_enforcer) alone does NOT prevent a
#     False row from coexisting with a True row; the CheckConstraint
#     forces every row to have singleton_enforcer=True, so the
#     UniqueConstraint on that column makes a second row structurally
#     impossible at the database level — enforced by the DB engine
#     itself, not by Django validation, so it holds even against a raw
#     SQL insert or manage.py shell bypass of the ORM's own defaults/
#     editable=False.)
# ─────────────────────────────────────────────────────────────────────────────

class OwnerRoot(models.Model):
    """
    Exactly one row can ever exist, for the life of this table — the
    application's Owner Root identity lives here as DATA (never a
    hardcoded username/email, never inferred from user.is_superuser,
    which a second/future superuser could otherwise appear to hold).

    Never created, changed, or deleted through Django Admin — see
    OwnerRootAdmin below, which returns False for add/change/delete
    unconditionally, for every user including superusers. The only
    legitimate way this row is ever created is a deliberate, one-off
    shell/migration action, exactly like this session's own precedent
    for Deposit #45's recovery and WithdrawalRequest #3's cleanup —
    established_by/established_at record that fact honestly.
    """
    user = models.OneToOneField(User, on_delete=models.PROTECT, related_name="owner_root")

    # Column whose only legal value is True. The CheckConstraint below
    # enforces that at the database level (rejects any row where this is
    # False, from any INSERT path); the UniqueConstraint then makes it
    # structurally impossible for a second row to ever exist, because
    # every row is forced to share the same value. editable=False keeps
    # it off any ModelForm as defense in depth, but the real guarantee is
    # the two DB constraints, not this.
    singleton_enforcer = models.BooleanField(default=True, editable=False)

    established_at = models.DateTimeField(auto_now_add=True)
    established_by = models.CharField(max_length=100)  # e.g. "shell", "migration" — never fabricated

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(singleton_enforcer=True),
                name="ownerroot_singleton_enforcer_must_be_true",
            ),
            models.UniqueConstraint(
                fields=["singleton_enforcer"],
                name="only_one_ownerroot_ever",
            ),
        ]

    def __str__(self):
        return f"OwnerRoot(user={self.user_id})"


class OpsAdminProfile(models.Model):
    """
    Exactly one non-Owner OPS_ADMIN can exist at a time — same singleton
    pattern as OwnerRoot, but this row CAN be replaced over its lifetime
    (unlike OwnerRoot, which is intended to be permanent). Replacement
    only ever happens through simulator.owner_actions.replace_ops_admin()
    (Owner Root only) — never through Django Admin (see
    OpsAdminProfileAdmin: add/change/delete all False, unconditionally).

    "Who is OPS_ADMIN today" is resolved by querying this table for the
    row with singleton_enforcer=True and reading .user — never by
    comparing a username/email string in code.
    """
    user = models.OneToOneField(User, on_delete=models.PROTECT, related_name="ops_admin_profile")
    singleton_enforcer = models.BooleanField(default=True, editable=False)
    assigned_by = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="ops_admin_assignments_made",
    )
    assigned_at = models.DateTimeField(auto_now_add=True)
    reason = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(singleton_enforcer=True),
                name="opsadminprofile_singleton_enforcer_must_be_true",
            ),
            models.UniqueConstraint(
                fields=["singleton_enforcer"],
                name="only_one_ops_admin_profile",
            ),
        ]

    def __str__(self):
        return f"OpsAdminProfile(user={self.user_id})"


class ManualBalanceAdjustment(models.Model):
    """
    Owner Root's dedicated, auditable mechanism for correcting a
    TradingAccount's .balance directly — the ONLY sanctioned path now
    that TradingAccountAdmin makes balance/equity/initial_balance
    readonly for everyone (Finding #2 closure). Never created directly
    (no admin add/change/delete) — always via
    simulator.owner_actions.owner_trading_account_adjustment().

    idempotency_key carries a real UNIQUE constraint (not just an
    application-level check) — a retried request with the same key is
    rejected at the database level as the structural backstop behind the
    explicit pre-check in the service function.
    """
    trading_account = models.ForeignKey(TradingAccount, on_delete=models.PROTECT)
    amount          = models.DecimalField(max_digits=12, decimal_places=2)  # signed
    reason          = models.TextField()
    idempotency_key = models.CharField(max_length=64, unique=True)
    actor           = models.ForeignKey(User, on_delete=models.PROTECT, related_name="manual_balance_adjustments")
    balance_before  = models.DecimalField(max_digits=12, decimal_places=2)
    balance_after   = models.DecimalField(max_digits=12, decimal_places=2)
    equity_before   = models.DecimalField(max_digits=12, decimal_places=2)
    equity_after    = models.DecimalField(max_digits=12, decimal_places=2)
    reference       = models.CharField(max_length=40, unique=True)
    created_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"ManualBalanceAdjustment #{self.pk} account={self.trading_account_id} amount={self.amount}"


class OwnerWalletAdjustment(models.Model):
    """
    Owner Root's dedicated, solitary path for an extraordinary Wallet
    credit/debit — structurally SEPARATE from TreasuryOperationRequest,
    which keeps its existing 3-distinct-actor segregation of duties
    unchanged for all Ops/staff use. Never created directly (no admin
    add/change/delete) — always via
    simulator.owner_actions.owner_wallet_adjustment(), which reuses
    wallet_ledger.credit_wallet()/debit_wallet() unmodified.
    """
    wallet             = models.ForeignKey(Wallet, on_delete=models.PROTECT)
    amount             = models.DecimalField(max_digits=18, decimal_places=2)  # signed
    reason             = models.TextField()
    idempotency_key    = models.CharField(max_length=64, unique=True)
    actor              = models.ForeignKey(User, on_delete=models.PROTECT, related_name="owner_wallet_adjustments")
    balance_before     = models.DecimalField(max_digits=18, decimal_places=2)
    balance_after      = models.DecimalField(max_digits=18, decimal_places=2)
    wallet_transaction = models.OneToOneField(
        WalletTransaction, on_delete=models.PROTECT, null=True, blank=True,
        related_name="owner_adjustment",
    )
    reference          = models.CharField(max_length=40, unique=True)
    created_at         = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"OwnerWalletAdjustment #{self.pk} wallet={self.wallet_id} amount={self.amount}"


class BrokerEconomicAdjustment(models.Model):
    """
    BROKER-ECONOMICS-02B — append-only compensating-entry foundation for
    BrokerLedger.REV_ADJUSTMENT. Original BrokerLedger rows are NEVER
    edited or deleted to "correct" them (BrokerLedger's own docstring:
    "records are never modified or deleted") — every correction is a
    new, separate, signed entry, referencing the row it corrects when
    one exists.

    amount is signed from the BROKER's own economic perspective, matching
    broker_pnl.py's existing, already-tested arithmetic contract exactly
    (broker_net_pnl = fee_revenue + counterparty_pnl + adjustments,
    summed signed, unconditionally) — positive increases broker
    economics, negative reduces it. No new calculation is introduced to
    support this: broker_pnl.py already sums REV_ADJUSTMENT this way.

    source_ledger is nullable specifically for the omitted-revenue case —
    a correction recording revenue that was never captured in the first
    place has no original BrokerLedger row to reference.

    reverses is a OneToOneField (not a plain FK) used only to undo a
    PRIOR BrokerEconomicAdjustment — never the reverse of a reverse (the
    service layer enforces one-hop-only). The OneToOneField's own unique
    constraint is what guarantees "at most one reversal per adjustment"
    at the database level; NULL is unrestricted (the vast majority of
    rows, which reverse nothing), matching standard SQL NULL-in-UNIQUE
    semantics on both backends this project runs on.

    When reverses is set, amount == -reverses.amount is a mandatory
    invariant (REVERSAL-AMOUNT-INTEGRITY-01) — a reversal must
    neutralize the target's economic effect exactly, never partially or
    in excess. This is SERVICE-enforced, not DB-enforced: a SQL CHECK
    constraint cannot reference another row's column, so
    create_broker_economic_adjustment() is the sole guarantor, checked
    under the same row lock used for the one-hop/already-reversed
    checks. There is no other production writer of this model (verified
    by tree-wide grep — see that function's own module docstring).

    created_ledger_entry is the specific BrokerLedger REV_ADJUSTMENT row
    this adjustment produced — OneToOne, mirroring the exact precedent
    OwnerWalletAdjustment.wallet_transaction already established for
    linking a governance sidecar to the immutable ledger row it created.

    This model and its service layer carry no permission/authentication/
    authorization concept of their own (no TOTP, no is_owner_root check,
    no reauthentication) — those belong to a future Owner Control Plane
    block that will call into this foundation's service function, never
    write BrokerLedger or this model directly. actor/reason/
    idempotency_key exist here because they are accounting invariants
    (who is recorded as responsible, why, and exactly-once execution),
    not because this model performs authorization.
    """
    reference = models.CharField(max_length=40, unique=True)
    amount    = models.DecimalField(max_digits=18, decimal_places=2)  # signed, broker's own perspective
    reason    = models.TextField()
    actor     = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="broker_economic_adjustments",
    )
    idempotency_key = models.CharField(max_length=64, unique=True)

    # The original economic fact being corrected — nullable for the
    # omitted-revenue case (no original row exists to reference).
    source_ledger  = models.ForeignKey(
        BrokerLedger, null=True, blank=True, on_delete=models.PROTECT,
        related_name="corrected_by_adjustments",
    )
    # Denormalized scoping hints (mirrors BrokerLedger's own fields) —
    # populated even when source_ledger is set, so an adjustment is
    # filterable by account/symbol without a join, and so an
    # omitted-revenue correction (no source_ledger) can still be scoped.
    source_account = models.ForeignKey(
        TradingAccount, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="broker_economic_adjustments",
    )
    symbol = models.CharField(max_length=12, null=True, blank=True)

    # Set only when this adjustment reverses a prior one. One-hop-only
    # (service-enforced) — a reversal is never itself reversed by a
    # further row; instead correct forward with a new adjustment.
    reverses = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT,
        related_name="reversed_by",
    )

    # The exactly-one BrokerLedger.REV_ADJUSTMENT row this adjustment
    # produced. Distinct from source_ledger, which points at what is
    # being corrected (possibly a different revenue_type or none).
    created_ledger_entry = models.OneToOneField(
        BrokerLedger, on_delete=models.PROTECT, related_name="economic_adjustment",
    )

    meta       = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(amount=0),
                name="broker_economic_adjustment_amount_nonzero",
            ),
            # Defense-in-depth: the service layer can never actually
            # construct this state in one call (the new row has no pk
            # yet at the point `reverses` is validated), but a direct
            # DB-level guarantee against literal self-reference costs
            # nothing and protects against any future direct write path
            # (an admin script, a 02C bug) that bypasses the service.
            models.CheckConstraint(
                condition=~models.Q(reverses=models.F("id")),
                name="broker_economic_adjustment_no_self_reversal",
            ),
        ]

    def __str__(self):
        return f"BrokerEconomicAdjustment #{self.pk} ({self.reference}) amount={self.amount}"


class IBNetworkLink(models.Model):
    """Immutable parent assignment. No breadth/depth limit; service rejects cycles."""
    child = models.OneToOneField(Referral, on_delete=models.PROTECT, related_name='network_parent')
    parent = models.ForeignKey(Referral, on_delete=models.PROTECT, related_name='network_children')
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.PROTECT)
    reason = models.CharField(max_length=240)

    class Meta:
        verbose_name = 'Vínculo IB / Sub-IB'
        verbose_name_plural = 'Red de IB y Sub-IB'
        constraints = [models.CheckConstraint(check=~models.Q(child=models.F('parent')), name='ib_network_no_self')]


class IBNetworkExecution(models.Model):
    """Durable completion marker, including ineligible executions; retries are safe."""
    event = models.OneToOneField(LotExecutionEvent, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)


class IBNetworkCarry(models.Model):
    """Exact sub-cent USD remainder. Rational strings avoid rounding deep levels."""
    referral = models.OneToOneField(Referral, on_delete=models.PROTECT)
    remainder = models.TextField(default='0/1')


class IBNetworkAccrual(models.Model):
    percentage_plan = models.ForeignKey('simulator.IBNetworkPercentagePlan', null=True, blank=True, on_delete=models.PROTECT)
    execution = models.ForeignKey(IBNetworkExecution, on_delete=models.PROTECT, related_name='accruals')
    referral = models.ForeignKey(Referral, on_delete=models.PROTECT)
    rule = models.ForeignKey(IBCommissionRule, on_delete=models.PROTECT)
    level = models.PositiveIntegerField()
    exact_amount = models.TextField()
    carry_before = models.TextField()
    carry_after = models.TextField()
    obligation = models.OneToOneField(IBCommissionObligation, null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['execution', 'referral'], name='ib_network_once_per_beneficiary')]


class LoginSessionLease(models.Model):
    """Interactive activity only; quote polling must never renew this lease."""
    session_digest = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    expires_at = models.DateTimeField(db_index=True)
    absolute_expires_at = models.DateTimeField()


class LoginPasskey(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    credential_id = models.CharField(max_length=1400, unique=True)
    public_key = models.BinaryField()
    user_handle = models.CharField(max_length=100)
    auth_hash = models.CharField(max_length=128)
    sign_count = models.PositiveBigIntegerField(default=0)
    name = models.CharField(max_length=80, default="Mi dispositivo")
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)


class LoginPasskeyChallenge(models.Model):
    token = models.CharField(max_length=64, unique=True)
    session_digest = models.CharField(max_length=64)
    purpose = models.CharField(max_length=20)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.CASCADE)
    challenge = models.BinaryField()
    user_handle = models.CharField(max_length=100, blank=True)
    auth_hash = models.CharField(max_length=128, blank=True)
    expires_at = models.DateTimeField(db_index=True)
    used = models.BooleanField(default=False)

# Independent, disabled-by-default Lumayra payment integration.
from .luma_models import LumaQuote  # noqa: E402,F401
from .psp_models import PSPRoute, PSPIntent  # noqa: E402,F401


# Prospective IB percentage schedules; no automatic activation.
from .ib_percentage_models import IBNetworkPercentagePlan  # noqa: E402,F401

from .investor_review_models import InvestorReviewAccess, InvestorReviewEvent  # noqa: E402,F401


class PammSuccessFee(models.Model):
    """Published client success fee for new subscriptions to one strategy."""
    strategy = models.SlugField(max_length=100, db_index=True)
    percent = models.DecimalField(max_digits=5, decimal_places=2)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    published_at = models.DateTimeField(auto_now_add=True)
    effective_at = models.DateTimeField(default=timezone.now)
    withdrawn_at = models.DateTimeField(null=True, editable=False)
    withdrawn_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(percent__gte=0, percent__lte=100),
                                              name="pamm_success_fee_range")]

    @classmethod
    def current(cls, strategy, at=None):
        return (cls.objects.filter(strategy=strategy, withdrawn_at__isnull=True, effective_at__lte=at or timezone.now())
                .order_by("-effective_at", "-pk").first())

    @staticmethod
    def percent_for(version):
        # All pre-versioning subscriptions agreed to the original 20% tariff.
        return version.percent if version is not None else Decimal("20.00")


# Proposed overnight terms are isolated from position and ledger writes.
from .swap_models import SwapRule  # noqa: E402,F401


class DemoInstrumentRevision(models.Model):
    """Append-only history. The latest entry for an account and symbol wins."""
    account = models.ForeignKey(TradingAccount, on_delete=models.PROTECT, related_name="+")
    symbol = models.CharField(max_length=32)
    rules = models.JSONField(null=True)  # null restores the inherited terms
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    reason = models.CharField(max_length=240)
    created_at = models.DateTimeField(auto_now_add=True)
    restored_from = models.PositiveBigIntegerField(null=True)

    class Meta:
        default_permissions = ()
        indexes = [models.Index(fields=["account", "symbol", "-id"], name="demo_instrument_last")]

    def save(self, *args, **kwargs):
        if not self._state.adding or self.pk is not None:
            raise ValueError("Cada revisión se guarda una sola vez.")
        return super().save(*args, **kwargs)


class HybridRule(models.Model):
    """Append-only revisions. Names are simulated labels, never foreign keys to trading accounts."""
    created = models.DateTimeField(auto_now_add=True)
    author = models.PositiveBigIntegerField()
    scope = models.CharField(max_length=12)
    alias = models.CharField(max_length=24, blank=True)
    symbol = models.CharField(max_length=12)
    percent = models.PositiveSmallIntegerField(null=True)  # null restores inheritance
    revision = models.PositiveIntegerField()
    restored_from = models.PositiveIntegerField(null=True)

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=("scope", "alias", "symbol", "revision"), name="hybrid_rule_version"),
            models.CheckConstraint(condition=models.Q(percent__lte=100), name="hybrid_valid_percent"),
        ]


class HybridTrial(models.Model):
    """One idempotent, fictitious round trip. No links to customer ledgers."""
    token = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    author = models.PositiveBigIntegerField()
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    request_data = models.JSONField()
    rule_id_snapshot = models.PositiveBigIntegerField(null=True)
    result = models.JSONField()
    resolution = models.JSONField(default=dict)

    class Meta:
        default_permissions = ()


class HedgeDesk(models.Model):
    """One lock and one durable portfolio per simulated desk. No account or money links."""
    key = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    revision = models.PositiveBigIntegerField(default=0)
    paused = models.BooleanField(default=True)
    capacity = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    rules = models.JSONField(default=dict)
    inventory = models.JSONField(default=dict)
    report = models.JSONField(default=dict)
    last_check = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(key=1, capacity__gte=0),
                                              name="hedge_single_demo_desk")]


class HedgeEvent(models.Model):
    """Append-only settings changes and simulated order reports, in chronological order."""
    created = models.DateTimeField(auto_now_add=True)
    revision = models.PositiveBigIntegerField()
    actor_id = models.PositiveBigIntegerField(null=True)
    action = models.CharField(max_length=24)
    detail = models.JSONField(default=dict)

    class Meta:
        ordering = ("-id",)


class DemoExposureLimit(models.Model):
    """The newest revision for a (scope, target) wins, including explicit resets."""
    SCOPE = (("account", "Cuenta"), ("client", "Cliente"), ("symbol", "Instrumento"), ("ib", "Afiliado y red"))
    MODE = (("observe", "Observar"), ("block", "Bloquear excesos"), ("off", "Desactivado"))
    scope = models.CharField(max_length=12, choices=SCOPE)
    target = models.CharField(max_length=32)
    mode = models.CharField(max_length=8, choices=MODE)
    lots = models.DecimalField(max_digits=16, decimal_places=6, null=True, blank=True)
    usd = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    warning_pct = models.PositiveSmallIntegerField(default=80)
    prior_usd = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    reason = models.CharField(max_length=240)
    actor_id = models.PositiveBigIntegerField()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-id",)
        verbose_name = "límite de exposición DEMO"
        verbose_name_plural = "límites de exposición DEMO"
        indexes = [models.Index(fields=["scope", "target", "-id"], name="demo_cap_latest")]
        constraints = [
            models.CheckConstraint(condition=models.Q(scope__in=("account", "client", "symbol", "ib"),
                warning_pct__range=(1, 100)), name="demo_cap_scope"),
            models.CheckConstraint(condition=(
                models.Q(mode="off", lots__isnull=True, usd__isnull=True) |
                (models.Q(mode__in=("observe", "block")) &
                 (models.Q(lots__isnull=False) | models.Q(usd__isnull=False)) &
                 (models.Q(lots__isnull=True) | models.Q(lots__gt=0)) &
                 (models.Q(usd__isnull=True) | models.Q(usd__gt=0)))), name="demo_cap_positive"),
        ]

class OpeningReceipt(models.Model):
    """One successful opening per user and form. No changes to existing account rows."""
    user_id = models.PositiveBigIntegerField()
    request_key = models.CharField(max_length=72)
    product_id = models.PositiveBigIntegerField()
    amount = models.DecimalField(max_digits=24, decimal_places=2)
    account_id = models.PositiveBigIntegerField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user_id", "request_key"], name="mb_opening_once")
        ]


class CustomerNotice(models.Model):
    """Queue handoff only. Never store mail bodies, links, passwords or recipient addresses."""
    user_id = models.PositiveBigIntegerField()
    kind = models.CharField(max_length=12, choices=[
        ("verify", "Verificación"), ("staff", "Alta"), ("account", "Apertura")])
    account_id = models.PositiveBigIntegerField(null=True)
    audience = models.CharField(max_length=64)
    state = models.CharField(max_length=12, default="pending")
    attempts = models.PositiveSmallIntegerField(default=0)
    due_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["state", "due_at"], name="mb_notice_due")]


class StaffAccessEvent(models.Model):
    """Role revision and access trail. No financial information or session keys."""
    subject_id = models.PositiveBigIntegerField(db_index=True)
    actor_id = models.PositiveBigIntegerField(null=True)
    source = models.CharField(max_length=60)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
        permissions = [
            ("can_view_ops", "Consultar Ops y sus informes"),
            ("can_first_approve_withdrawal", "Retiros · primera firma"),
            ("can_final_approve_withdrawal", "Retiros · autorización final"),
        ]
        verbose_name = "Cambio de acceso interno"
        verbose_name_plural = "Cambios de acceso interno"

from .crypto_lab_models import CryptoRule  # noqa: E402,F401
from .deposit_lab_models import DepositPolicy, DepositTrial, DepositEvent  # noqa: E402,F401

from .custody_lab_models import CustodyTrial, CustodyPolicy, CustodyEvent  # noqa: E402,F401

from .close_models import ClosingTrial, ClosingEvent

from .fraud_models import FraudBrowser, FraudCase, FraudEvent, FraudPolicy, FraudRun  # noqa: E402,F401


class KYCRequirement(models.Model):
    """Optional additions to the baseline for future submissions only."""
    document_type = models.CharField("Documento", max_length=30, unique=True,
                                     choices=KYCProfile.DOCUMENT_TYPE_CHOICES)
    number = models.BooleanField("Exigir número", default=False)
    back = models.BooleanField("Exigir reverso", default=False)
    selfie = models.BooleanField("Exigir selfie", default=False)
    updated_at = models.DateTimeField("Actualización", auto_now=True)

    class Meta:
        verbose_name = "requisito de identidad"
        verbose_name_plural = "requisitos de identidad por documento"

    def __str__(self):
        return self.get_document_type_display()


class KYCReview(models.Model):
    """One snapshot per submission. No document contents, names or numbers."""
    profile_id = models.PositiveBigIntegerField()
    submitted_at = models.DateTimeField()
    document_type = models.CharField(max_length=30)
    required = models.JSONField(default=list)
    checks = models.JSONField(default=list)
    decision = models.CharField(max_length=12, blank=True)
    reviewer_id = models.PositiveBigIntegerField(null=True)
    decided_at = models.DateTimeField(null=True)
    reason = models.CharField(max_length=500, blank=True)
    notice = models.CharField(max_length=12, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("profile_id", "submitted_at"),
                                               name="identity_one_review_per_attempt")]


class ResidenceFollowUp(models.Model):
    """Created only on new submissions or reviews. No change to the sealed archive."""
    proof = models.OneToOneField(ResidenceProof, on_delete=models.CASCADE, primary_key=True,
                                 related_name="followup", db_constraint=False)
    country = models.CharField(max_length=100)
    audience = models.CharField(max_length=64, blank=True)
    event = models.CharField(max_length=12, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    due_at = models.DateTimeField(null=True, db_index=True)

    class Meta:
        default_permissions = ()


class PartnerPolicyVersion(models.Model):
    """Only the latest committed snapshot authorizes partner reports."""
    created_at = models.DateTimeField(auto_now_add=True)
    actor_id = models.PositiveBigIntegerField()
    reason = models.CharField(max_length=220)
    summary = models.CharField(max_length=240)
    config = models.JSONField()

    class Meta:
        default_permissions = ()

from .retention_models import (  # noqa: E402, F401
    AuditActivity, AuditBatch, AuditHold, AuditPolicy, AuditRetry, AuditRun, AuditSnapshot,
)

from .privacy_models import PrivacyRule, PrivacyCase, PrivacyAccess, PrivacyVersion  # noqa: E402,F401


# Isolated demo book.
from .copy_trading.models import CopyBook, CopyControl, CopyLeg, CopyLink, CopyRecord, CopySource  # noqa: E402,F401
