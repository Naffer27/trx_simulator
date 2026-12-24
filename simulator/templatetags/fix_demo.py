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
