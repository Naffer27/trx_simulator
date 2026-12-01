"""Versioned percentage schedules; no balances or payment instructions."""
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class IBNetworkPercentagePlan(models.Model):
    referral = models.ForeignKey(
        'simulator.Referral', null=True, blank=True, on_delete=models.PROTECT,
        help_text='IB directo al que se aplica. Vacío: programa general.',
    )
    level_1 = models.DecimalField('Nivel 1 (%)', max_digits=6, decimal_places=3, default=Decimal('60'))
    level_2 = models.DecimalField('Nivel 2 (%)', max_digits=6, decimal_places=3, default=Decimal('20'))
    level_3 = models.DecimalField('Nivel 3 (%)', max_digits=6, decimal_places=3, default=Decimal('10'))
    level_4 = models.DecimalField('Nivel 4 (%)', max_digits=6, decimal_places=3, default=Decimal('5'))
    level_5 = models.DecimalField('Nivel 5 (%)', max_digits=6, decimal_places=3, default=Decimal('5'))
    effective_from = models.DateTimeField('Vigente desde', editable=False)
    effective_until = models.DateTimeField('Vigente hasta', null=True, blank=True, editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    reason = models.CharField('Motivo', max_length=240)

    class Meta:
        verbose_name = 'Programa IB por porcentajes'
        verbose_name_plural = 'Programas IB por porcentajes'
        constraints = [
            models.CheckConstraint(
                condition=models.Q(level_1__gte=0, level_2__gte=0, level_3__gte=0, level_4__gte=0, level_5__gte=0),
                name='ib_pct_levels_nonnegative',
            ),
            models.CheckConstraint(
                condition=models.Q(level_1__lte=100-models.F('level_2')-models.F('level_3')-models.F('level_4')-models.F('level_5')),
                name='ib_pct_total_at_most_100',
            ),
            models.CheckConstraint(
                condition=models.Q(effective_until__isnull=True) | models.Q(effective_until__gt=models.F('effective_from')),
                name='ib_pct_valid_interval',
            ),
            models.UniqueConstraint(
                fields=['referral'], condition=models.Q(effective_until__isnull=True, referral__isnull=False),
                name='ib_pct_one_open_per_ib',
            ),
            models.UniqueConstraint(
                models.Value(1), condition=models.Q(effective_until__isnull=True, referral__isnull=True),
                name='ib_pct_one_open_global',
            ),
        ]

    @property
    def percentages(self):
        return tuple(getattr(self, f'level_{i}') for i in range(1, 6))

    def clean(self):
        super().clean()
        values = self.percentages
        if any(v is None or not v.is_finite() or v < 0 or v > 100 for v in values):
            raise ValidationError('Cada porcentaje debe estar entre 0 y 100.')
        if sum(values) > 100:
            raise ValidationError('La suma de los cinco superiores no puede superar el 100% de la comisión directa.')
        if not self.reason.strip():
            raise ValidationError({'reason': 'Indica el motivo del cambio.'})

    def __str__(self):
        return f"{'General' if self.referral_id is None else self.referral.code} · {self.effective_from}"
