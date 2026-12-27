"""Review data only. No foreign keys or cascades to customer or payment tables."""
import uuid
from django.db import models


class FraudCase(models.Model):
    class State(models.TextChoices):
        NEW = "new", "Nuevo"
        REVIEW = "review", "En revisión"
        ESCALATED = "escalated", "Escalado"
        CLEAR = "clear", "Descartado"
        REFERRED = "referred", "Derivado a cumplimiento"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    scope = models.CharField(max_length=8)
    pair = models.CharField(max_length=64)
    profiles = models.JSONField()
    signals = models.JSONField()
    priority = models.PositiveSmallIntegerField()
    state = models.CharField(max_length=12, choices=State.choices, default=State.NEW)
    reviewer = models.PositiveBigIntegerField(null=True)
    revision = models.PositiveIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    latest = models.DateTimeField()

    class Meta:
        default_permissions = ()
        verbose_name = verbose_name_plural = "Centro Antifraude"
        constraints = [models.UniqueConstraint(fields=("scope", "pair"), name="mb30_scope_pair")]
        indexes = [models.Index(fields=("scope", "state", "priority"), name="mb30_queue")]

    @property
    def urgency(self):
        return {1: "Baja", 2: "Media", 3: "Alta"}[self.priority]


class FraudEvent(models.Model):
    case_id = models.UUIDField()
    revision = models.PositiveIntegerField()
    actor = models.PositiveBigIntegerField(null=True)
    action = models.CharField(max_length=20)
    reason = models.CharField(max_length=32)
    created = models.DateTimeField(auto_now_add=True)
    evidence = models.JSONField()

    class Meta:
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("case_id", "revision"), name="mb30_event_once")]


class FraudBrowser(models.Model):
    profile = models.PositiveBigIntegerField()
    tag = models.CharField(max_length=64)
    expires = models.DateTimeField(db_index=True)

    class Meta:
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("profile", "tag"), name="mb30_device_once")]


class FraudRun(models.Model):
    scope = models.CharField(max_length=8, primary_key=True)
    checked = models.DateTimeField(null=True)
    matches = models.PositiveIntegerField(default=0)

    class Meta:
        default_permissions = ()


class FraudPolicy(models.Model):
    """Immutable settings for triage only. Cannot enrol users or authorize funds."""
    scope = models.CharField(max_length=8)
    version = models.PositiveIntegerField()
    minutes = models.PositiveSmallIntegerField(default=60)
    movements = models.PositiveSmallIntegerField(default=5)
    high = models.PositiveSmallIntegerField(default=3)
    actor = models.PositiveBigIntegerField()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=("scope", "version"), name="mb30_policy_rev")]
