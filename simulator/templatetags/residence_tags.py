from django import template
from django.contrib import admin
from django.db import DatabaseError
from django.db.models import Count
from django.urls import NoReverseMatch, reverse
from django.utils.http import urlencode

from simulator.models import ResidenceProof
from simulator.ops_history import by_holder
from simulator.reporting_scope import ACCOUNT_SCOPES
from simulator.residence_status import LABELS

register = template.Library()


@register.simple_tag(takes_context=True)
def residence_summary(context, mode):
    request = context.get("request")
    scope = context.get("account_scope")
    target = {"ops": "simulator:ops_panel", "metrics": "simulator:crm_metrics"}.get(mode)
    if not target or scope not in ACCOUNT_SCOPES or not getattr(request, "user", None):
        return
    try:
        reviewer = admin.site.get_model_admin(ResidenceProof)
        if request.path != reverse(target) or not reviewer.has_view_permission(request):
            return
        base = reverse("admin:simulator_residenceproof_changelist")
        qs = by_holder(reviewer.get_queryset(request), "profile__user_id", scope)
        counts = dict(qs.filter(latest_attempt=True).order_by().values_list(
            "validity_code").annotate(total=Count("pk")))
        rows = [(name, counts.get(code, 0), base + "?" + urlencode({
            "ambito": scope, "ultimo": "1", "vigencia": code}))
            for code, name in LABELS.items() if code != "history"]
        return {"scope": ACCOUNT_SCOPES[scope], "rows": rows}
    except (DatabaseError, NoReverseMatch):
        return {"unavailable": True}
