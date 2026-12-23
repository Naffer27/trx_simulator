from dataclasses import replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from uuid import UUID

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from simulator.models import BrokerLedger, Wallet, WalletTransaction
from simulator.pamm_execution import PoolValuation
from simulator.permission_levels import is_ops_admin
from simulator.wallet_ledger import credit_wallet, debit_wallet
from .control.ledger import reconcile_wallet
from . import allocation, certification, gold_valuation, redemption_pricing, watermarks
from . import weekly_calendar
from .gold_settlement import open_statement
from .precision import require_empty_pool
from .models import TreasuryStatement, Lot, Movement, Period, Pool, RedemptionPolicy, SubscriptionPolicy
from .oanda_practice import ADAPTER as OANDA_PRACTICE
from .models import ClientFeeRule
from .settlement import split_commission, statement


def local_only():
    if connection.vendor == "postgresql":
        from .control.pgtrial import require_trial
        return require_trial(connection)
    directory = getattr(settings, "PAMM_LOCAL_DATABASE_DIR", None)
    if (not directory or settings.APP_ENV != "development" or settings.PAMM_ENABLED
            or connection.vendor != "sqlite"
            or Path(connection.settings_dict["NAME"]).resolve() not in (
                directory / "pamm.sqlite3", directory / "test-pamm.sqlite3")):
        raise PermissionDenied("El ensayo requiere su base local aislada.")


def money(value, *, zero=False):
    try:
        amount = Decimal(str(value))
        if (not amount.is_finite() or amount < 0 or (not zero and not amount)
                or amount >= 10**16 or amount != amount.quantize(Decimal("0.01"))):
            raise ValueError
        return amount.quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("Introduce un importe válido con hasta dos decimales.") from None


def ops(user):
    return user.is_authenticated and user.is_active and user.is_staff and is_ops_admin(user)


def can_review(user):
    if ops(user):
        return True
    if not (user.is_authenticated and user.is_active and user.is_staff):
        return False
    from django.contrib.auth.models import Permission
    return Permission.objects.filter(content_type__app_label="pamm_wallet", codename="review_pamm_close").filter(
        Q(user=user) | Q(group__user=user)).exists()


def investment_pools(user):
    return Pool.objects.filter(Q(members__user=user) | Q(master__user=user)).distinct()


def locked_pool(pk):
    local_only()
    return Pool.objects.select_for_update().get(pk=pk)


def require_open(pool, number):
    # The first preparation sets the cutoff for investor requests, across all revisions.
    if number != pool.next_period or pool.periods.filter(number=number).exists():
        raise ValueError("El período ya se ha preparado o cerrado. Actualiza la pantalla.")


