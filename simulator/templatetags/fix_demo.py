from django import template
from django.core.cache import cache

register = template.Library()


@register.simple_tag
def fix_demo_summary():
    try:
        from simulator.fix_admin import SUMMARY
        return cache.get(SUMMARY)
    except Exception:
        return {"unavailable": True}


@register.simple_tag
def hybrid_demo_summary():
    """Never blend lab aliases, positions or P&L into account metrics."""
    try:
        from simulator.models import HybridTrial
        row = HybridTrial.objects.order_by("-created").first()
        if row:
            data = row.resolution or row.result
            return {k: data[k] for k in ("symbol", "percent", "a", "b", "filled", "pending", "status", "confirmed")}
    except Exception:
        return {"unavailable": True}


@register.simple_tag
def hedge_demo_summary():
    try:
        from simulator.models import HedgeDesk
        from simulator.hedge_admin import summary
        return summary(HedgeDesk.objects.filter(pk=1).first() or HedgeDesk())
    except Exception:
        return {"unavailable": True}
