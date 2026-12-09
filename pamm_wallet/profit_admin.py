"""Private configuration for future subscriptions and account-level trader contracts."""
from django import forms
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from simulator.models import PammSuccessFee, Wallet
from .fee_settings import ContractForm
from .models import Pool
from .services import local_only


class ClientRateForm(forms.Form):
    previous = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    percent = forms.DecimalField(label="Tarifa particular (%)", required=False, min_value=0,
                                 max_value=100, max_digits=5, decimal_places=2,
                                 help_text="Deja el campo vacío para usar la tarifa general en los nuevos aportes.")


class TraderShareForm(ContractForm):
    from_period = forms.IntegerField(label="Desde el período", min_value=1)


def selection(request, field):
    value = request.GET.get(field)
    if value is None:
        return None
    if not value.isascii() or not value.isdecimal() or len(value) > 18:
        raise Http404
    return int(value)


@require_http_methods(["GET", "POST"])
@transaction.atomic
def profit_sharing(request, *, admin_site):
    local_only()
    if not admin_site.has_permission(request):
        raise PermissionDenied
    traders = Wallet.objects.filter(pool__isnull=False).select_related("user").distinct().order_by("user__username")
    trader_id = selection(request, "trader")
    trader = get_object_or_404(traders, pk=trader_id) if trader_id is not None else None
    accounts = Pool.objects.filter(master=trader).order_by("name", "execution_account")
    pool_id = selection(request, "cuenta")
    pool = get_object_or_404(accounts.select_for_update(), pk=pool_id) if pool_id is not None else None
    clients = pool.members.exclude(pk=pool.master_id).select_related("user").order_by("user__username") if pool else Wallet.objects.none()
    client_id = selection(request, "cliente")
    client = get_object_or_404(clients, pk=client_id) if client_id is not None else None
    ctx = dict(traders=traders, trader=trader, accounts=accounts, pool=pool, clients=clients, client=client)
    action = request.POST.get("action")
    if request.method == "POST" and (not pool or action not in ("cliente", "contrato") or (action == "cliente" and not client)):
        raise Http404
    if pool:
        first_open = pool.next_period + int(pool.periods.filter(number=pool.next_period).exists())
        contracts = pool.master_contracts.filter(master=trader).order_by("-pk")
        latest = contracts.first()
        current = contracts.filter(from_period__lte=first_open).order_by("-from_period", "-pk").first()
        contract_form = TraderShareForm(request.POST if action == "contrato" else None, prefix="contract",
                                       initial={"previous": latest.pk if latest else 0,
                                                "percent": current.share_percent if current else 100,
                                                "reference": current.reference if current else "",
                                                "from_period": first_open})
        contract_form.fields["percent"].label = "Parte del trader sobre la comisión (%)"
        contract_form.fields["from_period"].min_value = first_open
        if action == "contrato" and contract_form.is_valid():
            data = contract_form.cleaned_data
            if data["previous"] != (latest.pk if latest else 0) or data["from_period"] < first_open:
                contract_form.add_error(None, "El contrato o el período cambió. Actualiza antes de guardar.")
            else:
                pool.master_contracts.create(master=trader, share_percent=data["percent"], reference=data["reference"],
                                             from_period=data["from_period"], author=request.user)
                return redirect(request.get_full_path())
        ctx.update(contract_form=contract_form, contracts=contracts[:20], first_open=first_open,
                   public_rate=PammSuccessFee.percent_for(PammSuccessFee.current(pool.fee_strategy)))
    if client:
        history = pool.client_fees.filter(wallet=client).select_related("author").order_by("-pk")
        latest_rate = history.first()
        initial = {"previous": latest_rate.pk if latest_rate else 0, "percent": latest_rate.percent if latest_rate else None}
        form = ClientRateForm(request.POST if action == "cliente" else None, prefix="client", initial=initial)
        if action == "cliente" and form.is_valid():
            data = form.cleaned_data
            if data["previous"] != initial["previous"]:
                form.add_error(None, "La tarifa del cliente cambió. Actualiza antes de guardar.")
            else:
                if data["percent"] != initial["percent"]:
                    pool.client_fees.create(wallet=client, percent=data["percent"], author=request.user)
                return redirect(request.get_full_path())
        ctx.update(client_form=form, history=history[:20])
    request.current_app = admin_site.name
    return render(request, "pamm_wallet/admin_profit_sharing.html",
                  {**admin_site.each_context(request), **ctx, "title": "Contratos y reparto"},
                  status=400 if request.method == "POST" else 200)
