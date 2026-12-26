"""Custody rehearsal only. No customer, payment or treasury foreign keys."""
import uuid

from django.db import models

ENTITIES = (("MB", "Money · ensayo"), ("SB", "Segunda entidad · ensayo"))
ASSETS = (("USDT", "USDT · TRC20"), ("USD", "USD · banco"), ("EUR", "EUR · banco"))
PAPERS = (("pending", "Pendiente"), ("requested", "Solicitado"), ("review", "En revisión"))
MODES = (("pending", "Por definir"), ("bank", "Banco"), ("external", "Custodio externo"),
         ("self", "Custodia propia en estudio"))
VERDICTS = (("short", "Faltante"), ("missing", "Sin evidencia"), ("stale", "Evidencia vencida"),
            ("extra", "Excedente"), ("different", "Diferencia de libros"),
            ("review", "Requiere revisión"), ("balanced", "Cuadre simulado"))
REVIEWS = (("open", "Por revisar"), ("escalated", "Escalado"), ("closed", "Cierre de ensayo"))


class CustodyPolicy(models.Model):
    """Each configuration change adds a revision. No activation state."""
    entity = models.CharField(max_length=2, choices=ENTITIES)
    asset = models.CharField(max_length=4, choices=ASSETS)
    version = models.PositiveIntegerField()
    account = models.CharField(max_length=16)
    provider = models.CharField(max_length=10, choices=MODES)
    title = models.CharField(max_length=10, choices=PAPERS)
    separation = models.CharField(max_length=10, choices=PAPERS)
    evidence = models.CharField(max_length=10, choices=PAPERS)
    jurisdiction = models.CharField(max_length=2, blank=True)
    max_age = models.PositiveIntegerField()
    actor = models.PositiveBigIntegerField()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=("entity", "asset", "version"), name="custodylab_revision"),
        ]


class CustodyTrial(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entity = models.CharField(max_length=2, choices=ENTITIES)
    asset = models.CharField(max_length=4, choices=ASSETS)
    revision = models.PositiveIntegerField()
    cutoff = models.DateTimeField()
    fingerprint = models.CharField(max_length=64, unique=True)
    source = models.JSONField()
    result = models.JSONField()
    verdict = models.CharField(max_length=12, choices=VERDICTS)
    review = models.CharField(max_length=10, choices=REVIEWS, default="open")
    actor = models.PositiveBigIntegerField()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
        verbose_name = "corte de custodia de ensayo"
        verbose_name_plural = "Centro de Custodia"
        indexes = [models.Index(fields=["entity", "asset", "created"], name="custodylab_cuts")]


class CustodyEvent(models.Model):
    key = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.PositiveBigIntegerField()
    trial = models.UUIDField(null=True)
    kind = models.CharField(max_length=12)
    details = models.JSONField()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
        indexes = [models.Index(fields=["trial", "created"], name="custodylab_events")]
