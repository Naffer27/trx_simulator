from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from uuid import UUID, uuid4

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Sum
from django.http import Http404, HttpResponseNotAllowed
from django.utils import timezone
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe
from simulator.models import PammSuccessFee, Wallet
from simulator.pamm_demo import OPENING_NAV
from simulator.wallet_ledger import InsufficientFunds
from . import weekly_calendar
from .practice_carry import holders
from .oanda_practice import ADAPTER as OANDA_PRACTICE
from . import certification, master_orders, outage_venue, services, watermarks
from .fictitious_venue import SCENARIOS
from .venue_rehearsal import rehearse
from .models import ClientFeeRule, Movement, Period, Pool, RedemptionPolicy, SubscriptionPolicy


def select_pool(actor, page, pool_id, *, review=False):
    if page == "ops":
        if not (services.ops(actor) or (review and services.can_review(actor))):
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


def closing_share_percent(statement, wallet_id):
    # The signed quantities already reflect fees, subscriptions and redemptions for this cut.
    owned = Fraction(0)
    total = Fraction(0)
    for row in statement["lots"] + statement["subscriptions"]:
        units = Fraction(row["units"])
        total += units
        if row["wallet"] == wallet_id:
            owned += units
    return 100 * owned / total if total else None


@never_cache
@login_required
@require_http_methods(["GET", "POST"])
def dashboard(request, page="explorar", pool_id=None):
    services.local_only()
    actor = request.user
    pool = select_pool(actor, page, pool_id, review=True)
    is_master = pool.master.user_id == actor.pk
    is_ops = services.ops(actor)
    error = ""
    reviewing = page == "aporte" and request.method == "POST" and request.POST.get("action") == "review"
    if request.method == "POST" and not reviewing:
        action = request.POST.get("action")
        try:
            if page == "inversion" and action == "cancel":
                services.cancel_movement(pool.pk, actor, int(request.POST["movement"]))
            elif page in ("inversion", "aporte") and action == "request":
                kind = "aporte" if page == "aporte" else request.POST["kind"]
                movement = services.request_movement(
                    pool.pk, actor, int(request.POST["period"]), kind, request.POST["value"], request.POST["key"],
                    accepted_version=request.POST.get("fee_version", 0),
                    accepted_client_fee=request.POST.get("client_fee", 0),
                    redemption_mode=request.POST.get("redemption_mode", RedemptionPolicy.Mode.CLOSE),
                )
                if movement.cutoff_at:
                    messages.success(request, f"Rescate registrado para el período {movement.period}.")
                if page == "aporte":
                    if movement.settled:
                        messages.success(request, "Aporte confirmado e incorporado a tu inversión.")
                    else:
                        messages.success(request, "Solicitud registrada. El importe está reservado en tu billetera.")
                    return redirect("inversion", pool_id=pool.pk)
            elif page == "master" and action in ("send_order", "retry_order"):
                if action == "retry_order":
                    ticket = get_object_or_404(pool.instructions, pk=UUID(request.POST["key"]), actor=actor)
                    master_orders.instruct(pool, actor, ticket.period, ticket.key, ticket.symbol, ticket.side,
                                           ticket.quantity, retry=True)
                else:
                    master_orders.instruct(pool, actor, int(request.POST["period"]), request.POST["key"],
                                           request.POST["symbol"].strip(), request.POST["side"], request.POST["quantity"])
            elif page == "ops" and action == "practice_policy":
                from .allocation import select_rule
                select_rule(pool, actor, int(request.POST["period"]), request.POST["policy"])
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
                   is_master=is_master, can_review=page == "ops", can_invest=services.investment_pools(actor).filter(pk=pool.pk).exists(), cutoff=bool(latest), can_approve=draft and actor.pk != draft.prepared_by_id,
                   certification_mode=bool(certification.adapter_path(pool)), error=error)
    if page in ("explorar", "inversion", "aporte", "ops"):
        rules = weekly_calendar.rules_for(pool)
        now = timezone.now()
        receiving, deadline = weekly_calendar.receiving_period(rules, pool.next_period, now)
        context.update(receiving=receiving, receiving_deadline=weekly_calendar.display_cutoff(rules, receiving),
                       period_deadline=weekly_calendar.display_cutoff(rules, pool.next_period), now=now,
                       contributions_frozen=bool(latest) or (deadline is not None and receiving != pool.next_period))
    if page in ("explorar", "inversion", "aporte"):
        wallet = get_object_or_404(Wallet, user=actor, currency="USD")
        public, personal = ClientFeeRule.effective_terms(pool, wallet.pk)
        split = getattr(public, "total_gain_split", None)
        context["total_gain_split"] = split is not None
        context["gain_percentages"] = split.percentages if split else None
        context.update(fee_percent=personal.percent if personal else PammSuccessFee.percent_for(public),
                       fee_version=public.pk if public else 0, client_fee=personal.pk if personal else 0)
        context["subscriptions_open"] = SubscriptionPolicy.is_open(pool.fee_strategy)
    if page in ("inversion", "aporte"):
        context.update(wallet=wallet, key=uuid4(), investor_hwm=watermarks.investor_method(pool))
        context["immediate_contribution"] = hasattr(pool, "offer") or certification.adapter_path(pool) == OANDA_PRACTICE
        context["from_investment"] = reviewing or request.POST.get("source") == "investment"
    if reviewing:
        try:
            amount = services.money(request.POST.get("value"))
            try:
                key = UUID(request.POST.get("key", ""))
            except ValueError:
                raise ValueError("Vuelve a abrir Mi inversión para revisar este aporte.") from None
            if not context["subscriptions_open"] or context["contributions_frozen"]:
                raise ValueError("Los aportes están cerrados en este momento.")
            listing = getattr(pool, "listing", None)
            if listing:
                listing.validate_movement("aporte", amount)
            if amount > wallet.available_balance:
                raise ValueError("El saldo disponible de tu billetera no alcanza para este aporte.")
            context.update(review_amount=amount, remaining_balance=wallet.available_balance - amount, key=key)
        except ValueError as exc:
            error = context["error"] = str(exc)
    if page == "inversion":
        context["contribution_key"] = uuid4()
        context["closing_share_percent"] = closing_share_percent(last.statement, wallet.pk) if last else None
        policy = RedemptionPolicy.current(pool.fee_strategy)
        context["redemption_mode"] = policy.mode if policy else RedemptionPolicy.Mode.CLOSE
        units = sum((Fraction(lot.units) for lot in lots if lot.wallet_id == wallet.pk), Fraction(0))
        estimates = last.statement.get("net_by_wallet", {}) if last else {}
        value = Decimal(estimates[str(wallet.pk)]) if str(wallet.pk) in estimates else units * nav
        if certification.adapter_path(pool) == OANDA_PRACTICE:
            posted = pool.movements.filter(wallet=wallet, period=pool.next_period, kind="aporte",
                                           settled=True, cancelled=False).aggregate(total=Sum("value"))["total"]
            if posted:
                # Practice issues new units before trading. Keep the last signed capital and add only settled entries.
                closing = sum((Decimal(row["net"]) - Decimal(row["redeemed"])
                               for row in last.statement.get("lots", []) if row["wallet"] == wallet.pk), Decimal(0))
                value = closing + posted
                context["posted_contributions"] = posted
        if hasattr(pool, "offer"):
            from .daily_offers import book
            if pool.trading_account_id:
                from .account_detail import snapshot
                account = snapshot(pool)
                row = next((r for r in account["investors"] if r["wallet"] == wallet.pk), None)
                value = row["equity"] if row else Decimal(0)
                equity = account["equity"]
                context["valuation_available"] = account["valuation_available"]
            else:
                equity = book(pool, int(now.timestamp() // 60))[3]
            nav = (Fraction(equity) / total if total else OPENING_NAV) if equity is not None else None
            if not pool.trading_account_id:
                value = units * nav
            context["closing_share_percent"] = 100 * units / total if total else 0
            context["posted_contributions"] = pool.movements.filter(
                wallet=wallet, period=pool.next_period, kind="aporte", settled=True, cancelled=False
            ).aggregate(total=Sum("value"))["total"]
        owned = [lot for lot in lots if lot.wallet_id == wallet.pk]
        peak = sum((Fraction(lot.units) * Fraction(lot.high_water) for lot in owned), Fraction())
        closes = pool.periods.filter(approved_at__isnull=False).order_by("-number").values_list("number", "statement")
        receipts = [(n, book["investors"][str(wallet.pk)]) for n, book in closes
                    if str(wallet.pk) in book.get("investors", {})]
        context.update(investor_receipts=receipts,
                       investor_peak=peak, recovery=max(0, peak - units * nav) if nav is not None else None)
        context["practice_receipts"] = []
        for n, cut, signed in pool.periods.filter(approved_at__isnull=False).order_by("-number").values_list("number", "fictitious_execution", "statement"):
            part = cut.get("allocation", {})
            for row in holders(part):
                if row["wallet_id"] == wallet.pk:
                    posted = row.get("client_posted")
                    if posted is None:
                        posted = sum((Decimal(lot["net"]) + Decimal(lot["fee"]) for lot in signed["lots"]
                                      if lot["wallet"] == wallet.pk), Decimal(0))
                    context["practice_receipts"].append((n, row["client_display"], row["ownership_pct"], posted))
        movements = list(pool.movements.filter(wallet=wallet).select_related("fee_version", "client_fee").order_by("-pk"))
        for movement in movements:
            if movement.cutoff_at:
                movement.calendar_zone = weekly_calendar.rule_for(rules, movement.period).zone_name
        context.update(value=value, units=units, movements=movements,
                       entries=wallet.transactions.order_by("-pk"))
    if page in ("inversion", "aporte") and request.headers.get("Accept") == "application/vnd.moneybroker.pamm-investor+json":
        from .customer_snapshot import customer_snapshot
        return customer_snapshot(context)
    from .terminal_venue import ADAPTER
    context["terminal_available"] = certification.adapter_path(pool) == ADAPTER
    if page in ("master", "ops") and context["terminal_available"]:
        context["terminal_orders"] = pool.instructions.select_related("terminalfill").order_by("-period", "-terminalfill__pk")
    if page == "master" and certification.adapter_path(pool):
        context.update(instruction_key=uuid4(), instructions=pool.instructions.filter(period=pool.next_period).order_by("symbol", "key"))
    if page in ("ops", "master"):
        context["periods"] = (pool.periods.filter(approved_at__isnull=False)
                              .select_related("prepared_by", "approved_by").order_by("-number"))
        context["fee"] = sum((Decimal(p.statement.get("master_fee", p.statement["fee"])) for p in context["periods"]), Decimal("0.00"))
    if page == "ops":
        if is_ops and certification.adapter_path(pool) == OANDA_PRACTICE:
            from .models import PracticeRule
            context["practice_config"] = True
            context["practice_fixed"] = pool.movements.filter(period=pool.next_period, settled=True, cancelled=False).exists() or pool.instructions.filter(period=pool.next_period).exists()
            context["practice_rule"] = PracticeRule.objects.filter(pool=pool, number=pool.next_period).first()
        displayed = list(context["periods"])
        if draft:
            displayed.append(draft)
        ids = {int(k) for period in displayed for k in period.statement.get("investors", {})}
        names = dict(Wallet.objects.filter(pk__in=ids).values_list("pk", "user__username"))
        for period in displayed:
            period.investor_receipts = [(names[int(k)], k, row)
                                        for k, row in period.statement.get("investors", {}).items()]
        context["previous_draft"] = latest if latest and latest.withdrawn_at else None
        context["next_revision"] = latest.revision + 1 if latest else 1
        context["withdrawals"] = (pool.periods.filter(withdrawn_at__isnull=False)
                                  .select_related("prepared_by", "withdrawn_by").order_by("-number", "-revision"))
    return render(request, "pamm_wallet/panel.html", context, status=400 if error else 200)


@never_cache
@login_required
@require_safe
def fee_ledger(request, pool_id):
    services.local_only()
    pool = select_pool(request.user, "ops", pool_id, review=True)
    periods = pool.periods.filter(approved_at__isnull=False).select_related(
        "fee_entry", "broker_fee_entry").order_by("-number")
    entries = []
    for period in periods:
        charged = Decimal(period.statement["fee"])
        master = period.fee_entry.amount if period.fee_entry_id else Decimal(0)
        broker = period.broker_fee_entry.amount if period.broker_fee_entry_id else Decimal(0)
        entries.append({"period": period, "fee": charged, "master": master, "broker": broker,
                        "difference": charged - master - broker})
    return render(request, "pamm_wallet/fee_ledger.html", {"pool": pool, "entries": entries,
                  "page": "ops", "is_ops": services.ops(request.user), "can_review": True, "scoped_pool_id": pool.pk})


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
    if certification.adapter_path(pool):
        return provider_cutoff_view(request, pool, pool_id)
    book = outage_venue.orders(pool, pool.next_period)
    booked_scenario = book.values_list("scenario", flat=True).first()
    scenario = request.POST.get("scenario") or booked_scenario or "normal"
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
            if booked_scenario and scenario != booked_scenario:
                raise ValueError("Continúa con el escenario de las órdenes ya registradas para este período.")
            if action == "reconnect" and scenario == outage_venue.SCENARIO:
                outage_venue.reconnect(pool, number)
                action = "preview"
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
    last_signed = pool.periods.filter(approved_at__isnull=False).order_by("-number").first()
    signed_book = outage_venue.orders(pool, last_signed.number).order_by("received_at") if last_signed else ()
    return render(request, "pamm_wallet/venue.html", {
        "pool": pool, "scoped_pool_id": pool.pk, "page": "ops", "is_ops": True, "scenarios": SCENARIOS, "scenario": scenario,
        "outage_book": book.order_by("received_at"), "can_reconnect": book.filter(side="buy", completed_at__isnull=True).exists(),
        "result": result, "error": error, "draft_pending": draft_pending, "revision": revision,
        "last_signed": last_signed, "signed_book": signed_book,
    }, status=400 if error else 200)


def provider_cutoff_view(request, pool, pool_id):
    revision, frozen = current_revision(pool)
    cutoff = None
    error = ""
    if request.method == "POST":
        try:
            number = int(request.POST.get("period", 0))
            requested_revision = int(request.POST.get("revision", 0))
            action = request.POST.get("action")
            if (number != pool.next_period or requested_revision != revision or "scenario" in request.POST
                    or action not in ("preview", "prepare")):
                raise ValueError("Actualiza la página y consulta el corte vigente del proveedor.")
            cutoff = certification.read_cutoff(pool, number)
            if action == "prepare":
                valuation = replace(cutoff.valuation, reference=f"{cutoff.valuation.reference}:r{revision}")
                services.prepare_valuation(pool.pk, request.user, number, valuation, revision=revision, certified=cutoff)
                return redirect("ops", *([pool_id] if pool_id is not None else []))
        except (TypeError, ValueError) as exc:
            error = str(exc)
    return render(request, "pamm_wallet/provider_cutoff.html", {
        "pool": pool, "page": "ops", "is_ops": True, "scoped_pool_id": pool.pk, "revision": revision,
        "draft_pending": frozen, "cutoff": cutoff, "error": error,
    }, status=400 if error else 200)


@never_cache
@login_required
@require_safe
def signed_close_review(request, pool_id, number):
    """Internal reconciliation in the isolated PAMM portal. No account actions."""
    from .control.reconcile import inspect_close
    services.local_only()
    pool = select_pool(request.user, "ops", pool_id, review=True)
    period = get_object_or_404(pool.periods.select_related("fee_entry", "broker_fee_entry"),
                               number=number, approved_at__isnull=False)
    status, reason = inspect_close(pool, period)
    return render(request, "pamm_wallet/signed_close.html", {
        "pool": pool, "period": period, "report": period.statement, "status": status, "reason": reason,
        "page": "ops", "is_ops": services.ops(request.user), "can_review": True, "scoped_pool_id": pool.pk,
    })
