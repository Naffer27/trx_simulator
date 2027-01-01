from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


def strategy_choices():
    from simulator.pamm_demo_views import STRATEGIES
    return [(key, name) for key, name, *_ in STRATEGIES]


class StrategyDraft(models.Model):
    """Private preparatory terms. The execution engine never consumes drafts."""
    strategy = models.SlugField("Estrategia", choices=strategy_choices, unique=True)
    master = models.ForeignKey(settings.AUTH_USER_MODEL, verbose_name="Usuario master",
                               on_delete=models.PROTECT, related_name="+")
    contract = models.CharField("Referencia del contrato del master", max_length=120, blank=True)
    success_fee = models.DecimalField(
        "Comisión de éxito del cliente (%)", max_digits=5, decimal_places=2,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="Porcentaje de la ganancia que supere el máximo anterior del inversor.")
    master_share = models.DecimalField(
        "Parte de la comisión para el master (%)", max_digits=5, decimal_places=2,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="Porcentaje de la comisión cobrada. El resto corresponde a Money Broker.")
    clients = models.ManyToManyField(settings.AUTH_USER_MODEL, verbose_name="Clientes previstos",
                                     blank=True, related_name="+")
    revision = models.PositiveIntegerField(default=1, editable=False)
    updated_at = models.DateTimeField("Actualizado", auto_now=True)

    class Meta:
        verbose_name = "configuración de estrategia"
        verbose_name_plural = "Estrategias, masters y clientes"
        constraints = [
            models.CheckConstraint(condition=models.Q(success_fee__range=(0, 100)), name="draft_success_fee_percent"),
            models.CheckConstraint(condition=models.Q(master_share__range=(0, 100)), name="draft_master_share_percent"),
        ]

    def __str__(self):
        return self.get_strategy_display()

    @property
    def broker_share(self):
        return Decimal("100.00") - self.master_share


class WalletPracticeDeposit(models.Model):
    """Receipt on the customer's Wallet for an existing credit in the practice ledger."""
    wallet = models.ForeignKey("simulator.Wallet", on_delete=models.PROTECT, related_name="practice_deposits")
    ledger_user = models.CharField(max_length=150)
    entry_id = models.PositiveBigIntegerField(unique=True)
    amount_usd = models.DecimalField(max_digits=18, decimal_places=2)
    credited_at = models.DateTimeField()

    class Meta:
        ordering = ("-credited_at", "-pk")


class RealBookEvent(models.Model):
    """Global PAMM REAL policy journal. No order, account or provider credentials."""
    MODES = (("A", "Solo Libro A"), ("PAUSE", "Aperturas en pausa"))
    ACTIONS = (("propose", "Propuesta"), ("approve", "Aprobación"),
               ("reject", "Rechazo"), ("withdraw", "Retirada"))
    revision = models.PositiveBigIntegerField(primary_key=True)
    action = models.CharField(max_length=10, choices=ACTIONS)
    mode = models.CharField(max_length=5, choices=MODES)
    actor_id = models.PositiveBigIntegerField()
    staff_revision = models.PositiveBigIntegerField()
    reason = models.CharField(max_length=240)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
        constraints = [
            models.CheckConstraint(condition=models.Q(mode__in=("A", "PAUSE")), name="pamm_real_only_a"),
            models.CheckConstraint(condition=models.Q(action__in=("propose", "approve", "reject", "withdraw")),
                                   name="pamm_real_book_actions"),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding or kwargs.get("force_update") or kwargs.get("update_fields"):
            raise ValueError("El historial de PAMM REAL es de solo lectura.")
        kwargs["force_insert"] = True
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("El historial de PAMM REAL es de solo lectura.")


class _ReceiptQuerySet(models.QuerySet):
    def _immutable(self, *args, **kwargs):
        raise ValueError("Los cierres contables PAMM REAL son inmutables.")

    update = delete = bulk_create = bulk_update = _immutable


class RealPammClose(models.Model):
    """Independent journal of final, reconciled splits. No accounts or wallet entries."""
    objects = _ReceiptQuerySet.as_manager()
    close_id = models.CharField(max_length=128, unique=True)
    fund_id = models.CharField(max_length=128)
    period = models.PositiveBigIntegerField()
    receipt = models.CharField(max_length=128, unique=True)
    scope = models.CharField(max_length=4)
    book = models.CharField(max_length=1)
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=8)
    reconciled = models.BooleanField()
    approved_at = models.DateTimeField(db_index=True)
    recorded_at = models.DateTimeField(auto_now_add=True)
    broker_cents = models.BigIntegerField()
    manager_cents = models.BigIntegerField()
    net_cents = models.BigIntegerField()
    fee_cents = models.BigIntegerField()
    gross_cents = models.BigIntegerField()

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=("fund_id", "period"), name="pamm_final_period"),
            models.CheckConstraint(condition=models.Q(scope="REAL", currency="USD", book="A",
                status="APPROVED", reconciled=True, period__gt=0) & ~models.Q(close_id="")
                & ~models.Q(receipt="") & ~models.Q(fund_id=""), name="pamm_final_only"),
            models.CheckConstraint(condition=models.Q(
                broker_cents__gte=0, manager_cents__gte=0,
                fee_cents=models.F("broker_cents") + models.F("manager_cents"),
                gross_cents=models.F("fee_cents") + models.F("net_cents"),
                fee_cents__lte=models.functions.Greatest(models.F("gross_cents"), models.Value(0))),
                name="pamm_final_balanced"),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding or kwargs.get("force_update") or kwargs.get("update_fields"):
            raise ValueError("El cierre ya quedó registrado.")
        from .real_accounting import validate
        validate(self)
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("El cierre ya quedó registrado.")


