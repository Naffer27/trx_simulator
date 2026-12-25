"""Read-only statements. All boundaries are UTC and the upper bound is exclusive."""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from datetime import timezone as dtz
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.db import connection, transaction
from django.db.models import Count, Max, Q, Sum
from django.db.models.functions import TruncDate
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .crm_metrics import confirmed_deposit_sources
from .ib_reporting import commission_rate_label
from .models import (
    Deposit,
    IBCommissionRule,
    LedgerEntry,
    PayoutAttempt,
    Referral,
    Trade,
    TradingAccount,
    Wallet,
    WalletTransaction,
    WithdrawalRequest,
)
from .models import IBCommissionAdjustment as Adjustment
from .models import IBCommissionObligation as Obligation

ZERO = Decimal("0.00")
UTC = dtz.utc
DAYS = {"7d": 7, "30d": 30, "3m": 90, "6m": 180, "1y": 365}
MAX_ROWS = 15000


class InvalidReport(Exception):
    pass


@dataclass(frozen=True)
class Window:
    start: datetime | None
    end: datetime

    def bounds(self, name):
        args = {name + "__lt": self.end}
        if self.start:
            args[name + "__gte"] = self.start
        return args

    def contains(self, ts):
        return ts is not None and ts < self.end and (not self.start or ts >= self.start)

    @property
    def label(self):
        first = self.start.date().isoformat() if self.start else "Inicio"
        last = (self.end - timedelta(microseconds=1)).date()
        return f"{first} / {last.isoformat()}"

    def form(self):
        return dict(
            date_from=self.start.date().isoformat() if self.start else "",
            date_to=(self.end - timedelta(microseconds=1)).date().isoformat(),
            today=timezone.now().date().isoformat(),
        )


def window(params, now, default="month"):
    now = now.astimezone(UTC)
    left, right = params.get("from", ""), params.get("to", "")
    period = params.get("period", default)
    try:
        if left or right:
            start = datetime.combine(date.fromisoformat(left), time.min, UTC) if left else None
            end = (
                datetime.combine(date.fromisoformat(right) + timedelta(days=1), time.min, UTC)
                if right
                else now
            )
            if start and start >= min(end, now):
                raise ValueError
            if end > now + timedelta(days=1):
                raise ValueError
            return Window(start, min(end, now))
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if period in DAYS:
            return Window(midnight - timedelta(days=DAYS[period] - 1), now)
        if period == "month":
            return Window(midnight.replace(day=1), now)
        if period == "all":
            return Window(None, now)
        raise ValueError
    except (ValueError, OverflowError):
        raise InvalidReport("Revisa el intervalo de fechas UTC.") from None


def posted_amount(deposit):
    if not deposit.credited or deposit.challenge_product_id:
        return None
    if deposit.confirmed_amount_usd is not None:
        return deposit.confirmed_amount_usd
    return deposit.amount_usd


def customer_deposits(user, wallet):
    """Share credit validation and de-duplication with the CRM and affiliate portal."""
    now = timezone.now()
    (luma, _, _), (legacy, _, _) = confirmed_deposit_sources([user.pk], now)
    credits = {pk: value for pk, value in legacy.values_list("pk", "confirmed_usd")}
    linked = luma.filter(wallet_transaction__deposit_id__isnull=False).values(
        "wallet_transaction__deposit_id"
    )
    rows = []
    for item in Deposit.objects.filter(user=user).exclude(pk__in=linked):
        item.is_challenge = bool(item.challenge_product_id)
        item.posted = credits.get(item.pk)
        rows.append(item)
    for item in luma:
        item.is_luma = True
        item.posted = item.credit_usd
        rows.append(item)
    return sorted(
        rows + list(wallet.practice_deposits.all()),
        key=lambda r: (getattr(r, "credited_at", None) or r.created_at, str(r.pk)),
        reverse=True,
    )


def withdrawals(qs):
    # One execution per request even if there were retries. Never count a request
    # date as payment evidence when the completion timestamp is missing.
    return qs.annotate(
        paid_on=Max(
            "payout_attempts__completed_at", filter=Q(payout_attempts__status=PayoutAttempt.STATUS_COMPLETED)
        )
    )


def withdrawal_summary(qs, span):
    paid = withdrawals(qs)
    known = paid.filter(**span.bounds("paid_on"))
    missing = paid.filter(paid_on__isnull=True, **span.bounds("created_at"))
    amounts = known.aggregate(gross=Sum("amount_usd"), net=Sum("net_amount"), fee=Sum("fee_amount"))
    unknown = missing.aggregate(gross=Sum("amount_usd"))["gross"] or ZERO
    return dict(
        gross=amounts["gross"] or ZERO,
        unknown=unknown,
        net=amounts["net"],
        fee=amounts["fee"],
        incomplete=known.filter(Q(net_amount=None) | Q(fee_amount=None)).exists(),
    )


