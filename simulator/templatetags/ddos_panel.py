from django import template

from simulator import ddos

register = template.Library()


@register.simple_tag(takes_context=True)
def traffic_summary(context):
    request = context.get('request')
    if ddos.permitted(request):
        return ddos.snapshot()
    return None
