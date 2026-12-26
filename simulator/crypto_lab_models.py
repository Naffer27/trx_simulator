"""Versioned proposals only. No production channel reads this table."""
from django.db import models


class CryptoRule(models.Model):
    ACTIONS = (("review", "Revisar"), ("allow", "Permitir"), ("deny", "Restringir"))
    id = models.CharField(primary_key=True, max_length=64)
    country = models.CharField(max_length=2)
    network = models.CharField(max_length=20)
    revision = models.PositiveIntegerField()
    inbound = models.CharField(max_length=6, choices=ACTIONS)
    outbound = models.CharField(max_length=6, choices=ACTIONS)
    daily = models.DecimalField(max_digits=12, decimal_places=2)
    monthly = models.DecimalField(max_digits=12, decimal_places=2)
    reason = models.CharField(max_length=180)
    actor = models.PositiveBigIntegerField()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "regla de ensayo cripto"
        verbose_name_plural = "Laboratorio cripto"
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=("country", "network", "revision"), name="crypto_lab_version"),
            models.CheckConstraint(condition=models.Q(daily__gt=0, monthly__gte=models.F("daily")),
                                   name="crypto_lab_limits"),
        ]
