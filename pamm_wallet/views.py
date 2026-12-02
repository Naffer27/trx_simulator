from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from uuid import uuid4

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from simulator.pamm_demo import OPENING_NAV
from simulator.wallet_ledger import InsufficientFunds
from . import services
from .fictitious_venue import SCENARIOS
from .venue_rehearsal import rehearse
from .models import Movement, Period, Pool


def select_pool(actor, page, pool_id):
    if page == "ops":
        if not services.ops(actor):
            raise PermissionDenied
        funds = Pool.objects.all()
    elif page == "master":
        funds = Pool.objects.filter(master__user=actor)
    else:
        funds = services.investment_pools(actor)
    if pool_id is not None:
        return get_object_or_404(funds, pk=pool_id)
    pool = funds.order_by("pk").first()
    if pool is None:
        raise PermissionDenied
    return pool


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def dashboard(request, page="explorar", pool_id=None):
    services.local_only()
    actor = request.user
    pool = select_pool(actor, page, pool_id)
    is_master = pool.master.user_id == actor.pk
    is_ops = services.ops(actor)
    error = ""
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if page == "inversion" and action == "cancel":
                services.cancel_movement(pool.pk, actor, int(request.POST["movement"]))
            elif page == "inversion" and action == "request":
                services.request_movement(pool.pk, actor, int(request.POST["period"]), request.POST["kind"],
                                          request.POST["value"], request.POST["key"])
            elif page == "ops" and action == "prepare":
                services.prepare(pool.pk, actor, int(request.POST["period"]), request.POST["gross"],
                                 request.POST["free_cash"], revision=int(request.POST.get("revision", 1)))
            elif page == "ops" and action == "withdraw_draft":
                services.withdraw_draft(pool.pk, actor, int(request.POST["period"]),
                                        revision=int(request.POST["revision"]), reason=request.POST.get("reason", ""))
            elif page == "ops" and action == "approve":
                services.approve(pool.pk, actor, int(request.POST["period"]), revision=int(request.POST.get("revision", 1)))
            else:
                return HttpResponseNotAllowed(["GET"])
            return redirect(request.path)
        except (Movement.DoesNotExist, Period.DoesNotExist):
            raise Http404
        except InsufficientFunds:
            error = "El saldo disponible de tu billetera no alcanza para este aporte."
        except (KeyError, ValueError) as exc:
            error = str(exc) if isinstance(exc, ValueError) else "Faltan datos en la solicitud."

    lots = list(pool.lots.all())
    total = sum((Fraction(lot.units) for lot in lots), Fraction(0))
    nav = Fraction(pool.equity) / total if total else OPENING_NAV
    last = pool.periods.filter(approved_at__isnull=False).order_by("-number").first()
    latest = pool.periods.filter(number=pool.next_period).order_by("-revision").first()
    draft = latest if latest and latest.withdrawn_at is None else None
    context = dict(pool=pool, scoped_pool_id=pool.pk, nav=nav, page=page, last=last, draft=draft, is_ops=is_ops,
                   is_master=is_master, can_invest=services.investment_pools(actor).filter(pk=pool.pk).exists(), cutoff=bool(latest), can_approve=draft and actor.pk != draft.prepared_by_id,
                   error=error)
    if page == "inversion":
        from simulator.models import Wallet
        wallet = get_object_or_404(Wallet, user=actor, currency="USD")
        units = sum((Fraction(lot.units) for lot in lots if lot.wallet_id == wallet.pk), Fraction(0))
        context.update(wallet=wallet, value=units*nav, units=units, key=uuid4(),
                       movements=pool.movements.filter(wallet=wallet).order_by("-pk"),
                       entries=wallet.transactions.order_by("-pk"))
    if page in ("ops", "master"):
        context["periods"] = (pool.periods.filter(approved_at__isnull=False)
                              .select_related("prepared_by", "approved_by").order_by("-number"))
        context["fee"] = sum((Decimal(p.statement["fee"]) for p in context["periods"]), Decimal("0.00"))
    if page == "ops":
        context["previous_draft"] = latest if latest and latest.withdrawn_at else None
        context["next_revision"] = latest.revision + 1 if latest else 1
        context["withdrawals"] = (pool.periods.filter(withdrawn_at__isnull=False)
                                  .select_related("prepared_by", "withdrawn_by").order_by("-number", "-revision"))
    return render(request, "pamm_wallet/panel.html", context, status=400 if error else 200)


def current_revision(pool):
    latest = pool.periods.filter(number=pool.next_period).order_by("-revision").first()
    if latest is None:
        return 1, False
    if latest.withdrawn_at:
        return latest.revision + 1, False
    return latest.revision, True


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def venue_rehearsal(request, pool_id=None):
    services.local_only()
    pool = select_pool(request.user, "ops", pool_id)
    scenario = request.POST.get("scenario", "normal")
    result = None
    error = ""
    if request.method == "POST":
        try:
            number = int(request.POST.get("period", 0))
            revision = int(request.POST.get("revision", 0))
            expected_revision, frozen = current_revision(pool)
            if number != pool.next_period or revision != expected_revision:
                raise ValueError("El período o su revisión cambió. Vuelve a probar el escenario.")
            action = request.POST.get("action")
            if action not in ("preview", "prepare"):
                raise ValueError("Selecciona una acción del ensayo.")
            opening = pool.equity
            result = rehearse(pool.execution_account, number, opening, scenario, prepare=frozen or action == "prepare")
            if action == "prepare":
                if not result.valuation:
                    raise ValueError(result.reason)
                with transaction.atomic():
                    pool = services.locked_pool(pool.pk)
                    if pool.next_period != number or pool.equity != opening or current_revision(pool)[0] != revision:
                        raise ValueError("El fondo cambió durante la consulta. Repite la prueba.")
                    valuation = replace(result.valuation, reference=f"{result.valuation.reference}:r{revision}")
                    draft = services.prepare_valuation(pool.pk, request.user, number, valuation, revision=revision)
                    if not draft.fictitious_execution:
                        draft.fictitious_execution = {"scenario": scenario, "label": SCENARIOS[scenario],
                                                     "events": result.events, "provider": result.provider,
                                                     "source_reference": result.valuation.reference,
                                                     "cost_usd": str(result.cost_usd)}
                        draft.save(update_fields=["fictitious_execution"])
                    return redirect("ops", *([pool_id] if pool_id is not None else []))
        except (ValueError, TypeError) as exc:
            error = str(exc)
    revision, draft_pending = current_revision(pool)
    return render(request, "pamm_wallet/venue.html", {
        "pool": pool, "scoped_pool_id": pool.pk, "page": "ops", "is_ops": True, "scenarios": SCENARIOS, "scenario": scenario,
        "result": result, "error": error, "draft_pending": draft_pending, "revision": revision,
        "last_signed": pool.periods.filter(approved_at__isnull=False).order_by("-number").first(),
    }, status=400 if error else 200)
