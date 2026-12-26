from django import template
from django.db import DatabaseError
from django.db.models import Count, Q
from django.urls import NoReverseMatch, reverse

from ..custody_lab_models import CustodyTrial

register=template.Library()


@register.simple_tag(takes_context=True)
def custody_summary(context):
    req=context.get("request")
    u=getattr(req,"user",None)
    if not (u and u.is_active and u.is_staff and u.is_superuser):
        return None
    try:
        if req.path not in (reverse("simulator:ops_panel"),reverse("simulator:crm_metrics")):
            return None
        data=CustodyTrial.objects.aggregate(count=Count("pk"),open=Count("pk",filter=Q(review="open")),
            alerts=Count("pk",filter=~Q(verdict="balanced")),closed=Count("pk",filter=Q(review="closed")))
        return dict(data,url=reverse("admin:simulator_custodytrial_changelist"))
    except (DatabaseError,NoReverseMatch):
        return {"unavailable":True}
