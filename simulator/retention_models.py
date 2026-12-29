"""Audit-only tables. Never reference live accounts via cascading foreign keys."""
import uuid
from django.db import models
from django.utils import timezone


STREAMS = (("user", "Acciones de usuario"), ("broker", "Eventos del bróker"))


class AuditPolicy(models.Model):
    stream = models.CharField(max_length=8, choices=STREAMS, unique=True)
    days = models.PositiveIntegerField(null=True)
    proposed_days = models.PositiveIntegerField(null=True)
    proposer = models.PositiveBigIntegerField(null=True)
    revision = models.PositiveIntegerField(default=0)
    approved_by = models.PositiveBigIntegerField(null=True)
    approved_at = models.DateTimeField(null=True)

    class Meta:
        default_permissions = ()
        permissions = (
            ("export_audit_center", "Exportar resúmenes del Centro de Auditoría"),
            ("manage_audit_center", "Proponer conservación y gestionar reservas de auditoría"),
        )


class AuditHold(models.Model):
    stream = models.CharField(max_length=8, choices=STREAMS)
    source_id = models.PositiveBigIntegerField()
    created = models.DateTimeField(default=timezone.now)
    by = models.PositiveBigIntegerField()
    reason = models.CharField(max_length=160)

    class Meta:
        default_permissions = ()
        unique_together = (("stream", "source_id"),)


class AuditBatch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    stream = models.CharField(max_length=8, choices=STREAMS)
    created = models.DateTimeField(default=timezone.now)
    size = models.PositiveIntegerField()
    digest = models.CharField(max_length=64)
    verified = models.DateTimeField(null=True)
    removal_by = models.PositiveBigIntegerField(null=True)
    confirmed_by = models.PositiveBigIntegerField(null=True)
    policy_version = models.PositiveIntegerField(null=True)
    retired = models.DateTimeField(null=True)

    class Meta:
        default_permissions = ()


class AuditSnapshot(models.Model):
    batch = models.UUIDField(db_index=True)
    stream = models.CharField(max_length=8, choices=STREAMS)
    source_id = models.PositiveBigIntegerField()
    stamp = models.DateTimeField(db_index=True)
    scope = models.CharField(max_length=10, db_index=True)
    payload = models.JSONField()
    checksum = models.CharField(max_length=64)
    event = models.CharField(max_length=80, db_index=True)
    request_id = models.CharField(max_length=80, db_index=True, blank=True)

    class Meta:
        default_permissions = ()
        unique_together = (("stream", "source_id"),)


class AuditActivity(models.Model):
    created = models.DateTimeField(default=timezone.now, db_index=True)
    actor = models.PositiveBigIntegerField(null=True)
    action = models.CharField(max_length=48)
    reference = models.CharField(max_length=100, blank=True)
    reason = models.CharField(max_length=160, blank=True)

    class Meta:
        default_permissions = ()


class AuditRetry(models.Model):
    created = models.DateTimeField(default=timezone.now)
    stream = models.CharField(max_length=8, choices=STREAMS)
    payload = models.JSONField()
    attempts = models.PositiveIntegerField(default=0)
    next_try = models.DateTimeField(default=timezone.now, db_index=True)
    error = models.CharField(max_length=80)

    class Meta:
        default_permissions = ()


class AuditRun(models.Model):
    created = models.DateTimeField(default=timezone.now, db_index=True)
    finished = models.DateTimeField(null=True)
    saved = models.PositiveIntegerField(default=0)
    recovered = models.PositiveIntegerField(default=0)
    error = models.CharField(max_length=80, blank=True)

    class Meta:
        default_permissions = ()

