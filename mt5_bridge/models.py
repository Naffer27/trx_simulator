"""Vinculo entre un cliente de Money Broker y sus cuentas en el servidor MT5.

Un cliente puede tener VARIAS cuentas MT5 (por eso es FK, no OneToOne): el
CRM se organiza por cliente y cada login MT5 es solo una cuenta mas.

Esta tabla NO guarda dinero de verdad: `last_balance`/`last_equity` son una
copia de lectura para mostrar en el CRM. La fuente de verdad del saldo MT5 es
el servidor MT5. No toca Wallet, TradingAccount ni el ledger.
"""
from django.conf import settings
from django.db import models


class Mt5Account(models.Model):
    STATUS_ACTIVE = "active"
    STATUS_DISABLED = "disabled"
    STATUS_CHOICES = [
        (STATUS_ACTIVE, "Activa"),
        (STATUS_DISABLED, "Desactivada"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="mt5_accounts",
    )
    login = models.BigIntegerField(unique=True, help_text="Numero de cuenta en el servidor MT5")
    server = models.CharField(max_length=80, blank=True, default="")
    group = models.CharField(max_length=80)
    leverage = models.PositiveIntegerField()
    is_demo = models.BooleanField(default=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=STATUS_ACTIVE)

    # Cuenta MB (simulator.TradingAccount) a la que da acceso este login: una
    # cuenta, dos puertas (MB Charts y MT5). Es solo el numero de la cuenta, sin
    # llave foranea a otra app, para no acoplar migraciones ni tocar su tabla.
    mb_account_id = models.PositiveIntegerField(
        null=True, blank=True, unique=True,
        help_text="ID de la cuenta MB vinculada (vacio si es una cuenta MT5 suelta)",
    )

    # Clave de idempotencia de la creacion: repetir la misma solicitud no
    # crea otra cuenta (ni aqui ni en MT5).
    request_id = models.CharField(max_length=64, unique=True)

    # Copia de lectura (no es fuente de verdad).
    last_balance = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    last_equity = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["user", "status"], name="mt5_acct_user_status_idx")]

    def __str__(self):
        kind = "demo" if self.is_demo else "real"
        return f"MT5 {self.login} ({kind}) user={self.user_id}"