def commissions(ref, direct=None):
    obligations = Obligation.objects.filter(referral=ref, currency="USD")
    adjustments = Adjustment.objects.filter(
        referral=ref, obligation__referral=ref, obligation__currency="USD", status=Adjustment.ST_EXECUTED
    )
    if direct is not None:
        # A registration cohort is limited to the affiliate's direct clients.
        direct_ids = direct.order_by().values("pk")
        obligations = obligations.filter(attribution_id__in=direct_ids).exclude(
            rule_type=IBCommissionRule.RULE_SUB_IB_PER_LOT
        )
        adjustments = adjustments.filter(obligation__in=obligations.order_by().values("pk"))
    return obligations, adjustments


def ib_totals(ref, span, direct=None):
    """Generation, settlement and reversals are independent events, even across months."""
    base, adjustments = commissions(ref, direct)
    created = Q(**span.bounds("created_at"))
    paid = Q(status=Obligation.ST_CREDITED, **span.bounds("credited_at"))
    pending = created & (
        Q(status__in=[Obligation.ST_PENDING, Obligation.ST_APPROVED])
        | Q(status=Obligation.ST_CREDITED, credited_at__gte=span.end)
    )
    amounts = base.aggregate(
        **{
            key: Sum("calculated_amount", filter=condition, default=ZERO)
            for key, condition in (
                ("generated", created),
                ("pending", pending),
                ("held", pending & Q(is_held=True, held_at__lt=span.end)),
                ("credited", paid),
            )
        }
    )
    rev = adjustments.filter(**span.bounds("executed_at"))
    amounts["reversed"] = rev.aggregate(total=Sum("amount", default=ZERO))["total"]
    amounts["net"] = amounts["credited"] - amounts["reversed"]
    return amounts


@dataclass
class Report:
    title: str
    identity: str
    span: Window
    currency: str = "USD"
    totals: dict = field(default_factory=dict)
    rows: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    def add(self, stamp, kind, ref, detail, amount=None, balance=None):
        if len(self.rows) >= MAX_ROWS:
            raise InvalidReport("El extracto supera 15.000 líneas. Elige un período más corto.")
        self.rows.append((stamp, kind, ref, detail, amount, balance))


def movement_text(entry):
    if isinstance(entry, LedgerEntry):
        return entry.event_type
    if entry.internal_transfer_id:
        return f"{entry.tx_type} / Cuenta {entry.internal_transfer.trading_account_id}"
    if entry.tx_type == WalletTransaction.TX_DEPOSIT:
        quote = getattr(entry, "lumaquote", None)
        if quote and quote.user_id == entry.wallet.user_id:
            return f"Luma / {quote.gross_usdt:f} {quote.currency} solicitados"
        if entry.deposit_id and entry.deposit.user_id == entry.wallet.user_id:
            return f"Depósito {entry.deposit_id} / Solicitado {entry.deposit.amount_usd:.2f} USD"
    return entry.tx_type