@transaction.atomic
def request_movement(pool_id, actor, number, kind, value, key, *, accepted_version=0, accepted_client_fee=0, redemption_mode=RedemptionPolicy.Mode.CLOSE):
    pool = locked_pool(pool_id)
    if not actor.is_authenticated or not actor.is_active:
        raise PermissionDenied
    wallet = Wallet.objects.get(user=actor, currency="USD")
    if wallet.pk != pool.master_id and not pool.members.filter(pk=wallet.pk).exists():
        raise PermissionDenied
    amount = money(value)
    key = UUID(str(key))
    existing = Movement.objects.filter(key=key).first()
    if existing:
        if (existing.pool_id, existing.wallet_id, existing.kind, existing.value) != (
                pool.pk, wallet.pk, kind, amount) or (existing.cutoff_at is None and existing.period != number):
            raise ValueError("La referencia ya pertenece a otra solicitud.")
        if kind == "aporte" and (existing.fee_version_id or 0, existing.client_fee_id or 0) != (int(accepted_version), int(accepted_client_fee)):
            raise ValueError("Esta referencia ya identifica un aporte con otras condiciones.")
        return existing
    listing = getattr(pool, "listing", None)
    if listing:
        listing.validate_movement(kind, amount)
    accepted_at = timezone.now()
    rules = weekly_calendar.rules_for(pool)
    target, deadline = weekly_calendar.receiving_period(rules, pool.next_period, accepted_at)
    if kind == "rescate" and deadline:
        if hasattr(pool, "offer") and pool.offer.terms.get("redemption") == "request":
            target += 1
            deadline = weekly_calendar.cutoff(rules, target)
        number = target
        if pool.periods.filter(number=number).exists():
            raise ValueError("Este período ya está en revisión.")
        if pool.movements.filter(kind="rescate", wallet=wallet, period__lt=number, settled=False,
                                 cancelled=False, value=100).exists():
            raise ValueError("Tienes un rescate total pendiente de liquidar.")
    else:
        require_open(pool, number)
        if deadline and target != number:
            raise ValueError("El corte ya pasó. Podrás aportar cuando se abra el siguiente período.")
    opening = (allocation.first_subscription(pool, number, kind)
               if kind == "aporte" and certification.adapter_path(pool) == OANDA_PRACTICE else None)
    quote = None
    if kind == "rescate":
        if amount > 100 or not pool.lots.filter(wallet=wallet).exists():
            raise ValueError("Selecciona entre 0,01 y 100 % de una participación existente.")
        if pool.movements.filter(period=number, wallet=wallet, kind=kind, cancelled=False).exists():
            raise ValueError("Ya tienes un rescate pendiente para este período.")
        policy = RedemptionPolicy.current(pool.fee_strategy)
        mode = policy.mode if policy else RedemptionPolicy.Mode.CLOSE
        if mode != redemption_mode:
            raise ValueError("Cambió la modalidad de rescate. Actualiza la página y revisa las condiciones.")
        if certification.adapter_path(pool) == OANDA_PRACTICE:
            from .oanda_practice.venue import statement_path
            if mode != RedemptionPolicy.Mode.CLOSE:
                raise ValueError("OANDA Practice admite rescates al cierre. Falta una cotización certificada al solicitar.")
            if statement_path(pool.execution_account, number).exists():
                raise ValueError("El extracto de este período ya está emitido. Solicita el rescate en el siguiente.")
        if mode == RedemptionPolicy.Mode.REQUEST:
            if number != pool.next_period:
                raise ValueError("Para fijar el precio al solicitar, espera la firma del período anterior.")
            quote = redemption_pricing.capture(pool, number, wallet.pk, amount, policy)
    elif kind != "aporte":
        raise ValueError("Movimiento desconocido.")
    if kind == "aporte" and not SubscriptionPolicy.is_open(pool.fee_strategy):
        raise ValueError("Los aportes a esta estrategia están pausados.")
    version, client_fee = ClientFeeRule.effective_terms(pool, wallet.pk, at=accepted_at) if kind == "aporte" else (None, None)
    if kind == "aporte" and (int(accepted_version), int(accepted_client_fee)) != (version.pk if version else 0, client_fee.pk if client_fee else 0):
        raise ValueError("La comisión de éxito cambió. Revisa la tarifa antes de confirmar el aporte.")
    scheduled_cutoff = deadline if kind == "rescate" else None
    record_acceptance = kind == "aporte" or scheduled_cutoff or quote or certification.adapter_path(pool) == OANDA_PRACTICE
    m = Movement.objects.create(pool=pool, wallet=wallet, period=number, key=key, kind=kind, value=amount,
                                fee_version=version, client_fee=client_fee, redemption_quote=quote,
                                cutoff_at=scheduled_cutoff, accepted_at=accepted_at if record_acceptance else None)
    if kind == "aporte":
        m.entry = debit_wallet(wallet.pk, amount, WalletTransaction.TX_TRANSFER_OUT,
                               note=f"Reserva PAMM {pool.pk}/{m.pk}", initiated_by=actor)
        m.save(update_fields=["entry"])
        if hasattr(pool, "offer"):
            from .daily_offers import invest_confirmed
            invest_confirmed(pool, m, accepted_at)
        elif opening:
            allocation.issue(pool, m, *opening)
    return m


@transaction.atomic
def cancel_movement(pool_id, actor, movement_id):
    pool = locked_pool(pool_id)
    m = pool.movements.get(pk=movement_id, wallet__user=actor)
    if m.cancelled:
        return m
    if m.redemption_quote:
        raise ValueError("El rescate ya tiene un precio fijado y es definitivo.")
    if m.settled:
        raise ValueError("Este movimiento ya se liquidó.")
    deadline = m.cutoff_at or weekly_calendar.cutoff(weekly_calendar.rules_for(pool), m.period)
    if deadline and timezone.now() >= deadline:
        raise ValueError("Ya pasó el corte de esta solicitud.")
    if not m.cutoff_at or m.period <= pool.next_period:
        require_open(pool, m.period)
    if m.kind == "aporte":
        m.reversal = credit_wallet(m.wallet_id, m.value, WalletTransaction.TX_TRANSFER_IN,
                                   note=f"Devolución de reserva PAMM {pool.pk}/{m.pk}", initiated_by=actor)
    m.cancelled = True
    m.save(update_fields=["cancelled", "reversal"])
    return m


