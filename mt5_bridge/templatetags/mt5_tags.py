"""Etiqueta para que el Panel muestre el boton MT5 solo si MT5 esta encendido."""
from django import template
from django.urls import NoReverseMatch, reverse

register = template.Library()


@register.simple_tag
def mt5_url(account):
    """URL de la cuenta en la pantalla MT5, o '' si MT5 esta apagado (no se muestra nada)."""
    try:
        from mt5_bridge import factory
        if not factory.enabled() or account is None:
            return ""
        return f"{reverse('mt5:accounts')}#mb-{account.pk}"
    except (NoReverseMatch, Exception):
        return ""
