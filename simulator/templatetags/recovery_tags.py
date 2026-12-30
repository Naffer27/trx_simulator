from django import template
from simulator import recovery_center

register = template.Library()


@register.simple_tag(takes_context=True)
def recovery_summary(context):
    if recovery_center.permitted(context.get("request")):
        return recovery_center.snapshot()
