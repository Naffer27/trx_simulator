"""Versioned overnight terms. These records are proposals, never payment instructions."""
from datetime import date
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from market_data.symbol_specs import get_spec, normalize_symbol
from .models import TradingAccount

WEEK = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def multiplier(label):
    return models.PositiveSmallIntegerField(label, validators=[MaxValueValidator(7)])


class SwapRule(models.Model):
    class Basis(models.TextChoices):
        CASH = "CASH", "USD por lote y día"
        POINTS = "POINTS", "Puntos por día"
        YEAR360 = "YEAR360", "Porcentaje anual / 360"
        YEAR365 = "YEAR365", "Porcentaje anual / 365"
        FREE = "FREE", "Exención expresa"

    symbol = models.CharField("Instrumento", max_length=12)
    account_type = models.CharField("Tipo de cuenta", max_length=10, choices=TradingAccount.ACCOUNT_TYPES)
    product = models.SlugField("Código de producto", max_length=32, blank=True, default="",
                               help_text="Opcional. Dejar vacío para la tarifa general del tipo de cuenta.")
    valid_from = models.DateField("Desde")
    valid_until = models.DateField("Hasta", help_text="Última fecha de corte incluida.")
    basis = models.CharField("Base de cálculo", max_length=10, choices=Basis.choices)
    buy = models.DecimalField("Compra", max_digits=16, decimal_places=8, blank=True, null=True)
    sell = models.DecimalField("Venta", max_digits=16, decimal_places=8, blank=True, null=True)
    point_usd = models.DecimalField(
        "USD por punto y lote", max_digits=18, decimal_places=8, blank=True, null=True,
        validators=[MinValueValidator(0)], help_text="Solo para puntos. Usar el valor de la ficha del instrumento.",
    )
    zone = models.CharField("Zona horaria del corte", max_length=64, help_text="Zona IANA, por ejemplo America/New_York.")
    cutoff = models.TimeField("Hora local de corte")
    mon = multiplier("Lunes")
    tue = multiplier("Martes")
    wed = multiplier("Miércoles")
    thu = multiplier("Jueves")
    fri = multiplier("Viernes")
    sat = multiplier("Sábado")
    sun = multiplier("Domingo")
    exceptions = models.JSONField("Excepciones", default=dict, blank=True)
    reference = models.CharField("Fuente y motivo", max_length=200, help_text="Indica si es un supuesto o la referencia de la tarifa.")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, editable=False, related_name="+")
    created_at = models.DateTimeField("Guardada", auto_now_add=True)

    class Meta:
        verbose_name = "tarifa de swap (simulación)"
        verbose_name_plural = "Swaps · simulación sin cobro"
        ordering = ("symbol", "account_type", "product", "-valid_from")
        constraints = [
            models.UniqueConstraint(fields=("symbol", "account_type", "product", "valid_from"),
                                    name="swap_version_per_scope"),
            models.CheckConstraint(condition=models.Q(valid_until__gte=models.F("valid_from")),
                                   name="swap_valid_interval"),
        ]

    def __str__(self):
        return f"{self.symbol} · {self.account_type} · {self.product or 'General'} · {self.valid_from}"

    def clean(self):
        super().clean()
        errors = {}
        self.product = (self.product or "").strip().upper()
        self.symbol = normalize_symbol(self.symbol or "")
        try:
            get_spec(self.symbol)
        except KeyError:
            errors["symbol"] = "El instrumento debe estar en el catálogo de Money."
        try:
            ZoneInfo(self.zone or "")
        except (ZoneInfoNotFoundError, ValueError):
            errors["zone"] = "Indica una zona horaria válida."
        if self.valid_from and self.valid_until and self.valid_until < self.valid_from:
            errors["valid_until"] = "El fin debe ser igual o posterior al inicio."
        if self.basis == self.Basis.FREE:
            if self.buy is not None or self.sell is not None:
                errors["basis"] = "Una exención no admite tarifas."
        elif self.buy is None or self.sell is None:
            errors["basis"] = "Indica ambas tarifas. Escribe cero si la tasa es cero."
        if self.basis == self.Basis.POINTS:
            if not self.point_usd or self.point_usd <= 0:
                errors["point_usd"] = "Indica el valor positivo de un punto en USD por lote."
        elif self.point_usd is not None:
            errors["point_usd"] = "Este valor solo corresponde a tarifas en puntos."
        if not isinstance(self.exceptions, dict):
            raise ValidationError("Las excepciones deben ser fechas con multiplicadores.")
        for key, value in self.exceptions.items():
            try:
                day = date.fromisoformat(key)
            except (ValueError, TypeError):
                raise ValidationError("Fecha excepcional no válida.") from None
            if (key != day.isoformat() or type(value) is not int or not 0 <= value <= 7
                    or not self.valid_from or not self.valid_until or not self.valid_from <= day <= self.valid_until):
                raise ValidationError("Las excepciones requieren una fecha dentro de la vigencia y un factor de 0 a 7.")
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Crea otra versión en vez de sustituir una tarifa guardada.")
        self.full_clean()
        kwargs["force_insert"] = True
        super().save(*args, **kwargs)


def schedule(symbol, account_type, product, end):
    """Read one consistent set for the full preview, including expired versions."""
    product = product.strip().upper()
    return list(SwapRule.objects.filter(symbol=normalize_symbol(symbol), account_type=account_type,
                                        product__in=("", product), valid_from__lte=end)
                .order_by("-product", "-valid_from"))


def rule_on(versions, day):
    # Specific terms outrank general ones. Once a version expires, never
    # revive an older (or generic) price to fill the gap.
    for version in versions:
        if version.valid_from <= day:
            return version if day <= version.valid_until else None
    return None
