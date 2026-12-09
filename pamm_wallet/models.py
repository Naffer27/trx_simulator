from decimal import Decimal
from django.conf import settings
from django.db import models


class Pool(models.Model):
    name = models.CharField(max_length=80)
    execution_account = models.CharField(max_length=100, unique=True)
    master = models.ForeignKey("simulator.Wallet", on_delete=models.PROTECT)
    members = models.ManyToManyField("simulator.Wallet", related_name="pamm_pools", blank=True)
    strategy_key = models.SlugField(max_length=100, blank=True, default="")

    @property
    def fee_strategy(self):
        return self.strategy_key or f"pool-{self.pk}"

    equity = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    next_period = models.PositiveIntegerField(default=1)


class WeeklyCalendar(models.Model):
    pool = models.ForeignKey(Pool, related_name="weekly_calendars", on_delete=models.PROTECT)
    from_period = models.PositiveIntegerField()
    first_date = models.DateField()
    weekday = models.PositiveSmallIntegerField()
    local_time = models.TimeField()
    zone_name = models.CharField(max_length=80)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)


class WatermarkRule(models.Model):
    class Mode(models.TextChoices):
        LOT = "lot", "Por aporte"
        INVESTOR = "investor", "Único por inversor"

    pool = models.ForeignKey(Pool, related_name="watermark_rules", on_delete=models.PROTECT)
    mode = models.CharField(max_length=10, choices=Mode.choices)
    from_period = models.PositiveIntegerField()
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)


class SubscriptionPolicy(models.Model):
    strategy = models.SlugField(max_length=100, db_index=True)
    accepting = models.BooleanField()
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    changed_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def current(cls, strategy):
        return cls.objects.filter(strategy=strategy).order_by("-pk").first()

    @classmethod
    def is_open(cls, strategy):
        policy = cls.current(strategy)
        return policy is None or policy.accepting


class RedemptionPolicy(models.Model):
    class Mode(models.TextChoices):
        CLOSE = "close", "Al cierre del período"
        REQUEST = "request", "Al aceptar la solicitud"

    strategy = models.CharField(max_length=100, db_index=True)
    mode = models.CharField(max_length=10, choices=Mode.choices)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def current(cls, strategy):
        return cls.objects.filter(strategy=strategy).order_by("-pk").first()


class ClientFeeRule(models.Model):
    """A null rate returns future subscriptions to the published strategy rate."""
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="client_fees")
    wallet = models.ForeignKey("simulator.Wallet", on_delete=models.PROTECT)
    percent = models.DecimalField(max_digits=5, decimal_places=2, null=True)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["pool", "wallet", "-id"], name="pamm_client_fee_latest")]
        constraints = [models.CheckConstraint(condition=models.Q(percent__gte=0, percent__lte=100),
                                              name="pamm_client_fee_range")]

    @classmethod
    def effective_terms(cls, pool, wallet_id, *, at=None):
        from simulator.models import PammSuccessFee
        rule = pool.client_fees.filter(wallet_id=wallet_id).order_by("-pk").first()
        if rule and rule.percent is not None:
            return None, rule
        return PammSuccessFee.current(pool.fee_strategy, at=at), None


class AcceptedFee(models.Model):
    fee_version = models.ForeignKey("simulator.PammSuccessFee", null=True, on_delete=models.PROTECT, related_name="+")
    client_fee = models.ForeignKey(ClientFeeRule, null=True, on_delete=models.PROTECT, related_name="+")

    class Meta:
        abstract = True

    @property
    def accepted_percent(self):
        from simulator.models import PammSuccessFee
        return self.client_fee.percent if self.client_fee_id else PammSuccessFee.percent_for(self.fee_version)

    def fee_snapshot(self):
        if self.client_fee_id:
            return {"client_fee": self.client_fee_id, "fee_percent": str(self.client_fee.percent)}
        if self.fee_version_id:
            return {"fee_version": self.fee_version_id, "fee_percent": str(self.fee_version.percent)}
        return {}


class Lot(AcceptedFee):
    """One subscription vintage. Canonical fractions preserve its exact unit count and HWM."""
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="lots")
    wallet = models.ForeignKey("simulator.Wallet", on_delete=models.PROTECT)
    units = models.TextField()
    high_water = models.TextField()


class Movement(AcceptedFee):
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="movements")
    wallet = models.ForeignKey("simulator.Wallet", on_delete=models.PROTECT)
    accepted_at = models.DateTimeField(null=True)
    cutoff_at = models.DateTimeField(null=True, editable=False)
    redemption_quote = models.JSONField(null=True, editable=False)
    period = models.PositiveIntegerField()
    key = models.UUIDField(unique=True)
    kind = models.CharField(max_length=12, choices=[("aporte", "Aporte en USD"), ("rescate", "Rescate en %")])
    value = models.DecimalField(max_digits=18, decimal_places=2)
    settled = models.BooleanField(default=False)
    cancelled = models.BooleanField(default=False)
    reversal = models.OneToOneField("simulator.WalletTransaction", null=True, on_delete=models.PROTECT, related_name="+")
    # Debit at subscription, credit at redemption. Zero-cash redemptions have no entry.
    entry = models.OneToOneField("simulator.WalletTransaction", null=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["pool", "wallet", "period"],
                       condition=models.Q(kind="rescate", cancelled=False), name="pamm_one_redemption_per_period")]