def account_report(user, key, span):
    """Scope at the database boundary. Never switch the session's trading account."""
    if key == "wallet":
        obj = get_object_or_404(Wallet, user=user)
        report = Report("Cartera · Movimientos", f"Cliente {user.pk} / Cartera {obj.pk}", span, obj.currency)
        entries = obj.transactions.select_related("deposit", "lumaquote", "wallet", "internal_transfer")
        stored = obj.available_balance
    else:
        if not key.isascii() or not key.isdecimal() or len(key) > 18:
            raise Http404
        obj = get_object_or_404(TradingAccount, pk=int(key), user=user)
        report = Report("Trading · Movimientos", f"Cuenta {obj.pk} / {obj.account_type}", span, obj.currency)
        entries = LedgerEntry.objects.filter(account=obj)
        stored = obj.balance
    ordered = entries.order_by("created_at", "pk")
    prior = ordered.filter(created_at__lt=span.start).last() if span.start else None
    later = ordered.filter(created_at__gte=span.end).first()
    moves = ordered.filter(**span.bounds("created_at"))
    opening = prior.balance_after if prior else None
    positive = negative = ZERO
    running = opening
    for row in moves.iterator(chunk_size=500):
        if opening is None:
            opening = running = row.balance_after - row.amount
        running += row.amount
        if row.amount > 0:
            positive += row.amount
        else:
            negative += row.amount
        if running != row.balance_after:
            raise InvalidReport("El libro presenta una diferencia. Solicita la revisión del extracto.")
        report.add(row.created_at, "Movimiento", row.pk, movement_text(row), row.amount, row.balance_after)
    closing = later.balance_after - later.amount if later else stored
    if running is not None and running != closing:
        raise InvalidReport("El saldo de cierre requiere conciliación. Solicita una revisión.")
    if obj.created_at >= span.end and not prior and not report.rows:
        raise InvalidReport("La cuenta todavía no existía en ese período.")
    if not prior and not report.rows and not later:
        report.notes.append(
            "Sin movimientos contables registrados. Única referencia disponible: saldo actual."
        )
    report.totals = {
        "Saldo inicial": closing if opening is None else opening,
        "Entradas": positive,
        "Salidas": negative,
        "Saldo final": closing,
    }
    if key == "wallet":
        report.notes.append("Solo los movimientos afectan al saldo. El detalle de pagos es informativo.")
        debits = withdrawals(WithdrawalRequest.objects.filter(user=user)).select_related("debit_tx")
        dates = (
            Q(**span.bounds("created_at"))
            | Q(**span.bounds("paid_on"))
            | Q(**span.bounds("debit_tx__created_at"))
        )
        for wd in debits.filter(dates).order_by("created_at", "pk").iterator():
            if span.contains(wd.created_at):
                report.add(wd.created_at, "Solicitud", wd.pk, "Retiro bruto", wd.amount_usd)
            if wd.debit_tx_id and wd.debit_tx.wallet_id == obj.pk and span.contains(wd.debit_tx.created_at):
                report.add(
                    wd.debit_tx.created_at,
                    "Débito",
                    wd.pk,
                    f"Movimiento {wd.debit_tx_id}",
                    wd.debit_tx.amount,
                )
            if wd.status == WithdrawalRequest.STATUS_COMPLETED and span.contains(wd.paid_on):
                fee = f"{wd.fee_amount:.2f}" if wd.fee_amount is not None else "sin dato"
                report.add(wd.paid_on, "Pago", wd.pk, f"Retiro neto / comisión {fee}", wd.net_amount)
            elif wd.status == WithdrawalRequest.STATUS_COMPLETED and wd.paid_on is None:
                report.notes.append(f"Retiro {wd.pk} completado sin fecha de pago verificable.")
    else:
        report.notes.append(
            "El resultado de las operaciones cerradas es informativo. El saldo usa solo movimientos."
        )
        trades = Trade.objects.filter(account=obj, **span.bounds("closed_at")).order_by("closed_at", "pk")
        for t in trades.iterator():
            detail = f"{t.symbol} {t.trade_type} / {t.lot_size:f} lotes / {t.entry_price} a {t.exit_price}"
            report.add(t.closed_at, "Cierre", t.pk, detail, t.profit_loss)
    return report


def check_posting(item, ref, expected, kind):
    operation = item.treasury_operation
    tx = operation.wallet_transaction if operation else None
    if (
        tx is None
        or tx.wallet.user_id != ref.user_id
        or tx.amount != expected
        or tx.tx_type != kind
        or tx.wallet.currency != "USD"
    ):
        raise InvalidReport("El movimiento IB requiere una revisión de cartera.")


