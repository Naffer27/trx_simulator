from datetime import timezone as datetime_timezone
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from simulator.permission_levels import is_owner_root
from . import services
from .ib_volume import PolicyForm, current_policy, save_policy
from .models import IBVolumeFill, IBVolumePolicy, Pool


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
@timezone.override(datetime_timezone.utc)
def ib_settings(request, pool_id):
    services.local_only()
    if not services.ops(request.user):
        raise PermissionDenied
    may_change = is_owner_root(request.user)
    if request.method == "POST" and not may_change:
        raise PermissionDenied
    pool = get_object_or_404(Pool, pk=pool_id)
    now = timezone.now()
    current = current_policy(pool, now)
    history = pool.ib_policies.select_related("author").order_by("-pk")
    latest = history.first()
    pending = history.filter(replaced_by__isnull=True, effective_from__gt=now).first()
    form = PolicyForm(request.POST if request.method == "POST" else None, initial={
        "enabled": current.enabled if current else False,
        "sides": current.sides if current else IBVolumePolicy.Sides.OPEN,
        "funding": current.funding if current else IBVolumePolicy.Funding.BROKER,
        "fixed_rate": current.fixed_rate if current else None,
        "previous": latest.pk if latest else 0,
    })
    if request.method == "POST" and form.is_valid():
        try:
            save_policy(pool, request.user, form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            return redirect("ib_settings", pool_id=pool.pk)
    example = None
    if current and current.enabled and current.fixed_rate is not None:
        example = current.fixed_rate * Decimal("0.50")
    fills = IBVolumeFill.objects.filter(order__pool=pool).select_related("policy", "order").order_by("-executed_at", "-pk")
    return render(request, "pamm_wallet/ib_settings.html", {
        "page": "ops", "is_ops": True, "pool": pool, "scoped_pool_id": pool.pk, "can_edit": may_change,
        "form": form, "current": current, "pending": pending, "history": history[:30],
        "fills": fills[:50], "example": example, "now": now,
    }, status=400 if request.method == "POST" else 200)
