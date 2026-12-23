from decimal import Decimal
from uuid import uuid4

from django import forms
from django.http import HttpResponse, JsonResponse
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from simulator.models import PammSuccessFee, Wallet
from simulator.wallet_ledger import get_or_create_wallet

from . import admissions, services
from .fund_lifecycle import exit_blocker
from .models import ClientFeeRule, FundListing, Movement, Period, Pool, SubscriptionPolicy, WatermarkRule


class FundForm(forms.Form):
    reference = forms.UUIDField(widget=forms.HiddenInput)
    name = forms.CharField(label="Nombre del fondo", max_length=80)
    description = forms.CharField(label="Estrategia del fondo", max_length=360,
                                  widget=forms.Textarea(attrs={"rows": 3}))
    admission = forms.ChoiceField(label="Acceso al fondo", choices=[("approval", "Con aprobación del gestor"), ("open", "Abierto")], required=False, initial="approval")
    fee = forms.DecimalField(label="Comisión de éxito (%)", max_digits=5, decimal_places=2,
                             min_value=Decimal("0"), max_value=Decimal("100"))
    minimum = forms.DecimalField(label="Aporte mínimo en USD ficticios", max_digits=16,
                                 decimal_places=2, min_value=Decimal("0.01"))
    redemption_minimum = forms.DecimalField(label="Rescate mínimo (% de la participación)",
                                            max_digits=5, decimal_places=2,
                                            min_value=Decimal("0.01"), max_value=Decimal("100"))


def personal_wallet(user):
    services.local_only()
    if not user.is_active or user.is_staff:
        raise PermissionDenied
    wallet, _ = get_or_create_wallet(user)
    return wallet


@require_POST
def signup(request):
    from .staff_integration import require_key
    require_key(request, "signup", "catalogo-alta.json")
    customer = request.POST.get("customer", "")
    password = request.POST.get("password", "")
    if (not customer.isascii() or not customer.isdecimal() or customer.startswith("0")
            or len(customer) > 19 or len(password) != 64):
        return HttpResponse(status=400)
    accounts = get_user_model().objects
    username = f"pamm-cliente-{customer}"
    account = accounts.filter(username=username).first()
    if account is None and request.POST.get("existing_only") == "1":
        return HttpResponse(status=404)
    if account is None:
        account, _ = accounts.get_or_create(username=username, defaults={
            "first_name": request.POST.get("label", "")[:150], "password": make_password(password)})
    if not account.is_active or account.is_staff or account.is_superuser:
        raise PermissionDenied
    return HttpResponse(status=204)


@transaction.atomic
def publish(actor, terms):
    wallet = personal_wallet(actor)
    reference = terms["reference"]
    approval_required = terms.get("admission") != "open"
    previous = FundListing.objects.select_related("pool", "initial_fee").filter(reference=reference).first()
    if previous:
        if previous.pool.retired_at:
            raise ValueError("Este fondo ya se eliminó. Abre Crear mi fondo para una publicación nueva.")
        if (previous.pool.master_id, previous.pool.name, previous.description, previous.initial_fee.percent,
            previous.minimum, previous.redemption_minimum, previous.approval_required) != (wallet.pk, terms["name"], terms["description"],
                    terms["fee"], terms["minimum"], terms["redemption_minimum"], approval_required):
            raise ValueError("Esta publicación ya se confirmó con otras condiciones. Vuelve a abrir Crear mi fondo.")
        return previous
    pool = Pool.objects.create(name=terms["name"], master=wallet, strategy_key=f"fondo-{reference.hex}",
                               execution_account=f"demo-{reference.hex}")
    fee = PammSuccessFee.objects.create(strategy=pool.fee_strategy, percent=terms["fee"], author=actor)
    WatermarkRule.objects.create(pool=pool, mode=WatermarkRule.Mode.INVESTOR, from_period=1, author=actor)
    return FundListing.objects.create(pool=pool, initial_fee=fee, reference=reference,
                                     description=terms["description"], minimum=terms["minimum"], approval_required=approval_required,
                                     redemption_minimum=terms["redemption_minimum"])


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def create(request):
    personal_wallet(request.user)
    return HttpResponse("Crea el borrador desde Mi PAMM en el panel del trader.", status=410)


def wallet_summary(user):
    services.local_only()
    if not user.is_active or user.is_staff:
        raise PermissionDenied
    with transaction.atomic():
        wallet = Wallet.objects.filter(user=user).values("pk", "available_balance").first()
        reservations = []
        if wallet:
            reservations = list(Movement.objects.filter(
                wallet_id=wallet["pk"], kind="aporte", settled=False, cancelled=False
            ).values("pool_id", "pool__name").annotate(amount=Sum("value")).order_by("pool__name", "pool_id"))
        has_profit_credit = bool(wallet) and Period.objects.filter(
            approved_at__isnull=False, statement__has_key="wallet_profits"
        ).filter(Q(statement__profit_entries__has_key=str(wallet["pk"])) |
                 Q(fee_entry__wallet_id=wallet["pk"])).exists()
        return {
            "has_profit_credit": has_profit_credit,
            "investor": user.username,
            "available": format(wallet["available_balance"] if wallet else Decimal("0"), ".2f"),
            "reserved": [{"fund": row["pool__name"], "amount": format(row["amount"], ".2f")}
                         for row in reservations],
        }