class Period(models.Model):
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="periods")
    number = models.PositiveIntegerField()
    revision = models.PositiveIntegerField(default=1)
    gross = models.DecimalField(max_digits=18, decimal_places=2)
    free_cash = models.DecimalField(max_digits=18, decimal_places=2)
    valuation_ref = models.CharField(max_length=180)
    valued_at = models.DateTimeField()
    prepared_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    prepared_at = models.DateTimeField(auto_now_add=True)
    approved_at = models.DateTimeField(null=True)
    withdrawn_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    withdrawn_at = models.DateTimeField(null=True)
    withdrawal_reason = models.TextField(blank=True, default="")
    statement = models.JSONField()
    fictitious_execution = models.JSONField(default=dict, blank=True)
    broker_fee_entry = models.OneToOneField("simulator.BrokerLedger", null=True, on_delete=models.PROTECT)
    fee_entry = models.OneToOneField("simulator.WalletTransaction", null=True, on_delete=models.PROTECT)

    class Meta:
        permissions = [("review_pamm_close", "Revisar y firmar cierres PAMM")]
        constraints = [
            models.UniqueConstraint(fields=["pool", "number", "revision"], name="pamm_period_revision_once"),
            models.UniqueConstraint(fields=["pool", "number"], condition=models.Q(withdrawn_at__isnull=True),
                                    name="pamm_one_current_revision"),
            models.UniqueConstraint(fields=["pool", "valuation_ref"], name="pamm_valuation_once"),
            models.CheckConstraint(
                condition=(models.Q(withdrawn_at__isnull=True, withdrawn_by__isnull=True, withdrawal_reason="")
                           | (models.Q(withdrawn_at__isnull=False, withdrawn_by__isnull=False,
                                       approved_at__isnull=True, approved_by__isnull=True, fee_entry__isnull=True)
                              & ~models.Q(withdrawal_reason=""))),
                name="pamm_withdrawal_audit",
            ),
        ]

class TrialPayment(models.Model):
    """One client request and its matching record in the isolated broker ledger."""
    key = models.UUIDField(primary_key=True)
    deposit = models.OneToOneField("simulator.Deposit", null=True, on_delete=models.PROTECT)
    withdrawal = models.OneToOneField("simulator.WithdrawalRequest", null=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.CheckConstraint(
            condition=(models.Q(deposit__isnull=False, withdrawal__isnull=True)
                       | models.Q(deposit__isnull=True, withdrawal__isnull=False)),
            name="pamm_trial_payment_one_record",
        )]


class TrialVenueOrder(models.Model):
    """Durable order book for provider failure rehearsals."""
    scenario = models.CharField(max_length=32, default="partial_outage")
    delay_next_lookup = models.BooleanField(default=False)
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT)
    period = models.PositiveIntegerField()
    side = models.CharField(max_length=4)
    client_id = models.CharField(max_length=160, unique=True)
    venue_id = models.UUIDField(unique=True)
    initial_fill = models.PositiveIntegerField()
    filled = models.PositiveIntegerField()
    received_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["pool", "period", "side"], name="pamm_trial_venue_side_once")]


class BookChange(models.Model):
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="book_changes")
    request_key = models.UUIDField(unique=True)
    book = models.CharField(max_length=1, choices=(("A", "A"), ("B", "B")))
    reason = models.CharField(max_length=240)
    proposed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    proposed_at = models.DateTimeField(auto_now_add=True)
    not_before = models.DateTimeField(null=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    effective_at = models.DateTimeField(null=True)
    approved_at = models.DateTimeField(null=True)
    withdrawn_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["pool"], condition=models.Q(approved_by__isnull=True, withdrawn_at__isnull=True),
                                               name="pamm_one_pending_book")]


class MasterInstruction(models.Model):
    book = models.CharField(max_length=1, default="A")
    book_change = models.ForeignKey(BookChange, null=True, on_delete=models.PROTECT)
    key = models.UUIDField(primary_key=True)
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="instructions")
    period = models.PositiveIntegerField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    adapter = models.TextField()
    symbol = models.CharField(max_length=80)
    side = models.CharField(max_length=4)
    quantity = models.DecimalField(max_digits=24, decimal_places=8)
    status = models.CharField(max_length=20, default="unknown")
    venue_id = models.CharField(max_length=180, blank=True)
    filled = models.DecimalField(max_digits=24, decimal_places=8, default=Decimal(0))


