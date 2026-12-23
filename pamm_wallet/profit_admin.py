"""Private configuration for future subscriptions and account-level trader contracts."""
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlencode

from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Prefetch, Subquery
from django.http import Http404
from django.utils import timezone
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from simulator.models import PammSuccessFee, Wallet
from simulator.pamm_contract_forms import ClientRateForm, TraderShareForm, RateForm
from .models import ClientFeeRule, Period, Pool, TotalGainSplit
from .settlement import current_contract
from .services import local_only


def posted_percentages(data):
    field = forms.DecimalField(min_value=0, max_value=100, max_digits=5, decimal_places=2)
    try:
        trader, broker = (field.clean(data.get(key, "").replace(",", ".")) for key in ("split_trader", "split_broker"))
    except ValidationError:
        raise ValueError("Escribe dos porcentajes entre 0 y 100, con hasta dos decimales.") from None
    if trader + broker > 100:
        raise ValueError("La suma del trader y Money debe ser de 100 % o menos.")
    return trader, broker


def selection(request, field):
    value = request.GET.get(field)
    if value is None:
        return None
    if not value.isascii() or not value.isdecimal() or len(value) > 18:
        raise Http404
    return int(value)


def comparison_rows(selected_pool, selected_client):
    latest_fee = ClientFeeRule.objects.filter(pool_id=OuterRef("pool_id"), wallet_id=OuterRef("wallet_id")).order_by("-pk")
    personal_rates = (ClientFeeRule.objects.filter(pk=Subquery(latest_fee.values("pk")[:1]),
                                                  percent__isnull=False, wallet__pamm_pools=F("pool_id"))
                      .exclude(wallet_id=F("pool__master_id")).select_related("wallet__user")
                      .order_by("wallet__user__username"))
    accounts = (Pool.objects.select_related("master__user")
                .annotate(started=Exists(Period.objects.filter(pool_id=OuterRef("pk"), number=OuterRef("next_period"))))
                .prefetch_related(Prefetch("client_fees", queryset=personal_rates, to_attr="personal_rates"))
                .order_by("name", "execution_account"))
    direct_rates = {rule.pool_id: rule.percentages for rule in
                    TotalGainSplit.objects.filter(ended_at__isnull=True).select_related("fee_version")}
    public_rates = {}
    rows = []
    for account in accounts:
        strategy = account.fee_strategy
        if strategy not in public_rates:
            public_rates[strategy] = PammSuccessFee.percent_for(PammSuccessFee.current(strategy))
        general = public_rates[strategy]
        period = account.next_period + int(account.started)
        contract = current_contract(account, period)
        share = contract.share_percent if contract else Decimal(100)
        scopes = [(None, general)] + [(rule.wallet, rule.percent) for rule in account.personal_rates]
        if account == selected_pool and selected_client and all(wallet != selected_client for wallet, _ in scopes):
            scopes.append((selected_client, general))
        for wallet, rate in scopes:
            query = {"trader": account.master_id, "cuenta": account.pk}
            if wallet:
                query["cliente"] = wallet.pk
            gain = Decimal("1000.00")
            direct = direct_rates.get(account.pk)
            if direct:
                rate = 100 - direct["client"]
            fee = (gain * rate / 100).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
            trader_share = direct["trader"] if direct else share
            trader_base = gain if direct else fee
            trader_fee = (trader_base * trader_share / 100).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
            rows.append(dict(pool=account, direct=bool(direct), wallet=wallet, query=urlencode(query), period=period,
                             selected=account == selected_pool and wallet == selected_client,
                             rate=rate, retained=100-rate, share=trader_share, broker_share=direct["broker"] if direct else 100-share,
                             net=gain-fee, trader_fee=trader_fee, broker_fee=fee-trader_fee))
    return rows


@require_http_methods(["GET", "POST"])
def profit_sharing(request, *, admin_site):
    local_only()
    if not admin_site.has_permission(request):
        raise PermissionDenied
    def display(context):
        request.current_app = admin_site.name
        return render(request, "pamm_wallet/admin_profit_sharing.html",
                      {**admin_site.each_context(request), **context, "title": "Contratos y reparto"},
                      status=400 if request.method == "POST" else 200)
    return editor(request, request.user, display)


