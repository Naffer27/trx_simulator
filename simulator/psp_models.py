"""Append-only control revisions and one dispatch claim per signed checkout."""
from django.db import models

CHANNELS = (("deposit", "Depósitos"), ("challenge", "Desafíos · pago externo"),
            ("withdraw", "Retiros"))
PROVIDERS = (("luma", "Luma"), ("nowpayments", "NOWPayments"))


class PSPRoute(models.Model):
    id = models.CharField(max_length=40, primary_key=True, editable=False)
    channel = models.CharField(max_length=16, choices=CHANNELS)
    revision = models.PositiveIntegerField()
    primary = models.CharField("Principal de ensayo", max_length=16, choices=PROVIDERS)
    reserve = models.CharField("Respaldo de ensayo", max_length=16, choices=PROVIDERS, blank=True)
    ceiling = models.DecimalField("Tope adicional USD", max_digits=12, decimal_places=2, null=True, blank=True)
    paused = models.BooleanField("Pausar nuevas solicitudes", default=False)
    reason = models.CharField("Motivo", max_length=180)
    actor = models.PositiveBigIntegerField(editable=False)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Centro de Control PSP"
        verbose_name_plural = "Centro de Control PSP"

    def __str__(self):
        return f"{self.get_channel_display()} · v{self.revision}"


class PSPIntent(models.Model):
    # No foreign key to the ledger. An abandoned claim must never cascade into a payment.
    id = models.UUIDField(primary_key=True, editable=False)
    deposit_id = models.PositiveBigIntegerField("Depósito", unique=True)
    channel = models.CharField("Canal", max_length=16, choices=CHANNELS)
    state = models.CharField("Estado", max_length=16, default="sending", choices=(
        ("sending", "Esperando respuesta"), ("review", "Revisar con NOWPayments"),
        ("linked", "Referencia recibida"), ("notified", "Aviso recibido")))
    created = models.DateTimeField("Creada", auto_now_add=True)
    updated = models.DateTimeField("Actualizada", auto_now=True)
    owner = models.PositiveBigIntegerField("Responsable", null=True, editable=False)
    note = models.CharField("Seguimiento interno sin datos personales", max_length=200, blank=True)

    class Meta:
        verbose_name = "Solicitud PSP · NOWPayments"
        verbose_name_plural = "PSP · Seguimiento de solicitudes"

    def __str__(self):
        return f"NOWPayments · {self.deposit_id}"
