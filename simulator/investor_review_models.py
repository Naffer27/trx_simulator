"""Independent reviewer credentials: never Django users or trading accounts."""
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


def review_expiry():
    return timezone.now() + timedelta(days=7)


class InvestorReviewAccess(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    label = models.CharField('Referencia privada del dueño', max_length=100)
    full_review = models.BooleanField('CRM, Ops y Métricas de revisión', default=False,
        help_text='Fichas de demostración y cifras reales agrupadas. No habilita el admin ni acciones.')
    password_hash = models.CharField(max_length=256, editable=False)
    expires_at = models.DateTimeField('Vence', default=review_expiry)
    revoked_at = models.DateTimeField(null=True, blank=True, editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    totp_secret = models.TextField(blank=True, editable=False)
    totp_confirmed = models.BooleanField(default=False, editable=False)
    last_totp_step = models.BigIntegerField(default=-1, editable=False)
    failed_attempts = models.PositiveIntegerField(default=0, editable=False)
    locked_until = models.DateTimeField(null=True, blank=True, editable=False)
    last_access_at = models.DateTimeField(null=True, blank=True, editable=False)
    confidentiality_accepted_at = models.DateTimeField(null=True, blank=True, editable=False)
    confidentiality_version = models.CharField(max_length=32, blank=True, editable=False)

    class Meta:
        verbose_name = 'Acceso de revisión'
        verbose_name_plural = 'Accesos de revisión'

    def __str__(self):
        return self.label

    def clean(self):
        super().clean()
        if self.expires_at and not timezone.now() < self.expires_at <= timezone.now() + timedelta(days=30):
            raise ValidationError({'expires_at': 'El vencimiento debe estar dentro de los próximos 30 días.'})

    def available(self, now=None):
        now = now or timezone.now()
        return self.revoked_at is None and now < self.expires_at and (
            self.locked_until is None or self.locked_until <= now)


class InvestorReviewEvent(models.Model):
    access = models.ForeignKey(InvestorReviewAccess, on_delete=models.PROTECT, related_name='events')
    event = models.CharField(max_length=20, choices=[('SIGN_IN', 'Entrada verificada'),
        ('ACCEPT', 'Confidencialidad aceptada'), ('VIEW', 'Consulta del resumen'),
        ('VIEW_CRM', 'Consulta del CRM de demostración'), ('VIEW_OPS', 'Consulta de Ops de revisión'),
        ('VIEW_METRICS', 'Consulta de Métricas de revisión'), ('SCOPE_CHANGE', 'Alcance modificado por el dueño'),
        ('SIGN_OUT', 'Salida')])
    created_at = models.DateTimeField(auto_now_add=True)
    notice_version = models.CharField(max_length=32, blank=True)

    class Meta:
        ordering = ('-created_at',)
        verbose_name = 'Evento de revisión'
        verbose_name_plural = 'Auditoría de revisión'