@transaction.atomic
def editor(request, author, display):
    local_only()
    traders = Wallet.objects.filter(pool__isnull=False).select_related("user").distinct().order_by("user__username")
    trader_id = selection(request, "trader")
    pool_id = selection(request, "cuenta")
    if request.method == "GET" and pool_id is not None and trader_id is None:
        fund = get_object_or_404(Pool.objects.only("master_id"), pk=pool_id)
        query = urlencode({"trader": fund.master_id, "cuenta": fund.pk})
        return redirect(f"{request.path}?{query}")
    trader = get_object_or_404(traders, pk=trader_id) if trader_id is not None else None
    accounts = Pool.objects.filter(master=trader).order_by("name", "execution_account")
    pool = get_object_or_404(accounts.select_for_update(), pk=pool_id) if pool_id is not None else None
    clients = pool.members.exclude(pk=pool.master_id).select_related("user").order_by("user__username") if pool else Wallet.objects.none()
    client_id = selection(request, "cliente") if request.GET.get("cliente") != "" else None
    client = get_object_or_404(clients, pk=client_id) if client_id is not None else None
    if request.method == "GET" and pool is None and client is None:
        initial_trader = trader or traders.first()
        if initial_trader:
            initial_pool = Pool.objects.filter(master=initial_trader).order_by("name", "execution_account").first()
            if initial_pool:
                query = urlencode({"trader": initial_trader.pk, "cuenta": initial_pool.pk})
                return redirect(f"{request.path}?{query}")
    ctx = dict(traders=traders, trader=trader, accounts=accounts, pool=pool, clients=clients, client=client)
    action = request.POST.get("action")
    if request.method == "POST" and (not pool or action not in ("cliente", "contrato", "tarifa", "reparto_total") or (action == "cliente" and not client)):
        raise Http404
    if pool:
        offer_open = hasattr(pool, "offer") and pool.offer.status == "open"
        latest_mode = pool.total_gain_splits.select_related("fee_version").order_by("-pk").first()
        active = bool(latest_mode and latest_mode.ended_at is None)
        revision = f"{latest_mode.pk if latest_mode else 0}:{int(active)}"
        ctx.update(can_set_total_split=offer_open and client is None, total_split_active=active,
                   total_split_revision=revision)
        current_rates = latest_mode.percentages if active else {"trader": 50, "broker": 5, "client": 45}
        ctx["split_values"] = current_rates
        if action == "reparto_total":
            mode = request.POST.get("split_mode")
            if not offer_open or client or request.POST.get("split_pool") != str(pool.pk):
                raise Http404
            if mode not in ("custom", "total", "contract") or request.POST.get("split_revision") != revision:
                ctx["split_error"] = "Las condiciones cambiaron o la selección es inválida. Revisa la versión vigente."
            else:
                # Older admin pages submit “total” to activate the original preset.
                trader_pct, broker_pct = current_rates["trader"], current_rates["broker"]
                if mode == "custom":
                    try:
                        trader_pct, broker_pct = posted_percentages(request.POST)
                    except ValueError as exc:
                        ctx["split_error"] = str(exc)
                        ctx["split_values"] = {"trader": request.POST.get("split_trader", ""),
                                               "broker": request.POST.get("split_broker", ""), "client": ""}
                if "split_error" not in ctx:
                    changed = (trader_pct, broker_pct) != (current_rates["trader"], current_rates["broker"])
                    now = timezone.now()
                    if active and (changed or mode == "contract"):
                        latest_mode.ended_at, latest_mode.ended_by = now, author
                        latest_mode.save(update_fields=["ended_at", "ended_by"])
                    if mode != "contract" and (changed or not active):
                        fee = PammSuccessFee.objects.create(strategy=f"reparto-total-{pool.pk}",
                                                            percent=trader_pct + broker_pct, author=author, effective_at=now)
                        pool.total_gain_splits.create(fee_version=fee, trader_percent=trader_pct)
                    return redirect(request.get_full_path())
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
                                             from_period=data["from_period"], author=author)
                return redirect(request.get_full_path())
        public = PammSuccessFee.current(pool.fee_strategy)
        rate_form = RateForm(request.POST if action == "tarifa" else None, prefix="public",
                             initial={"previous": public.pk if public else 0,
                                      "percent": PammSuccessFee.percent_for(public)})
        if action == "tarifa":
            if client:
                raise Http404
            if rate_form.is_valid():
                data = rate_form.cleaned_data
                if data["previous"] != rate_form.initial["previous"]:
                    rate_form.add_error(None, "La tarifa general cambió. Actualiza antes de guardar.")
                else:
                    if data["percent"] != rate_form.initial["percent"]:
                        PammSuccessFee.objects.create(strategy=pool.fee_strategy, percent=data["percent"], author=author)
                    return redirect(request.get_full_path())
        ctx.update(rate_form=rate_form, contract_form=contract_form, contracts=contracts[:20], first_open=first_open,
                   public_rate=rate_form.initial["percent"])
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
                    pool.client_fees.create(wallet=client, percent=data["percent"], author=author)
                return redirect(request.get_full_path())
        ctx.update(client_form=form, history=history[:20])
    rows = comparison_rows(pool, client)
    ctx.update(rows=rows, preview=next((row for row in rows if row["selected"]), None))
    return display(ctx)