class _History(models.Model):
    """Versioned records. Amendments are new entries."""
    objects = _ReceiptQuerySet.as_manager()
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        abstract = True
        default_permissions = ()

    def save(self, *args, **kwargs):
        if not self._state.adding or kwargs.get("force_update") or kwargs.get("update_fields"):
            raise ValueError("Conserva el original y crea una revisión.")
        kwargs["force_insert"] = True
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("El historial se conserva.")


class FundPlan(_History):
    """Configuration only, never a trading account, permission or credential."""
    fund = models.CharField(max_length=40)
    revision = models.PositiveIntegerField()
    master = models.CharField(max_length=40)
    currency = models.CharField(max_length=3, default="USD")
    book = models.CharField(max_length=1, default="A")
    instruments = models.JSONField()
    first_period = models.PositiveIntegerField()
    first_cut = models.DateTimeField()
    interval_days = models.PositiveSmallIntegerField()
    author = models.PositiveBigIntegerField()

    class Meta(_History.Meta):
        constraints = [
            models.UniqueConstraint(fields=["fund", "revision"], name="plan_fund_revision"),
            models.CheckConstraint(condition=models.Q(book="A", currency="USD", first_period__gt=0,
                interval_days__in=(1, 7), revision__gt=0), name="plan_pamm_a_only"),
        ]


class ReviewEvent(_History):
    plan = models.ForeignKey(FundPlan, on_delete=models.PROTECT)
    actor = models.PositiveBigIntegerField()
    action = models.CharField(max_length=20)
    case = models.CharField(max_length=64, db_index=True)
    step = models.PositiveIntegerField()
    detail = models.JSONField()

    class Meta(_History.Meta):
        constraints = [models.UniqueConstraint(fields=["case", "step"], name="pamm_review_once")]


class CloseProof(_History):
    """A verified receipt and its subsequent revisions. Never a DEMO record."""
    close = models.ForeignKey(RealPammClose, on_delete=models.PROTECT)
    plan = models.ForeignKey(FundPlan, on_delete=models.PROTECT)
    version = models.PositiveIntegerField()
    receipt = models.CharField(max_length=128, unique=True)
    digest = models.CharField(max_length=64, unique=True)
    evidence = models.JSONField()
    projection = models.JSONField()

    class Meta(_History.Meta):
        constraints = [models.UniqueConstraint(fields=["close", "version"], name="pamm_one_proof_version")]


