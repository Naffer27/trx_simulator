from decimal import Decimal, localcontext
from fractions import Fraction

from django import template
from simulator.pamm_demo_views import pamm_enabled, pamm_ops_access, pamm_preview_ops_access

register = template.Library()


register.simple_tag(pamm_enabled)
register.simple_tag(pamm_ops_access)
register.simple_tag(pamm_preview_ops_access)


@register.filter
def pamm_number(value, places=2):
    value = Fraction(value)
    with localcontext() as ctx:
        ctx.prec = 48
        number = Decimal(value.numerator) / Decimal(value.denominator)
        return f"{number:,.{int(places)}f}".translate(str.maketrans({",": ".", ".": ","}))


@register.filter
def usd(value):
    return "$" + pamm_number(value)


@register.simple_tag
def pamm_staff_configured():
    """Match the staff preview's routing decision without opening its config."""
    from simulator.pamm_staff_portal import config_file
    try:
        return config_file().is_file()
    except OSError:
        return False
