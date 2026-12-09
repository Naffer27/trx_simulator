"""Public strategy prices and private contracts are versioned independently in the rehearsal."""
from datetime import timezone as dt_timezone

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from simulator.models import PammSuccessFee
from simulator.pamm_demo_views import STRATEGIES
from simulator.permission_levels import is_owner_root
from . import watermarks
from .models import Pool, RedemptionPolicy, SubscriptionPolicy, WatermarkRule


class RateForm(forms.Form):
    previous = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    percent = forms.DecimalField(min_value=0, max_value=100, max_digits=5, decimal_places=2,
                                 label="Porcentaje", widget=forms.NumberInput(attrs={"step": ".01"}))


class ScheduledRateForm(RateForm):
    effective_at = forms.DateTimeField(
        label="En vigor desde (UTC)", input_formats=["%Y-%m-%dT%H:%M"],
        widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}),
    )


class SubscriptionForm(forms.Form):
    previous = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    accepting = forms.TypedChoiceField(label="Nuevos aportes", choices=(("open", "Abiertos"), ("paused", "Pausados")),
                                      coerce=lambda value: value == "open")


class RedemptionForm(forms.Form):
    previous = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    mode = forms.ChoiceField(choices=RedemptionPolicy.Mode.choices, label="Precio del rescate")


class WatermarkForm(forms.Form):
    previous = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    period = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    mode = forms.ChoiceField(choices=WatermarkRule.Mode.choices, label="Máximo de referencia")