class OrderTicket(models.Model):
    """A local intent. The only dispatch target in this release is the rehearsal."""
    plan = models.ForeignKey(FundPlan, on_delete=models.PROTECT)
    key = models.CharField(max_length=64, unique=True)
    period = models.PositiveIntegerField()
    symbol = models.CharField(max_length=24)
    signed_units = models.DecimalField(max_digits=25, decimal_places=8)
    reduce_only = models.BooleanField()
    state = models.CharField(max_length=24)
    external_ref = models.CharField(max_length=128, blank=True)
    filled = models.DecimalField(max_digits=25, decimal_places=8, default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_permissions = ()
        constraints = [models.CheckConstraint(condition=models.Q(filled__gte=0) & ~models.Q(signed_units=0),
                                               name="pamm_ticket_units")]


class Distribution(_History):
    """One append-only statement per proof. Member keys never go to financial summaries."""
    proof = models.OneToOneField(CloseProof, on_delete=models.PROTECT)
    body = models.JSONField()
    digest = models.CharField(max_length=64)


class ExecutionClaim(_History):
    """One master alias per source. A correction can only reuse its own references."""
    master = models.CharField(max_length=40)
    reference = models.CharField(max_length=140)
    close = models.ForeignKey(RealPammClose, on_delete=models.PROTECT)

    class Meta(_History.Meta):
        constraints = [models.UniqueConstraint(fields=["master", "reference"], name="pamm_master_execution_once")]


class MemberReceipt(_History):
    distribution = models.ForeignKey(Distribution, on_delete=models.PROTECT)
    member = models.PositiveBigIntegerField(db_index=True)
    body = models.JSONField()
    digest = models.CharField(max_length=64)

    class Meta(_History.Meta):
        constraints = [models.UniqueConstraint(fields=["distribution", "member"], name="pamm_one_member_receipt")]


class FeePolicy(_History):
    """An immutable proposal. Its reference identifies one version in a fund."""
    plan = models.ForeignKey(FundPlan, on_delete=models.PROTECT)
    reference = models.CharField(max_length=64)
    terms = models.JSONField()
    digest = models.CharField(max_length=64, unique=True)
    author = models.PositiveBigIntegerField()
    staff_revision = models.PositiveBigIntegerField()
    note = models.CharField(max_length=200)

    class Meta(_History.Meta):
        constraints = [models.UniqueConstraint(fields=("plan", "reference"), name="pamm_fee_terms_ref")]


class FeeDecision(_History):
    policy = models.OneToOneField(FeePolicy, on_delete=models.PROTECT, related_name="decision")
    reviewer = models.PositiveBigIntegerField()
    accepted = models.BooleanField()
    digest = models.CharField(max_length=64)


class FeeAcceptance(_History):
    """Attestation from onboarding, never derived from a settlement or from Admin."""
    decision = models.ForeignKey(FeeDecision, on_delete=models.PROTECT)
    fund = models.CharField(max_length=40)
    lot = models.CharField(max_length=128)
    member = models.PositiveBigIntegerField()
    amount = models.PositiveBigIntegerField()
    digest = models.CharField(max_length=64)
    evidence = models.CharField(max_length=128, unique=True)
    accepted_at = models.DateTimeField()

    class Meta(_History.Meta):
        constraints = [models.UniqueConstraint(fields=("fund", "lot"), name="pamm_fee_accept_once")]


class FlowPolicy(_History):
    """Internal cutoff rules. A new version never changes an accepted request."""
    plan = models.ForeignKey(FundPlan, on_delete=models.PROTECT)
    author = models.PositiveBigIntegerField()
    lead_minutes = models.PositiveIntegerField()
    cancel_minutes = models.PositiveIntegerField()
    review_hours = models.PositiveIntegerField()


class FlowRequest(_History):
    """Private verified instruction. One pending reservation per direction and lot."""
    plan = models.ForeignKey(FundPlan, on_delete=models.PROTECT)
    agreement = models.ForeignKey(FeeAcceptance, on_delete=models.PROTECT)
    policy = models.ForeignKey(FlowPolicy, null=True, on_delete=models.PROTECT)
    reference = models.CharField(max_length=128, unique=True)
    evidence = models.CharField(max_length=128, unique=True)
    kind = models.CharField(max_length=8)
    value = models.PositiveBigIntegerField()
    requested_at = models.DateTimeField()
    due = models.DateTimeField()
    cancel_until = models.DateTimeField()
    review_at = models.DateTimeField()
    digest = models.CharField(max_length=64)

    class Meta(_History.Meta):
        constraints = [models.CheckConstraint(condition=(
            models.Q(kind="withdraw", value__gte=1, value__lte=10000) |
            models.Q(kind="deposit", value__gte=1)), name="pamm_flow_valid_size")]


class FlowEvent(_History):
    request = models.ForeignKey(FlowRequest, related_name="events", on_delete=models.PROTECT)
    kind = models.CharField(max_length=16)
    reference = models.CharField(max_length=128, unique=True)
    occurred_at = models.DateTimeField()


class FlowReceipt(_History):
    """A movement is booked once even if the trading results are later corrected."""
    request = models.OneToOneField(FlowRequest, related_name="receipt", on_delete=models.PROTECT)
    proof = models.ForeignKey(CloseProof, on_delete=models.PROTECT)
    body = models.JSONField()
    digest = models.CharField(max_length=64)
