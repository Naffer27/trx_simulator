"""Isolated rehearsal data. Deliberately no references to customer or payment tables."""
import uuid
from django.db import models
from django.db.models import F, Q

ENTITIES = (('MB', 'Money · ensayo'), ('SB', 'Segunda entidad ficticia'))
METHODS = (('wire', 'Transferencia bancaria'), ('card', 'Tarjeta'))
CURRENCIES = (('USD', 'USD'), ('EUR', 'EUR'))
MODES = (('review', 'Revisar'), ('pause', 'Pausar'), ('allow', 'Permitir ensayos'))
STATES = (
    ('waiting', 'Esperando pago'), ('verified', 'Autenticada'), ('authorized', 'Autorizada'),
    ('captured', 'Capturada'), ('credited', 'Conciliado'), ('review', 'En revisión'),
    ('declined', 'Rechazado'), ('expired', 'Caducado'), ('refund_pending', 'Devolución por aprobar'),
    ('refunded', 'Devuelto'), ('dispute', 'En disputa'), ('lost', 'Contracargo confirmado'),
)


def cash():
    return models.DecimalField(max_digits=16, decimal_places=2, default=0)


class DepositPolicy(models.Model):
    entity = models.CharField(max_length=2, choices=ENTITIES)
    country = models.CharField(max_length=2)
    method = models.CharField(max_length=4, choices=METHODS)
    currency = models.CharField(max_length=3, choices=CURRENCIES)
    mode = models.CharField(max_length=6, choices=MODES)
    maximum = cash()
    daily = cash()
    monthly = cash()
    version = models.PositiveIntegerField(default=1)
    actor = models.PositiveBigIntegerField()
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=('entity', 'country', 'method', 'currency'), name='depositlab_rule'),
            models.CheckConstraint(condition=Q(maximum__gt=0, daily__gte=F('maximum'),
                                              monthly__gte=F('daily')), name='depositlab_limits'),
        ]


class DepositTrial(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client = models.CharField(max_length=6)
    method = models.CharField(max_length=4, choices=METHODS)
    entity = models.CharField(max_length=2, choices=ENTITIES)
    country = models.CharField(max_length=2)
    currency = models.CharField(max_length=3, choices=CURRENCIES)
    amount = cash()
    received = cash()
    cost = cash()
    balance = cash()
    spent = cash()
    shortfall = cash()
    ib_review = models.BooleanField(default=False)
    admitted = models.BooleanField(default=False)
    version = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=16, choices=STATES)
    reason = models.CharField(max_length=180, blank=True)
    requester = models.PositiveBigIntegerField(null=True)
    actor = models.PositiveBigIntegerField()
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        default_permissions = ()
        verbose_name = 'depósito de ensayo'
        verbose_name_plural = 'Centro de Control de Depósitos'
        indexes = [models.Index(fields=['client','currency','method','created'], name='depositlab_usage')]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0, received__gte=0, cost__gte=0,
                                              cost__lte=F('received'), balance__gte=0,
                                              balance__lte=F('amount'), spent__gte=0, spent__lte=F('amount'),
                                              shortfall__gte=0, shortfall__lte=F('spent')), name='depositlab_values')
        ]


class DepositEvent(models.Model):
    # Revisions and trial events are append-only. No free-text customer input.
    key = models.CharField(max_length=92, unique=True)
    trial = models.UUIDField(null=True)
    actor = models.PositiveBigIntegerField()
    kind = models.CharField(max_length=26)
    outcome = models.CharField(max_length=180)
    snapshot = models.JSONField(default=dict)
    delta = cash()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
        indexes = [models.Index(fields=['trial','created'], name='depositlab_events')]