class ContractForm(RateForm):
    reference = forms.CharField(max_length=120, label="Referencia del acuerdo interno")


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def fee_settings(request, pool_id, *, admin_site=None):
    from .services import local_only, ops
    local_only()
    if not ops(request.user):
        raise PermissionDenied
    pool = get_object_or_404(Pool, pk=pool_id)
    editable = is_owner_root(request.user)
    financial_actions = {"tarifa", "contrato", "programar", "retirar_programacion"}
    finance_editable = editable and admin_site is not None
    if request.method == "POST" and (not editable or (
            request.POST.get("action") in financial_actions and not finance_editable)):
        raise PermissionDenied

    options = {spec[0]: spec[1] for spec in STRATEGIES}
    options.setdefault(pool.fee_strategy, pool.name)
    strategy = pool.fee_strategy if admin_site else request.GET.get("estrategia", pool.fee_strategy)
    if strategy not in options:
        raise Http404
    error = ""
    with transaction.atomic():
        pool = Pool.objects.select_for_update().get(pk=pool.pk)
        now = timezone.now()
        public = PammSuccessFee.current(strategy, at=now)
        upcoming = PammSuccessFee.objects.filter(strategy=strategy, withdrawn_at__isnull=True, effective_at__gt=now).order_by("effective_at").first()
        gate = SubscriptionPolicy.current(strategy)
        gate_form = SubscriptionForm(request.POST if request.POST.get("action") == "aportes" else None,
                                     prefix="gate", initial={"previous": gate.pk if gate else 0,
                                     "accepting": "open" if gate is None or gate.accepting else "paused"})
        schedule_form = ScheduledRateForm(request.POST if request.POST.get("action") == "programar" else None,
                                          prefix="schedule", initial={"previous": public.pk if public else 0})
        latest = pool.master_contracts.filter(master_id=pool.master_id).order_by("-pk").first()
        action = request.POST.get("action")
        rate_form = RateForm(request.POST if action == "tarifa" else None, prefix="public",
                             initial={"previous": public.pk if public else 0,
                                      "percent": PammSuccessFee.percent_for(public)})
        contract_form = ContractForm(request.POST if action == "contrato" else None, prefix="contract",
                                     initial={"previous": latest.pk if latest else 0,
                                              "percent": latest.share_percent if latest else None})
        policy = RedemptionPolicy.current(strategy)
        mode = policy.mode if policy else RedemptionPolicy.Mode.CLOSE
        pricing_form = RedemptionForm(request.POST if action == "rescate" else None, prefix="rescate",
                                      initial={"previous": policy.pk if policy else 0, "mode": mode})
        first_period = pool.next_period + int(pool.periods.filter(number=pool.next_period).exists())
        first_watermark = first_period
        if first_watermark == pool.next_period and pool.movements.filter(
                period=pool.next_period, cancelled=False).exists():
            first_watermark += 1
        last_rule = pool.watermark_rules.order_by("-pk").first()
        next_mode = watermarks.configured_mode(pool, first_watermark)
        watermark_form = WatermarkForm(request.POST if action == "maximo" else None, prefix="hwm",
                                      initial={"previous": last_rule.pk if last_rule else 0,
                                               "period": first_watermark, "mode": next_mode})
        if request.method == "POST":
            if action == "maximo" and strategy == pool.fee_strategy:
                if watermark_form.is_valid():
                    data = watermark_form.cleaned_data
                    if (data["previous"], data["period"]) != (last_rule.pk if last_rule else 0, first_watermark):
                        error = "La ficha o el período cambió. Revisa la vigencia antes de guardar."
                    else:
                        if next_mode != data["mode"]:
                            pool.watermark_rules.create(mode=data["mode"], from_period=first_watermark, author=request.user)
                        return redirect(request.get_full_path())
            elif action == "aportes":
                if gate_form.is_valid():
                    data = gate_form.cleaned_data
                    if data["previous"] != (gate.pk if gate else 0):
                        error = "El estado cambió. Recarga la ficha antes de guardar."
                    else:
                        if data["accepting"] != (gate is None or gate.accepting):
                            SubscriptionPolicy.objects.create(strategy=strategy, accepting=data["accepting"], author=request.user)
                        return redirect(request.get_full_path())
            elif action == "retirar_programacion":
                if upcoming is None or str(upcoming.pk) != request.POST.get("version"):
                    error = "La programación cambió o ya entró en vigor. Recarga la ficha."
                else:
                    upcoming.withdrawn_at = now
                    upcoming.withdrawn_by = request.user
                    upcoming.save(update_fields=["withdrawn_at", "withdrawn_by"])
                    return redirect(request.get_full_path())
            elif action == "programar":
                with timezone.override(dt_timezone.utc):
                    valid = schedule_form.is_valid()
                if valid:
                    data = schedule_form.cleaned_data
                    if data["previous"] != (public.pk if public else 0):
                        error = "La tarifa vigente cambió. Recarga la ficha."
                    elif upcoming:
                        error = "Ya hay una tarifa programada para esta estrategia."
                    elif data["effective_at"] <= now:
                        schedule_form.add_error("effective_at", "Selecciona una fecha y hora futura en UTC.")
                    elif data["percent"] == PammSuccessFee.percent_for(public):
                        schedule_form.add_error("percent", "La tarifa indicada ya está vigente.")
                    else:
                        PammSuccessFee.objects.create(strategy=strategy, percent=data["percent"],
                                                      effective_at=data["effective_at"], author=request.user)
                        return redirect(request.get_full_path())
            elif action == "rescate":
                if pricing_form.is_valid():
                    data = pricing_form.cleaned_data
                    if data["previous"] != (policy.pk if policy else 0):
                        error = "La modalidad cambió. Recarga la página antes de guardar."
                    else:
                        if mode != data["mode"]:
                            RedemptionPolicy.objects.create(strategy=strategy, mode=data["mode"], author=request.user)
                        return redirect(request.get_full_path())
            elif action not in ("tarifa", "contrato"):
                error = "Selecciona una configuración."
            else:
                form, before = (rate_form, public) if action == "tarifa" else (contract_form, latest)
                if form.is_valid():
                    data = form.cleaned_data
                    if data["previous"] != (before.pk if before else 0):
                        error = "La configuración cambió. Recarga la página antes de guardar."
                    else:
                        if action == "tarifa":
                            if data["percent"] != PammSuccessFee.percent_for(public):
                                PammSuccessFee.objects.create(strategy=strategy, percent=data["percent"], author=request.user)
                        elif not latest or (latest.share_percent, latest.reference) != (data["percent"], data["reference"]):
                            pool.master_contracts.create(master_id=pool.master_id, share_percent=data["percent"],
                                                         reference=data["reference"], from_period=first_period, author=request.user)
                        return redirect(request.get_full_path())
    context = dict(
        pool=pool, page="ops", is_ops=True, scoped_pool_id=pool.pk, editable=editable, finance_editable=finance_editable,
        options=options, strategy=strategy, strategy_name=options[strategy], rate_form=rate_form,
        pricing_form=pricing_form, pricing_label=RedemptionPolicy.Mode(mode).label,
        contract_form=contract_form, public_percent=PammSuccessFee.percent_for(public), latest=latest,
        first_period=first_period, error=error, public_history=PammSuccessFee.objects.filter(strategy=strategy).order_by("-pk")[:20],
        contracts=pool.master_contracts.filter(master_id=pool.master_id).order_by("-pk")[:20],
        gate=gate, gate_form=gate_form, schedule_form=schedule_form, upcoming=upcoming, admin_site=admin_site,
        accepting=gate is None or gate.accepting, watermark_form=watermark_form,
        first_watermark=first_watermark, watermark_label="Único por inversor" if watermarks.investor_method(pool) else "Por aporte")
    template = "pamm_wallet/fee_settings.html"
    if admin_site:
        request.current_app = admin_site.name
        context.update(admin_site.each_context(request), title=f"Ficha de {pool.name}",
                       subscriptions=pool.movements.filter(kind="aporte", cancelled=False)
                       .select_related("wallet__user", "fee_version", "client_fee").order_by("-pk")[:20])
        template = "pamm_wallet/admin_strategy.html"
    return render(request, template, context, status=400 if request.method == "POST" else 200)
