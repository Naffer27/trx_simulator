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
            data = totals()
            from simulator.aml_models import CountryRule
            from simulator.geography_watch import summary
            data["geo"] = summary()
            data["geo_admin"] = admin.site.get_model_admin(CountryRule).has_view_permission(request)
            return data
    except (DatabaseError, NoReverseMatch):
        return {"unavailable": True}


@register.simple_tag(takes_context=True)
def geo_prompt(context):
    from simulator.geography import prompt
    from simulator.aml import enabled
    request = context.get("request")
    try:
        return getattr(request,"user",None) and enabled() and prompt(request.user)
    except DatabaseError:
        return False
