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
