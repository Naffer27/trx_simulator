from decimal import Decimal
from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from simulator.permission_levels import is_owner_root
from . import books, services
from .models import Pool, StopOutExecution, StopOutPolicy
from .stopout import margin_level
from .terminal_venue import TerminalVenue


class PolicyForm(forms.Form):
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    enabled = forms.BooleanField(label="Activar supervisión automática", required=False)
    threshold = forms.DecimalField(label="Liquidar por debajo del nivel de margen (%)",
            min_value=Decimal("0.01"), max_digits=7, decimal_places=2)
    priority = forms.ChoiceField(label="Qué posición cerrar primero", choices=StopOutPolicy.Priority.choices)


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def settings_view(request, pool_id):
    services.local_only()
    if not services.ops(request.user):
        raise PermissionDenied
    pool = get_object_or_404(Pool, pk=pool_id)
    supported = books.supported(pool)
    editable = supported and is_owner_root(request.user)
    current = pool.stopout_policies.order_by("-pk").first()
    form = PolicyForm(request.POST if request.method == "POST" else None, initial={
        "version": current.pk if current else 0, "enabled": bool(current and current.enabled),
        "threshold": current.threshold if current else 50,
        "priority": current.priority if current else StopOutPolicy.Priority.LOSS,
    })
    if request.method == "POST":
        if not editable:
            raise PermissionDenied
        if form.is_valid():
            with transaction.atomic():
                locked = services.locked_pool(pool.pk)
                latest = locked.stopout_policies.order_by("-pk").first()
                fields = dict(form.cleaned_data)
                version = fields.pop("version")
                if books.supported(locked) and version == (latest.pk if latest else 0):
                    if not latest or any(getattr(latest, k) != v for k, v in fields.items()):
                        StopOutPolicy.objects.create(pool=locked, author=request.user, **fields)
                    return redirect(request.path)
                form.add_error(None, "La estrategia cambió. Actualiza antes de guardar.")
    positions, equity, used, level = [], None, None, None
    if supported:
        _, positions, _, equity, used = TerminalVenue(pool.execution_account).balances()
        level = margin_level(equity, used)
    events = list(StopOutExecution.objects.filter(policy__pool=pool).select_related(
        "policy", "fill__ticket", "fill__posting", "fill__closes").order_by("-pk")[:50])
    for event in events:
        event.before_pct = margin_level(event.equity_before, event.margin_before)
        event.after_pct = margin_level(event.equity_after, event.margin_after)
    return render(request, "pamm_wallet/stopout.html", dict(pool=pool, is_ops=True, page="ops",
        form=form, supported=supported, editable=editable, current=current, events=events,
        positions=positions, equity=equity, used=used, level=level), status=400 if form.errors else 200)
