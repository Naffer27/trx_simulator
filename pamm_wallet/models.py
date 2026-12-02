from decimal import Decimal
from django.conf import settings
from django.db import models


class Pool(models.Model):
    name = models.CharField(max_length=80)
    execution_account = models.CharField(max_length=100, unique=True)
    master = models.ForeignKey("simulator.Wallet", on_delete=models.PROTECT)
    members = models.ManyToManyField("simulator.Wallet", related_name="pamm_pools", blank=True)
    equity = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    next_period = models.PositiveIntegerField(default=1)


class Lot(models.Model):
    """One subscription vintage. Canonical fractions preserve its exact unit count and HWM."""
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="lots")
    wallet = models.ForeignKey("simulator.Wallet", on_delete=models.PROTECT)
    units = models.TextField()
    high_water = models.TextField()


class Movement(models.Model):
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="movements")
    wallet = models.ForeignKey("simulator.Wallet", on_delete=models.PROTECT)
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
    fee_entry = models.OneToOneField("simulator.WalletTransaction", null=True, on_delete=models.PROTECT)

    class Meta:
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


class MasterInstruction(models.Model):
    key = models.UUIDField(primary_key=True)
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="instructions")
    period = models.PositiveIntegerField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    adapter = models.TextField()
    symbol = models.CharField(max_length=80)
    side = models.CharField(max_length=4)
    quantity = models.DecimalField(max_digits=24, decimal_places=8)
    status = models.CharField(max_length=20, default="unknown")
    venue_id = models.CharField(max_length=180, blank=True)
    filled = models.DecimalField(max_digits=24, decimal_places=8, default=Decimal(0))
