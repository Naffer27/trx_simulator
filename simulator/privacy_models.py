"""Independent privacy metadata. No cascade to a customer or financial table."""
import uuid
from django.db import models
from django.utils import timezone

KINDS = (
    ("identity", "Identidad y originales"), ("residence", "Domicilio"),
    ("aml", "Declaraciones AML"), ("support", "Adjuntos de soporte"),
    ("treasury", "Evidencias de tesorería"), ("session", "Sesiones y desafíos"),
    ("backup", "Copias de respaldo"),
)


class PrivacyRule(models.Model):
    kind = models.CharField(max_length=16, choices=KINDS, unique=True)
    days = models.PositiveIntegerField(null=True)
    proposal = models.PositiveIntegerField(null=True)
    proposed_by = models.PositiveBigIntegerField(null=True)
    approved_by = models.PositiveBigIntegerField(null=True)
    version = models.PositiveIntegerField(default=0)
    reference = models.CharField(max_length=36, blank=True)
    proposal_ref = models.CharField(max_length=36, blank=True)

    class Meta:
        default_permissions = ()
        permissions = (
            ("view_privacy_center", "Consultar el Centro de Protección de Datos"),
            ("manage_privacy", "Gestionar solicitudes y proponer plazos"),
            ("approve_privacy", "Segunda firma de protección de datos"),
            ("export_privacy", "Exportar el resumen de accesos"),
            ("view_kyc_original", "Consultar originales de identidad"),
            ("reveal_kyc_number", "Revelar el número de documento en Admin"),
        )


class PrivacyCase(models.Model):
    ACTIONS = (("access", "Acceso"), ("rectify", "Rectificación"),
               ("hold", "Reservar"), ("release", "Levantar reserva"),
               ("erase", "Evaluar eliminación"), ("mask", "Evaluar anonimización"))
    kind = models.CharField(max_length=16, choices=KINDS)
    subject = models.PositiveBigIntegerField()
    action = models.CharField(max_length=16, choices=ACTIONS)
    reference = models.CharField(max_length=36, unique=True)
    opened = models.DateTimeField(default=timezone.now)
    proposer = models.PositiveBigIntegerField()
    signer = models.PositiveBigIntegerField(null=True)
    state = models.CharField(max_length=16, default="pending", db_index=True)
    decided = models.DateTimeField(null=True)
    rule_version = models.PositiveIntegerField(default=0)
    hold_id = models.PositiveBigIntegerField(null=True)
    binding = models.CharField(max_length=64, blank=True)

    class Meta:
        default_permissions = ()


class PrivacyAccess(models.Model):
    at = models.DateTimeField(default=timezone.now, db_index=True)
    actor = models.PositiveBigIntegerField()
    action = models.CharField(max_length=40, db_index=True)
    kind = models.CharField(max_length=16, choices=KINDS)
    subject = models.PositiveBigIntegerField(default=0)
    outcome = models.CharField(max_length=16, default="ok")

    class Meta:
        default_permissions = ()


class PrivacyVersion(models.Model):
    token = models.UUIDField(default=uuid.uuid4, unique=True)
    profile_id = models.PositiveBigIntegerField(db_index=True)
    submitted = models.DateTimeField(null=True)
    sealed = models.BinaryField(editable=False)
    originals = models.PositiveSmallIntegerField()
    encrypted_files = models.BooleanField(default=True)

    class Meta:
        default_permissions = ()
