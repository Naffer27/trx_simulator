from django import template
from django.urls import reverse

register = template.Library()


@register.simple_tag(takes_context=True)
def fund_url(context, name):
    pool_id = context.get("scoped_pool_id")
    return reverse(name, args=[pool_id] if pool_id is not None else [])