def pending(pool, number):
    return list(pool.movements.filter(period=number, cancelled=False, settled=False).select_related("fee_version", "client_fee").order_by("pk"))


def cutoff_statement(pool, number, gross, free_cash, movements, receipt):
    position = receipt.get("gold_position")
    if position is None:
        prior = gold_valuation.prior_position(pool, number)
        if prior and Decimal(prior["ounces"]):
            raise ValueError("Se requiere el extracto del oro abierto antes de preparar el cierre.")
    calculate = open_statement if position and Decimal(position["ounces"]) > 0 else statement
    if any(m.redemption_quote for m in movements):
        report = redemption_pricing.settle(calculate, pool, gross, free_cash, movements, receipt)
    else:
        report = calculate(pool, gross, free_cash, movements)
    if report.get("hwm_method") == "investor":
        watermarks.investor_receipts(pool, report)
    if receipt.get("adapter") == OANDA_PRACTICE and "allocation" in receipt and report["payouts"]:
        from . import practice_carry
        report["practice_settlement"] = practice_carry.redemption_receipt(receipt["allocation"], report)
    return split_commission(report, pool, number)


def prepare(pool_id, actor, number, gross, free_cash, *, revision=1):
    """Manual valuation in the local rehearsal only."""
    local_only()
    if not ops(actor):
        raise PermissionDenied
    account = Pool.objects.values_list("execution_account", flat=True).get(pk=pool_id)
    reference = f"ensayo:{pool_id}:{number}"
    if revision != 1:
        reference += f":r{revision}"
    valuation = PoolValuation(account, number, reference, timezone.now(), "USD",
                              money(gross, zero=True), money(free_cash, zero=True), True)
    return prepare_valuation(pool_id, actor, number, valuation, revision=revision)


@transaction.atomic
def prepare_valuation(pool_id, actor, number, valuation: PoolValuation, *, revision=1, certified=None):
    pool = locked_pool(pool_id)
    if not ops(actor):
        raise PermissionDenied
    if hasattr(pool, "offer"):
        raise ValueError("Esta oferta se liquida en el cierre diario automático.")
    path = certification.adapter_path(pool)
    if path or certified is not None or pool.instructions.filter(period=number).exists():
        if (not path or certified is None or certified.receipt["adapter"] != path
                or certified.receipt["opening"] != certification.decimal_text(pool.equity)
                or replace(certified.valuation, reference=f"{certified.valuation.reference}:r{revision}") != valuation):
            raise ValueError("Este fondo requiere el extracto de su proveedor de certificación.")
        certification.check_instructions(pool, number, certified.receipt)
        if pool.periods.exclude(number=number).filter(
                fictitious_execution__source="provider_sandbox",
                fictitious_execution__source_reference=certified.valuation.reference).exists():
            raise ValueError("Este extracto ya pertenece a otro período.")
    if (valuation.pool_account != pool.execution_account or valuation.period != number
            or valuation.currency != "USD" or not valuation.reconciled
            or not valuation.reference.strip() or len(valuation.reference) > 180
            or timezone.is_naive(valuation.as_of) or valuation.as_of > timezone.now()):
        raise ValueError("La valoración no corresponde al cierre conciliado de esta cuenta en USD.")
    from .outage_venue import orders, reference
    book = orders(pool, number)
    scenario = book.values_list("scenario", flat=True).first()
    if scenario and (valuation.reference != f"{reference(pool, number, scenario)}:r{revision}"
                     or book.filter(completed_at__isnull=False).count() != 2):
        raise ValueError("El cierre requiere el extracto de las órdenes registradas por el proveedor ficticio.")
    gross, free_cash = valuation.equity, valuation.withdrawable_cash
    if certified and "allocation" in certified.receipt:
        allocation_receipt = certified.receipt["allocation"]
        gross = Decimal(allocation_receipt["client_posted"])
        free_cash = min(gross, Decimal(allocation_receipt["reserve"]))
    if certified and "treasury" in certified.receipt:
        require_empty_pool(pool, number)
        # The Practice balance belongs to treasury. No customer capital backs this statement.
        gross, free_cash = pool.equity, Decimal(0)
    gross, free_cash = money(gross, zero=True), money(free_cash, zero=True)
    if free_cash > gross:
        raise ValueError("El efectivo libre del ensayo supera el patrimonio.")
    existing = pool.periods.filter(number=number).order_by("-revision").first()
    if existing and existing.withdrawn_at is None:
        if existing.revision != revision:
            raise ValueError("La versión del cierre cambió. Actualiza la pantalla.")
        if (existing.prepared_by_id, existing.gross, existing.free_cash, existing.valuation_ref) != (
                actor.pk, gross, free_cash, valuation.reference):
            raise ValueError("Ya existe un cierre con otra valoración o firma.")
        if certified is not None and existing.fictitious_execution != certified.receipt:
            raise ValueError("Cambió el detalle del extracto. Retira el borrador y prepara una nueva versión.")
        return existing
    next_revision = existing.revision + 1 if existing else 1
    if pool.next_period != number or revision != next_revision:
        raise ValueError("El período o la versión del cierre cambió. Actualiza la pantalla.")
    deadline = weekly_calendar.cutoff(weekly_calendar.rules_for(pool), number)
    if deadline and valuation.as_of < deadline:
        raise ValueError("La valoración debe ser del corte semanal o posterior antes de preparar el cierre.")
    reused = pool.periods.filter(valuation_ref=valuation.reference).exists()
    stale = pool.periods.filter(approved_at__isnull=False, valued_at__gt=valuation.as_of).exists()
    if reused or stale:
        raise ValueError("La valoración ya fue usada o es anterior al último cierre.")
    if not (certified and "treasury" in certified.receipt) and not pool.movements.filter(period=number, cancelled=False).exists() and not pool.lots.exists():
        raise ValueError("Primero registra un aporte.")
    report = cutoff_statement(pool, number, gross, free_cash, pending(pool, number), certified.receipt if certified else {})
    return Period.objects.create(pool=pool, number=number, revision=revision, gross=gross, free_cash=free_cash,
                                 prepared_by=actor, statement=report, valued_at=valuation.as_of,
                                 valuation_ref=valuation.reference,
                                 fictitious_execution=certified.receipt if certified else {})