def ib_report(ref, span, basis="activity"):
    from .ib_reporting import commercial_lots, direct_clients

    clients = direct_clients(ref, span.end).filter(attributed_at__lt=span.end)
    direct = None
    if basis == "registration":
        clients = clients.filter(**span.bounds("referred_user__date_joined"))
        direct = clients
        report = Report("Comisiones IB · Altas directas", f"Afiliado {ref.pk}", span)
        report.notes.append(
            "Filtro por fecha de registro. Solo referidos directos dados de alta en el intervalo. "
            "Importes acumulados hasta el cierre. Se excluyen las comisiones de red."
        )
        days = (
            clients.order_by()
            .annotate(day=TruncDate("referred_user__date_joined", tzinfo=UTC))
            .values("day")
            .annotate(total=Count("pk"))
            .order_by("day")
        )
        for day in days.iterator():
            report.add(
                datetime.combine(day["day"], time.min, UTC),
                "Altas del día",
                "",
                f"Clientes directos {day['total']}",
            )
        # Keep the chosen dates on the document. Use all recorded activity through that cutoff.
        span = Window(None, span.end)
    elif basis == "activity":
        report = Report("Comisiones IB · Movimientos", f"Afiliado {ref.pk}", span)
        report.notes.append("Filtro por fecha de movimiento. Incluye clientes de cualquier fecha de alta.")
    else:
        raise InvalidReport("Elige fecha de movimiento o de registro.")
    totals = ib_totals(ref, span, direct)
    report.totals = {
        "Generado": totals["generated"],
        "Pendiente": totals["pending"],
        "Acreditado": totals["credited"],
        "Revertido": totals["reversed"],
        "Neto acreditado": totals["net"],
    }
    report.notes += [
        "Neto = acreditaciones menos ajustes ejecutados en el intervalo contable.",
        "Pendiente incluye aprobaciones sin abono de las comisiones del informe.",
    ]
    users = clients.values("referred_user_id")
    lots = commercial_lots(span.end).filter(account__user_id__in=users, **span.bounds("created_at"))
    volume = lots.aggregate(total=Sum("qty", default=ZERO))["total"]
    deposits = sum(
        (
            qs.filter(**span.bounds("credited_at")).aggregate(total=Sum(field, default=ZERO))["total"]
            for qs, field, _ in confirmed_deposit_sources(users, span.end)
        ),
        ZERO,
    )
    payout = withdrawal_summary(
        WithdrawalRequest.objects.filter(user_id__in=users, status=WithdrawalRequest.STATUS_COMPLETED), span
    )
    report.notes.append(
        f"Referidos directos / Lotes {volume:f} / Depósitos {deposits:.2f} USD / Retiros pagados brutos {payout['gross']:.2f} USD."
    )
    if payout["unknown"]:
        report.notes.append(
            f"Solicitudes completadas sin fecha de pago verificable {payout['unknown']:.2f} USD. Se excluyen del total pagado."
        )
    report.notes.append(f"Retenido dentro del pendiente según registro disponible {totals['held']:.2f} USD.")
    base, adjustments = commissions(ref, direct)
    created = Q(**span.bounds("created_at"))
    paid = Q(status=Obligation.ST_CREDITED, **span.bounds("credited_at"))
    credited = adjusted = generated = ZERO
    for ob in (
        base.filter(created | paid)
        .select_related("attribution", "treasury_operation__wallet_transaction__wallet")
        .order_by("created_at", "pk")
        .iterator()
    ):
        is_direct = (
            ob.rule_type != IBCommissionRule.RULE_SUB_IB_PER_LOT
            and ob.attribution_id
            and ob.attribution.referral_id == ref.pk
        )
        source = f"Directa / Ref. {ob.attribution_id}" if is_direct else "Red"
        if span.contains(ob.created_at):
            detail = [source, ob.rule_type]
            if ob.basis_quantity is not None:
                detail.append(f"{ob.basis_quantity:f} lotes")
            rate = commission_rate_label(ob)
            if rate:
                detail.append(rate)
            meta = ob.metadata or {}
            if "carry_after" in meta:
                detail.append(f"Fracción {meta['carry_after']}")
            if ob.status == Obligation.ST_CREDITED and not ob.credited_at:
                raise InvalidReport("Falta la fecha de una acreditación. Solicita revisión.")
            if ob.is_held and ob.held_at and ob.held_at < span.end:
                detail.append("Retenida")
            if ob.status == Obligation.ST_ACCRUED:
                detail.append("Acumulada")
            generated += ob.calculated_amount
            report.add(ob.created_at, "Generación", ob.pk, " / ".join(detail), ob.calculated_amount)
        if ob.status == Obligation.ST_CREDITED and span.contains(ob.credited_at):
            check_posting(ob, ref, ob.calculated_amount, WalletTransaction.TX_REBATE)
            credited += ob.calculated_amount
            report.add(ob.credited_at, "Abono", ob.pk, source, ob.calculated_amount)
    if adjustments.filter(executed_at=None, **span.bounds("created_at")).exists():
        raise InvalidReport("Hay ajustes sin fecha de ejecución. Solicita revisión.")
    for adj in (
        adjustments.filter(**span.bounds("executed_at"))
        .select_related("treasury_operation__wallet_transaction__wallet")
        .order_by("executed_at", "pk")
        .iterator()
    ):
        check_posting(adj, ref, -adj.amount, WalletTransaction.TX_CORRECTION)
        adjusted += adj.amount
        report.add(adj.executed_at, "Ajuste", adj.obligation_id, f"Reversión {adj.pk}", -adj.amount)
    if (generated, credited, adjusted) != (totals["generated"], totals["credited"], totals["reversed"]):
        raise InvalidReport("El cierre IB requiere conciliación.")
    report.rows.sort(key=lambda row: row[0])
    return report


@never_cache
@login_required
@require_GET
def download(request, *, affiliate=False):
    if not request.user.is_active:
        raise Http404
    fmt = request.GET.get("format")
    if fmt not in {"pdf", "csv"}:
        return HttpResponseBadRequest("Elige PDF o CSV.")
    try:
        # Build the whole snapshot on one database view, then release it before rendering.
        with transaction.atomic():
            if connection.vendor == "postgresql" and not connection.savepoint_ids:
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            span = window(request.GET, timezone.now())
            if affiliate:
                report = ib_report(
                    get_object_or_404(Referral, user=request.user), span, request.GET.get("basis", "activity")
                )
            else:
                report = account_report(request.user, request.GET.get("account", "wallet"), span)
    except InvalidReport as exc:
        return HttpResponseBadRequest(str(exc))
    from .statement_files import response

    return response(report, fmt)
