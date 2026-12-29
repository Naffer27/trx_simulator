from django import template
from django.db import DatabaseError
from django.urls import reverse
from simulator.retention import health
from simulator.retention_admin import allowed

register = template.Library()


@register.simple_tag(takes_context=True)
def audit_health(context):
    request = context.get("request")
    if not getattr(request, "user", None):
        return
    if request.path not in (reverse("simulator:ops_panel"), reverse("simulator:crm_metrics")):
        return
    try:
        if allowed(request):
            return health()
    except DatabaseError:
        return {"unavailable": True}


@register.simple_tag(takes_context=True)
def privacy_summary(context):
    from simulator.privacy import allowed as permitted, summary
    request = context.get("request")
    if not getattr(request, "user", None):
        return
    if request.path not in (reverse("simulator:ops_panel"), reverse("simulator:crm_metrics")):
        return
    try:
        if permitted(request):
            return summary()
    except DatabaseError:
        return {"unavailable": True}