@transaction.atomic
def withdraw_draft(pool_id, actor, number, *, revision, reason):
    pool = locked_pool(pool_id)
    if not ops(actor):
        raise PermissionDenied
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Escribe el motivo de la retirada.")
    reason = reason.strip()
    period = pool.periods.get(number=number, revision=revision)
    if period.withdrawn_at is not None:
        if (period.withdrawn_by_id, period.withdrawal_reason) == (actor.pk, reason):
            return period
        raise ValueError("Esta versión ya fue retirada. Consulta el motivo registrado.")
    if period.approved_at is not None or number != pool.next_period:
        raise ValueError("Solo se puede retirar un borrador pendiente de segunda firma.")
    period.withdrawn_at = timezone.now()
    period.withdrawn_by = actor
    period.withdrawal_reason = reason
    period.save(update_fields=["withdrawn_at", "withdrawn_by", "withdrawal_reason"])
    return period


def approve(pool_id, actor, number, *, revision=1):
    local_only()
    if not can_review(actor):
        raise PermissionDenied
    draft = Period.objects.select_related("pool").get(pool_id=pool_id, number=number, revision=revision)
    if draft.prepared_by_id == actor.pk:
        raise PermissionDenied("La segunda firma debe ser de otra persona.")
    checked = None
    if not draft.approved_at and not draft.withdrawn_at and (
            certification.adapter_path(draft.pool) or draft.fictitious_execution.get("source") == "provider_sandbox"):
        checked = certification.read_cutoff(draft.pool, number).receipt
    return _post_approval(pool_id, actor, number, revision, checked)