class IBVolumePolicy(models.Model):
    class Sides(models.TextChoices):
        OPEN = "open", "Aperturas"
        CLOSE = "close", "Cierres"
        BOTH = "both", "Aperturas y cierres"

    class Funding(models.TextChoices):
        BROKER = "broker", "Broker"
        MASTER = "master", "Comisión del master"

    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="ib_policies")
    enabled = models.BooleanField(default=False)
    sides = models.CharField(max_length=5, choices=Sides.choices)
    funding = models.CharField(max_length=6, choices=Funding.choices)
    # A null rate uses each IB's existing, versioned PER_LOT agreement.
    fixed_rate = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    effective_from = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reason = models.CharField(max_length=250)
    replaced_by = models.ForeignKey("self", null=True, on_delete=models.PROTECT, related_name="+")

    class Meta:
        indexes = [models.Index(fields=["pool", "effective_from"], name="pamm_ib_effective")]
        constraints = [models.CheckConstraint(condition=models.Q(fixed_rate__isnull=True) | models.Q(fixed_rate__gte=0),
                                              name="pamm_ib_nonnegative_rate")]


class IBVolumeFill(models.Model):
    """A non-payable simulation recorded with the venue's actual fill."""
    order = models.ForeignKey(TrialVenueOrder, on_delete=models.PROTECT, related_name="ib_fills")
    cumulative_units = models.PositiveIntegerField()
    executed_at = models.DateTimeField()
    policy = models.ForeignKey(IBVolumePolicy, on_delete=models.PROTECT)
    lots = models.TextField()
    fund_units = models.TextField()
    allocations = models.JSONField(default=list)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["order", "cumulative_units"], name="pamm_ib_fill_once")]


class MasterContract(models.Model):
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="master_contracts")
    master = models.ForeignKey("simulator.Wallet", on_delete=models.PROTECT)
    share_percent = models.DecimalField(max_digits=5, decimal_places=2)
    from_period = models.PositiveIntegerField()
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    reference = models.CharField(max_length=120)
    recorded_at = models.DateTimeField(auto_now_add=True)

    @property
    def broker_percent(self):
        return 100 - self.share_percent

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(share_percent__gte=0, share_percent__lte=100),
                                              name="pamm_master_share_range")]


class TerminalFill(models.Model):
    """Execution from the interactive sandbox venue. One fill per market instruction."""
    ticket = models.OneToOneField(MasterInstruction, on_delete=models.PROTECT)
    rejected = models.BooleanField(default=False)
    exit_key = models.UUIDField(unique=True)
    closes = models.OneToOneField("self", null=True, on_delete=models.PROTECT, related_name="exit_fill")
    price = models.DecimalField(max_digits=20, decimal_places=8)
    realized = models.DecimalField(max_digits=20, decimal_places=2)
    executed_at = models.DateTimeField(auto_now_add=True)


class ExecutionPosting(models.Model):
    """One bilateral execution entry. Quantity and realized USD are signed for the fund."""
    fill = models.OneToOneField(TerminalFill, on_delete=models.PROTECT, related_name="posting")
    counterparty = models.CharField(max_length=20, choices=(("venue", "Proveedor ficticio"), ("house", "Mesa interna")))
    units = models.DecimalField(max_digits=24, decimal_places=8)
    realized_usd = models.DecimalField(max_digits=20, decimal_places=2)


class TreasuryStatement(models.Model):
    """One exact external result posted atomically with the second signature."""
    period = models.OneToOneField(Period, on_delete=models.PROTECT, related_name="treasury_entry")
    source = models.CharField(max_length=180, unique=True)
    opening = models.DecimalField(max_digits=24, decimal_places=8)
    closing = models.DecimalField(max_digits=24, decimal_places=8)
    pnl = models.DecimalField(max_digits=24, decimal_places=8)
    posted = models.DecimalField(max_digits=18, decimal_places=2)
    residual = models.DecimalField(max_digits=12, decimal_places=8)


class PracticeRule(models.Model):
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT)
    number = models.PositiveIntegerField()
    policy = models.CharField(max_length=20)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    selected_at = models.DateTimeField()

    class Meta:
        unique_together = (("pool", "number"),)


class PracticeOpening(models.Model):
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT)
    number = models.PositiveIntegerField()
    movement = models.OneToOneField(Movement, on_delete=models.PROTECT)
    prior = models.ForeignKey(TreasuryStatement, on_delete=models.PROTECT)
    policy = models.CharField(max_length=20)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = (("pool", "number"),)


class StopOutPolicy(models.Model):
    class Priority(models.TextChoices):
        LOSS = "loss", "Mayor pérdida flotante primero"
        MARGIN = "margin", "Mayor margen utilizado primero"

    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="stopout_policies")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    saved_at = models.DateTimeField(auto_now_add=True)
    enabled = models.BooleanField()
    threshold = models.DecimalField(max_digits=7, decimal_places=2)
    priority = models.CharField(max_length=8, choices=Priority.choices)


class StopOutExecution(models.Model):
    policy = models.ForeignKey(StopOutPolicy, on_delete=models.PROTECT)
    fill = models.OneToOneField(TerminalFill, on_delete=models.PROTECT)
    equity_before = models.DecimalField(max_digits=26, decimal_places=2)
    equity_after = models.DecimalField(max_digits=26, decimal_places=2)
    margin_before = models.DecimalField(max_digits=32, decimal_places=18)
    margin_after = models.DecimalField(max_digits=32, decimal_places=18)
