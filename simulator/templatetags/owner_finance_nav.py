from django import template

from ..owner_finance import permitted

register = template.Library()


@register.simple_tag(takes_context=True)
def can_open_finance(context):
    request = context.get("request")
    return bool(request and permitted(request))
