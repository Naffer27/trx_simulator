from django import template
from django.db import DatabaseError
from django.urls import NoReverseMatch, reverse

from simulator.antifraud import overview, pilot
from simulator.fraud_admin import reviewer

register = template.Library()


@register.simple_tag(takes_context=True)
def fraud_summary(context, mode):
    request = context.get("request")
    if not request or not getattr(request, "user", None):
        return None
    try:
        target = {"ops":"simulator:ops_panel", "metrics":"simulator:crm_metrics"}.get(mode)
        if not target or request.path != reverse(target) or not reviewer(request):
            return None
        scopes = ["sample", "pilot"] if pilot() else ["sample"]
        return {"url":reverse("admin:simulator_fraudcase_changelist"),
                "rows":[(scope, overview(scope)) for scope in scopes]}
    except (ValueError, DatabaseError, NoReverseMatch):
        return {"unavailable":True}
