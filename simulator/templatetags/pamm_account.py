from fractions import Fraction
from django import template
from .pamm_demo import pamm_number

register = template.Library()


@register.filter
def money(value):
    if value is None:
        return "—"
    amount = Fraction(value)
    decimals = 0 if amount.denominator == 1 else 2
    return f"{pamm_number(amount, decimals)} USD"


@register.filter
def result(value):
    if value is None:
        return "—"
    sign = "+" if Fraction(value)>0 else "−" if Fraction(value)<0 else ""
    return sign + money(abs(Fraction(value)))


@register.filter
def tone(value):
    if value is None or not Fraction(value):
        return ""
    return "gain" if Fraction(value) > 0 else "loss"
