"""Read-only account picker for MB Charts. Never select an account in the session."""
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.urls import NoReverseMatch, reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import trading_lock
from .models import TradingAccount


@never_cache
@login_required
@require_GET
def chart_accounts(request):
    # A background request must not replace the return URL of a locked tab.
    if trading_lock.enabled() and not trading_lock.is_unlocked(request):
        return JsonResponse({"locked": True}, status=403)

    rows = TradingAccount.objects.filter(
        user=request.user, status="Activo",
        account_type__in=TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES | {"DEMO"},
    ).order_by("pk").values_list("pk", "account_type", "balance")
    accounts = [{
        "id": str(pk), "type": kind, "balance": format(balance, ".2f"),
        "url": reverse("simulator:dashboard_v2_account", args=[pk]),
    } for pk, kind, balance in rows]

    # PAMM is a separate ledger. Its existing manager-only view validates
    # ownership, offer status and staff 2FA independently of personal accounts.
    try:
        pamm = reverse("simulator:pamm_home_charts")
    except NoReverseMatch:
        pamm = None  # Editions without the PAMM portal.
    return JsonResponse({"accounts": accounts, "pamm": pamm})
