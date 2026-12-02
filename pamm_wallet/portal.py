from uuid import uuid4

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from simulator.models import WithdrawalRequest
from simulator.wallet_ledger import InsufficientFunds, get_or_create_wallet

from . import payments, services
from .models import Pool, TrialPayment


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def portal(request, page="home"):
    services.local_only()
    actor = request.user
    is_ops = services.ops(actor)
    if page in ("payments_ops", "pamm_funds") and not is_ops:
        raise PermissionDenied
    error = ""
    if request.method == "POST":
        try:
            if page in ("deposit", "withdraw"):
                payments.submit(actor, page, request.POST.get("amount"), request.POST.get("key"))
            elif page == "payments_ops":
                payments.sign_withdrawal(actor, int(request.POST["withdrawal"]), request.POST["step"])
            else:
                return HttpResponseNotAllowed(["GET"])
            return redirect(page)
        except WithdrawalRequest.DoesNotExist:
            raise Http404
        except InsufficientFunds:
            error = "El saldo disponible de tu billetera no alcanza para este retiro."
        except (KeyError, ValueError):
            error = "Revisa el importe, la referencia o el estado de la solicitud."
    wallet, _ = get_or_create_wallet(actor)
    context = {"page": page, "is_ops": is_ops, "is_master": Pool.objects.filter(master=wallet).exists(),
               "wallet": wallet, "key": uuid4(), "error": error}
    if page == "payments_ops":
        context["pending"] = WithdrawalRequest.objects.filter(
            trialpayment__isnull=False, status=WithdrawalRequest.STATUS_PENDING,
        ).select_related("user", "first_approved_by").order_by("created_at")
    elif page == "pamm_funds":
        context["ops_funds"] = Pool.objects.order_by("name", "pk")
    elif page == "home":
        context["funds"] = services.investment_pools(actor).order_by("name")
        context["entries"] = wallet.transactions.order_by("-pk")[:10]
    elif page == "deposit":
        context["receipts"] = TrialPayment.objects.filter(deposit__user=actor).select_related("deposit").order_by("-deposit_id")[:30]
    elif page == "withdraw":
        context["receipts"] = TrialPayment.objects.filter(withdrawal__user=actor).select_related("withdrawal").order_by("-withdrawal_id")[:30]
    return render(request, "pamm_wallet/portal.html", context, status=400 if error else 200)