@transaction.atomic
def _post_approval(pool_id, actor, number, revision, checked):
    pool = locked_pool(pool_id)
    if not can_review(actor):
        raise PermissionDenied
    period = pool.periods.get(number=number, revision=revision)
    if period.withdrawn_at is not None:
        raise ValueError("Esta versión fue retirada. Revisa la valoración corregida antes de firmar.")
    if period.prepared_by_id == actor.pk:
        raise PermissionDenied("La segunda firma debe ser de otra persona.")
    if period.approved_at:
        return period
    if (certification.adapter_path(pool) or period.fictitious_execution.get("source") == "provider_sandbox") and (
            checked is None or checked != period.fictitious_execution):
        raise ValueError("El extracto difiere de la primera firma. Retira el borrador y revisa el corte.")
    movements = pending(pool, number)
    report = cutoff_statement(pool, number, period.gross, period.free_cash, movements, period.fictitious_execution)
    if pool.next_period != number or report != period.statement:
        raise ValueError("El libro ya no coincide con el cierre preparado.")
    posted = post_reconciled(pool, period, actor, report, movements, checked)
    # Check saved rows, not the in-memory values. A mismatch rolls back this entire approval.
    from .control.reconcile import verify_posting
    saved = pool.periods.select_related("fee_entry", "broker_fee_entry").get(pk=posted.pk)
    booked = pool.movements.filter(period=number, cancelled=False).select_related("entry")
    verify_posting(pool, saved, booked)
    return posted


def post_reconciled(pool, period, actor, report, movements, checked):
    """Post the verified statement in the caller's locked atomic transaction."""
    number = period.number
    for row in report["lots"]:
        lot = pool.lots.get(pk=row["lot"])
        if row["units"] == "0":
            lot.delete()
        else:
            lot.units, lot.high_water = row["units"], row["high"]
            lot.save(update_fields=["units", "high_water"])
    for item in report["subscriptions"]:
        # Merge only subscriptions with the same high-water mark and accepted terms.
        terms = {"fee_version_id": item.get("fee_version"), "client_fee_id": item.get("client_fee")}
        high = item.get("high", report["nav"])
        lot = pool.lots.filter(wallet_id=item["wallet"], high_water=high, **terms).order_by("pk").first()
        if lot is None:
            Lot.objects.create(pool=pool, wallet_id=item["wallet"], units=item["units"], high_water=high, **terms)
        else:
            lot.units = str(Fraction(lot.units) + Fraction(item["units"]))
            lot.save(update_fields=["units"])
    note = f"Cierre PAMM {pool.pk}/{number}"
    for m in movements:
        if m.kind == "rescate":
            cash = Decimal(report["payouts"][str(m.pk)])
            if cash:
                m.entry = credit_wallet(m.wallet_id, cash, WalletTransaction.TX_TRANSFER_IN,
                                        note=f"{note} · rescate {m.pk}", initiated_by=actor)
        m.settled = True
        m.save(update_fields=["entry", "settled"])
    broker_fee = Decimal(report.get("broker_fee", "0"))
    if broker_fee:
        period.broker_fee_entry = BrokerLedger.objects.create(
            revenue_type=BrokerLedger.REV_PAMM_SUCCESS_FEE, amount=broker_fee, economic_date=period.valued_at.date(),
            meta={"source": "pamm_rehearsal", "pool": pool.pk, "period": period.pk, "contract": report["contract"]})
    fee = Decimal(report.get("master_fee", report["fee"]))
    if fee:
        period.fee_entry = credit_wallet(pool.master_id, fee, WalletTransaction.TX_TRANSFER_IN,
                                         note=f"{note} · comisión master", initiated_by=actor)
    if "wallet_profits" in report:
        from .wallet_distribution import credit_distribution
        credit_distribution(pool, period, report, actor)
        period.statement = report
        period.save(update_fields=["statement"])
    pool.equity = money(report["equity"], zero=True)
    remaining_units = sum((Fraction(value) for value in pool.lots.values_list("units", flat=True)), Fraction(0))
    if remaining_units * Fraction(report["nav"]) != Fraction(pool.equity):
        raise ValueError("El patrimonio del fondo no cuadra con las unidades finales.")
    wallets = {pool.master_id, *(m.wallet_id for m in movements), *(row["wallet"] for row in report["lots"])}
    for wallet_id in sorted(wallets):
        if not reconcile_wallet(wallet_id)["ok"]:
            raise ValueError("El libro y el saldo de una billetera no cuadran. Se ha detenido el cierre.")
    pool.next_period += 1
    pool.save(update_fields=["equity", "next_period"])
    if checked and "treasury" in checked:
        require_empty_pool(pool, number)
        t = checked["treasury"]
        TreasuryStatement.objects.create(period=period, opening=t["opening_exact"], closing=t["provider_equity"],
            pnl=t["exact_result"], posted=t["cent_result"], residual=t["residual"], source=checked["source_reference"])
    period.approved_by, period.approved_at = actor, timezone.now()
    period.save(update_fields=["approved_by", "approved_at", "fee_entry", "broker_fee_entry"])
    return period
