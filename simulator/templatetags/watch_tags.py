from django import template

from simulator import recovery_center, watch_center

register = template.Library()


@register.inclusion_tag("simulator/watch_summary.html", takes_context=True)
def watch_summary(context):
    if recovery_center.permitted(context.get("request")):
        data = watch_center.snapshot()
        return {"wc": {k: data[k] for k in ("fresh", "last", "faults", "open", "waiting", "idle", "gaps")}}
    return {}
