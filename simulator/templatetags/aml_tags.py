from django import template
from django.contrib import admin
from django.db import DatabaseError
from django.urls import reverse, NoReverseMatch

from simulator.aml_center import authorized, totals

register = template.Library()


@register.simple_tag(takes_context=True)
def aml_summary(context):
    request = context.get("request")
    if not getattr(request, "user", None):
        return
    try:
        if request.path not in (reverse("simulator:ops_panel"), reverse("simulator:crm_metrics")):
            return
        if authorized(admin.site, request):
            return totals()
    except (DatabaseError, NoReverseMatch):
        return {"unavailable": True}