@never_cache
@login_required
@require_GET
def catalog(request):
    if request.GET.get("vista") == "wallet":
        return JsonResponse(wallet_summary(request.user))
    wallet = personal_wallet(request.user)
    from django.db.models import Q
    visible = (Q(pool__offer__isnull=True) | Q(pool__offer__terms__visibility="public")
               | Q(pool__offer__readers=request.user) | Q(pool__master=wallet) | Q(pool__members=wallet))
    listings = list(FundListing.objects.filter(visible,pool__retired_at__isnull=True).distinct().select_related("pool__offer").select_related("pool__master__user").order_by("-published_at"))
    joined = set(services.investment_pools(request.user).values_list("pk", flat=True))
    memberships = dict(Pool.members.through.objects.filter(wallet_id=wallet.pk).values_list("pool_id", "pk"))
    latest = {}
    for entry in admissions.FundAccessRequest.objects.filter(wallet=wallet).order_by("pool_id", "-attempt"):
        latest.setdefault(entry.pool_id, entry)
    for listing in listings:
        pool = listing.pool
        listing.membership = memberships.get(pool.pk)
        listing.joined = pool.pk in joined
        listing.admission = latest.get(pool.pk)
        base, personal = ClientFeeRule.effective_terms(pool, wallet.pk)
        split = getattr(base, "total_gain_split", None)
        listing.total_gain_split = split is not None
        listing.gain_percentages = split.percentages if split else None
        listing.fee = personal.percent if personal else PammSuccessFee.percent_for(base)
        listing.accepting = SubscriptionPolicy.is_open(pool.fee_strategy)
    if request.headers.get("Accept") == "application/vnd.moneybroker.pamm-investor+json":
        rows = [{"id": item.pool_id, "account": item.pool.execution_account, "name": item.pool.name,
                 "offer_visible": hasattr(item.pool, "offer"),
                 "offer_terms": item.pool.offer.terms if hasattr(item.pool, "offer") else {},
                 "manager": admissions.display_name(item.pool.master.user), "manager_user": item.pool.master.user.username, "description": item.description,
                 "total_gain_split": item.total_gain_split, "gain_percentages": item.gain_percentages, "rate": item.fee, "minimum": item.minimum, "redemption": item.redemption_minimum,
                 "accepting": item.accepting, "joined": item.joined, "approval_required": item.approval_required,
                 "admission": item.admission.status if item.admission else "",
                 "attempt": item.admission.attempt if item.admission else 0,
                 "membership": item.membership, "own": item.pool.master_id == wallet.pk} for item in listings]
        return JsonResponse({"investor": request.user.username, "balance": wallet.available_balance, "funds": rows})
    return render(request, "pamm_wallet/fund_catalog.html", {"page": "catalog", "listings": listings,
                  "wallet": wallet, "is_master": Pool.objects.filter(master=wallet).exists()})


@never_cache
@login_required
@require_POST
@transaction.atomic
def join(request, pool_id):
    wallet = personal_wallet(request.user)
    pool = get_object_or_404(Pool.objects.select_for_update(), pk=pool_id, listing__isnull=False)
    listing = pool.listing
    offer = getattr(pool, "offer", None)
    if (offer and offer.terms["visibility"] == "private" and offer.owner_id != request.user.pk
            and not offer.readers.filter(pk=request.user.pk).exists() and not pool.members.filter(pk=wallet.pk).exists()):
        from django.http import Http404
        raise Http404
    if request.POST.get("action") == "leave":
        membership = Pool.members.through.objects.filter(pool=pool, wallet=wallet).first()
        if not membership or pool.master_id == wallet.pk or request.POST.get("membership") != str(membership.pk):
            error = "Actualiza el catálogo para comprobar tu acceso al fondo."
        else:
            error = exit_blocker(pool, wallet)
        if not error:
            membership.delete()
        if request.headers.get("Accept") == admissions.MEDIA:
            return JsonResponse({"investor": request.user.username, "fund": pool.pk, "error": error}, status=409 if error else 200)
        messages.info(request, error or "Has salido del fondo.")
        return redirect("fund_catalog")
    member = listing.pool.master_id == wallet.pk or listing.pool.members.filter(pk=wallet.pk).exists()
    if member:
        return redirect(reverse("inversion", args=[pool_id]) + "#aporte-billetera")
    if not SubscriptionPolicy.is_open(listing.pool.fee_strategy):
        messages.info(request, "El fondo tiene los aportes pausados.")
        return redirect("fund_catalog")
    if listing.approval_required:
        entry = admissions.request_access(listing.pool, wallet, request.POST.get("attempt", "0"))
        if request.headers.get("Accept") == admissions.MEDIA:
            return JsonResponse({"investor": request.user.username, "admission": entry.status})
        messages.info(request, "Estado de tu solicitud: " + entry.get_status_display())
        return redirect("fund_catalog")
    listing.pool.members.add(wallet)
    return redirect(reverse("inversion", args=[pool_id]) + "#aporte-billetera")
