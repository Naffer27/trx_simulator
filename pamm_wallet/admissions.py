"""Admission to trader funds in the fictitious wallet service."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, F, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from .models import FundAccessRequest, Pool
from .services import local_only
from .fund_lifecycle import retirement_blockers

MEDIA = "application/vnd.moneybroker.pamm-investor+json"
State = FundAccessRequest.Status


def display_name(user):
    if user.username.startswith(("pamm-web-", "pamm-cliente-")) and user.first_name:
        return user.first_name
    return user.username


def request_access(pool, wallet, previous):
    latest = pool.access_requests.filter(wallet=wallet).order_by("-attempt").first()
    if latest and (latest.status == State.PENDING or pool.members.filter(pk=wallet.pk).exists() or str(latest.attempt) != previous):
        return latest
    attempt = latest.attempt + 1 if latest else 1
    entry, _ = FundAccessRequest.objects.get_or_create(pool=pool, wallet=wallet, attempt=attempt)
    return entry


@transaction.atomic
def decide(pool, pk, actor, status):
    changed = pool.access_requests.filter(pk=pk, status=State.PENDING).update(
        status=status, decided_by=actor, decided_at=timezone.now())
    entry = get_object_or_404(pool.access_requests, pk=pk)
    if changed and status == State.APPROVED:
        pool.members.add(entry.wallet_id)
    if not changed and entry.status != status:
        return "La solicitud ya se resolvió con una decisión diferente."
    return ""


def fund_summary(pool):
    clients = pool.members.select_related("user").exclude(pk=pool.master_id).order_by("user__username")
    invested = set(pool.lots.exclude(units="0").values_list("wallet_id", flat=True))
    deposits = pool.movements.filter(kind="aporte", cancelled=False)
    pending = set(deposits.filter(settled=False).values_list("wallet_id", flat=True))
    history = set(deposits.filter(settled=True).values_list("wallet_id", flat=True))
    roster = []
    for w in clients:
        status = "Sin aportes"
        if w.pk in invested:
            status = "Con inversión"
        elif w.pk in pending:
            status = "Aporte pendiente de cierre"
        elif w.pk in history:
            status = "Invirtió anteriormente"
        roster.append({"name": display_name(w.user), "position": status})
    requests = []
    for item in pool.access_requests.select_related("wallet__user", "decided_by").order_by("-requested_at", "-pk"):
        requests.append({"id": item.pk, "name": display_name(item.wallet.user), "status": item.get_status_display(),
                         "pending": item.status == State.PENDING, "requested": item.requested_at.strftime("%Y-%m-%d %H:%M:%S"),
                         "decided": item.decided_at.strftime("%Y-%m-%d %H:%M:%S") if item.decided_at else None,
                         "by": display_name(item.decided_by) if item.decided_by_id else None})
    return {"id": pool.pk, "name": pool.name, "manager": display_name(pool.master.user),
            "clients": roster, "requests": requests}


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def manager(request, pool_id):
    local_only()
    pools = Pool.objects.select_related("master__user")
    if request.method == "POST":
        pools = pools.select_for_update()
    pool = get_object_or_404(pools, pk=pool_id,
                             master__user=request.user, listing__isnull=False)
    api = request.headers.get("Accept") == MEDIA
    error = ""
    blockers = retirement_blockers(pool)
    if request.method == "POST" and request.POST.get("action") == "retire":
        if request.POST.get("confirm") != str(pool.pk):
            error = "Confirma que quieres eliminar este fondo."
        elif blockers:
            error = "El fondo sigue activo. Revisa las condiciones para eliminarlo."
        else:
            pool.retired_at = timezone.now()
            pool.save(update_fields=["retired_at"])
            if api:
                return JsonResponse({"retired": pool.pk, "investor": request.user.username})
            messages.success(request, f"Se eliminó {pool.name} del catálogo.")
            return redirect("fund_catalog")
    elif request.method == "POST":
        status = request.POST.get("decision")
        pk = request.POST.get("admission", "")
        if status not in (State.APPROVED, State.REJECTED) or not pk.isascii() or not pk.isdigit() or len(pk)>18:
            error = "Selecciona una solicitud y una decisión válida."
        else:
            error = decide(pool, int(pk), request.user, status)
        if not error and not api:
            messages.success(request, "Decisión registrada.")
            return redirect("fund_manager_clients", pool_id=pool.pk)
    record = {"fund": fund_summary(pool), "blockers": retirement_blockers(pool) if request.method == "POST" else blockers, "investor": request.user.username, "error": error}
    if api:
        return JsonResponse(record, status=409 if error else 200)
    return render(request, "pamm_wallet/manager_clients.html", record, status=409 if error else 200)


@require_GET
def audit(request):
    from .staff_integration import require_key
    require_key(request, "contracts")
    pools = Pool.objects.select_related("master__user").order_by("name", "pk")
    pools = pools.annotate(client_count=Count("members", filter=~Q(members=F("master"))))
    return JsonResponse({"funds": [
        {"id": p.pk, "name": p.name, "manager": display_name(p.master.user), "client_count": p.client_count}
        for p in pools
    ]})
