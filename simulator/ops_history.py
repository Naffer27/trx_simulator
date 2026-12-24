"""Read-only Ops counters and their paginated Admin drill-downs."""
import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Exists, F, OuterRef, Q, QuerySet, Sum
from django.db.models.functions import Coalesce
from django.http import Http404
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET

from .deposit_admin_overview import STATES, can_view_luma
from .luma_models import LumaQuote
from .models import (
    Deposit, EmailVerification, InternalTransfer, KYCProfile, Position, SupportTicket, Trade,
    TradingAccount, Wallet, WalletTransaction, WithdrawalRequest,
)
from .reporting_scope import ACCOUNT_SCOPES, scope_accounts
from .two_factor import staff_require_2fa

log = logging.getLogger(__name__)
PRIORITY = ("real", "prop", "demo", "other")
SUPPORT_QUEUE = ("open", "pending", "pending_support", "pending_customer", "escalated")
WITHDRAW_QUEUE = ("pending", "processing")


def by_holder(qs, field, scope, *, money=False):
    """User records have no account FK. Assign once, using current ownership.

    Wallet payments are never demo funds. Without a real holder they belong
    to the separate unassigned queue, even if a practice account exists.
    """
    accounts = TradingAccount.objects.filter(user_id=OuterRef(field))
    for category in (("real",) if money else PRIORITY):
        owns = Exists(scope_accounts(accounts, category))
        if category == scope:
            return qs.filter(owns)
        qs = qs.filter(~owns)
    return qs if scope == "unassigned" else qs.none()


@dataclass
class Report:
    label: str
    qs: QuerySet
    date: str
    owner: str
    filters: dict
    extra: QuerySet | None = None

    def sources(self):
        return [self.qs] if self.extra is None else [self.qs, self.extra]

    def allowed(self, request):
        def can_view(model):
            return admin.site.get_model_admin(model).has_view_or_change_permission(request)
        if not can_view(self.qs.model):
            return False
        if self.extra is not None and not can_view_luma(request.user):
            return False
        if self.qs.model is Wallet and not can_view(WalletTransaction):
            return False
        return True

    def subsets(self, state):
        for i, qs in enumerate(self.sources()):
            yield qs if state == "all" else qs.filter(self.filters[state][1+i])

    def counts(self):
        totals = {}
        for i, qs in enumerate(self.sources()):
            parts = {"c_"+key: Count("pk", filter=rule[1+i])
                     for key, rule in self.filters.items()}
            result = qs.aggregate(c_all=Count("pk"), **parts)
            for key, value in result.items():
                totals[key[2:]] = totals.get(key[2:], 0) + value
        return totals


def _states(choices):
    return {key: (label, Q(status=key)) for key, label in choices}


def reports(scope, now):
    """Every condition here serves both the card and its Admin list."""
    users = by_holder(get_user_model().objects.all(), "pk", scope)
    accounts = scope_accounts(TradingAccount.objects.all(), scope)
    kyc = by_holder(KYCProfile.objects.all(), "user_id", scope)
    tickets = by_holder(SupportTicket.objects.all(), "user_id", scope)
    transfers = scope_accounts(InternalTransfer.objects.all(), scope, "trading_account__")
    trades = scope_accounts(Trade.objects.all(), scope, "account__")
    positions = scope_accounts(Position.objects.all(), scope, "account__")
    cutoff = now - timedelta(hours=48)
    recent = now - timedelta(days=7)
    pending = Q(status__in=WITHDRAW_QUEUE)
    closed = Q(closed_at__isnull=False)
    yield "users", Report("Usuarios", users, "date_joined", "", {
        "active": ("Habilitados", Q(is_active=True)),
        "inactive": ("Inactivos", Q(is_active=False)),
        "new": ("Altas en 7 días", Q(date_joined__gte=recent)),
        "missing": ("Sin perfil KYC", Q(kyc_profile__isnull=True)),
    })
    yield "accounts", Report("Cuentas", accounts, "created_at", "user", {
        "active": ("Activas", Q(status="Activo")),
        "other": ("Otros estados", ~Q(status="Activo")),
    })
    yield "kyc", Report("Perfiles KYC", kyc, "updated_at", "user", _states([
        ("approved", "Aprobados"), ("pending", "En revisión"),
        ("rejected", "Rechazados"), ("not_started", "Sin iniciar"),
    ]))
    yield "support", Report("Soporte", tickets, "created_at", "user", {
        "queue": ("En seguimiento", Q(status__in=SUPPORT_QUEUE)),
        **_states(SupportTicket.STATUS_CHOICES),
    })
    if scope in ("real", "unassigned"):
        def money(model, field="user_id"):
            return by_holder(model.objects.all(), field, scope, money=True)
        legacy, luma = money(Deposit), money(LumaQuote)
        posted = Q(credited=True)
        booked = Q(credited_at__isnull=False)
        final_np = Q(status__in=["failed", "refunded", "expired"])
        final_luma = Q(status__in=["FAILED", "CANCELLED", "EXPIRED"])
        waiting_np, waiting_luma = ~posted & ~final_np, ~booked & ~final_luma
        stale = Q(created_at__lte=cutoff)
        yield "deposits", Report("Depósitos · solicitudes", legacy, "created_at", "user", {
            "credited": ("Abonados", posted, booked),
            "waiting": ("En proceso", waiting_np, waiting_luma),
            "luma": ("Luma", Q(pk__isnull=True), Q(pk__isnull=False)),
            "nowpayments": ("NOWPayments", Q(pk__isnull=False), Q(pk__isnull=True)),
            "failed": ("Finalizados sin abono", ~posted & final_np, ~booked & final_luma),
            "late": ("En proceso ≥ 48 h", waiting_np & stale, waiting_luma & stale),
            "expired": ("Luma vencidos sin abono", Q(pk__isnull=True), ~booked & Q(expires_at__lte=now)),
            "review": ("Luma en revisión", Q(pk__isnull=True), Q(status="REVIEW")),
        }, luma)
        yield "withdrawals", Report("Retiros", money(WithdrawalRequest), "created_at", "user", {
            "queue": ("Pendientes y en proceso", pending),
            **_states([("pending", "Pendientes"), ("approved", "Aprobados"),
                       ("processing", "En proceso"), ("completed", "Completados"),
                       ("rejected", "Rechazados"), ("failed", "Fallidos")]),
            "late": ("En cola ≥ 48 h", pending & Q(created_at__lte=cutoff)),
        })
        refunds = Q(tx_type="CORRECTION", amount__gt=0) & (
            Q(note__startswith="Refund — payout attempt #") |
            Q(note__startswith="Refund — payout #") |
            Q(note__startswith="Refund — retiro #"))
        yield "ledger", Report("Asientos de cartera", money(WalletTransaction, "wallet__user_id"),
                               "created_at", "wallet__user", {
            "deposits": ("Depósitos", Q(tx_type="DEPOSIT")),
            "withdraws": ("Retiros", Q(tx_type="WITHDRAW")),
            "refunds": ("Devoluciones identificadas", refunds),
            "corrections": ("Correcciones", Q(tx_type="CORRECTION")),
            "transfers": ("Transferencias", Q(tx_type__in=["TRANSFER_IN", "TRANSFER_OUT"])),
        })
        wallets = money(Wallet).annotate(ledger_total=Coalesce(
            Sum("transactions__amount"), Decimal("0.00")))
        matches = Q(available_balance=F("ledger_total"))
        yield "wallets", Report("Carteras · saldo frente al libro", wallets, "updated_at", "user", {
            "ok": ("Cuadradas", matches),
            "diff": ("Con diferencia", ~matches),
        })
    yield "transfers", Report("Transferencias internas", transfers, "created_at", "wallet__user", _states([
        ("PENDING", "Pendientes"), ("PROCESSING", "En proceso"), ("COMPLETED", "Completadas"),
        ("FAILED", "Fallidas"), ("REVERSED", "Revertidas"),
    ]))
    yield "trades", Report("Operaciones", trades, "opened_at", "account__user", {
        "closed": ("Cerradas", closed),
        "won": ("Ganadoras", closed & Q(profit_loss__gt=0)),
        "lost": ("Perdedoras", closed & Q(profit_loss__lt=0)),
        "flat": ("Sin variación", closed & Q(profit_loss=0)),
        "unknown": ("Sin resultado registrado", closed & Q(profit_loss__isnull=True)),
    })
    yield "positions", Report("Posiciones abiertas", positions, "opened_at", "account__user", {
        "buy": ("Compra", Q(side="BUY")), "sell": ("Venta", Q(side="SELL")),
    })


def _url(scope, key, state):
    return reverse("admin:ops_history", args=[key, state]) + "?" + urlencode({"account_scope": scope})


def _change(model, pk):
    if model is LumaQuote:
        return reverse("admin:simulator_deposit_luma", args=[pk])
    return reverse("admin:%s_%s_change" % (model._meta.app_label, model._meta.model_name), args=[pk])


def _deposits(report):
    rows = []
    for qs in report.subsets("credited"):
        luma = qs.model is LumaQuote
        fields = ["credit_usd", "network"] if luma else ["amount_usd", "crypto_currency"]
        for row in qs.order_by(F("credited_at").desc(nulls_last=True), "-pk").values(
                "pk", "user__username", "credited_at", *fields)[:10]:
            rows.append({
                "id": str(row["pk"])[:8] if luma else row["pk"],
                "user__username": row["user__username"], "credited_at": row["credited_at"],
                "source": "Luma" if luma else "NOWPayments",
                "amount_usd": row[fields[0]], "crypto_currency": row[fields[1]],
                "admin_url": _change(qs.model, row["pk"]),
            })
    return sorted(rows, key=lambda row: (row["credited_at"] is not None, row["credited_at"]),
                  reverse=True)[:10]


def _latest(key, report, ctx):
    if key == "kyc":
        ctx["kyc_pending"] = list(next(report.subsets("pending")).order_by("-submitted_at", "-pk")
                                  .values("id", "user__username", "user__email", "country", "submitted_at")[:10])
    elif key == "support":
        ctx["open_tickets"] = list(next(report.subsets("queue")).order_by("-created_at", "-pk")
                                   .values("id", "user__username", "category", "subject", "status", "priority", "created_at")[:10])
    elif key == "withdrawals":
        for name, state, order in (("withdrawals_pending", "queue", "-created_at"),
                                   ("stuck_withdrawals", "late", "created_at")):
            ctx[name] = list(next(report.subsets(state)).order_by(order, "-pk")
                             .values("id", "user__username", "amount_usd", "crypto_currency", "status", "created_at")[:10])
    elif key == "deposits":
        ctx["deposits_recent"] = _deposits(report)
    elif key == "trades":
        ctx["trade_totals"] = list(next(report.subsets("closed")).order_by()
            .values("account__currency").annotate(volume=Sum("lot_size"), pnl=Sum("profit_loss"),
                                                missing=Count("pk", filter=Q(profit_loss__isnull=True))))


# The account selector scopes the existing history only. A customer with
# both DEMO and real accounts belongs to each corresponding card once.
CUSTOMER_CARDS = {
    "new": ("Nuevos registros", "Últimos 7 días", None),
    "unassigned": ("Sin cuenta de trading", "Registro sin cuenta", TradingAccount),
    "demo": ("Con cuenta DEMO", "Al menos una DEMO", TradingAccount),
    "real": ("Con cuenta real", "Al menos una real", TradingAccount),
    "pending": ("Correo sin verificar", "Verificación pendiente", EmailVerification),
    "funded": ("Con primer depósito", "Abono confirmado", Deposit),
}


def _customer_report(request, now, state=None):
    """Allow the same user subsets in Ops and Admin. Never load account balances."""
    def can_view(model):
        return admin.site.get_model_admin(model).has_view_or_change_permission(request)

    user = get_user_model()
    if not can_view(user):
        raise PermissionDenied
    customers = user.objects.filter(is_staff=False, is_superuser=False, date_joined__lte=now)
    accounts = TradingAccount.objects.filter(user_id=OuterRef("pk"))
    # Match the CRM's funding evidence. EXISTS counts customers, including
    # a customer paid through both providers, exactly once.
    legacy = Deposit.objects.filter(
        user_id=OuterRef("pk"), credited=True, credited_at__lte=now, challenge_product__isnull=True,
    ).filter(Q(confirmed_amount_usd__gt=0) | Q(confirmed_amount_usd__isnull=True, amount_usd__gt=0))
    luma = LumaQuote.objects.filter(
        user_id=OuterRef("pk"), status="CREDITED", credited_at__lte=now, credit_usd__gt=0,
        wallet_transaction__tx_type=WalletTransaction.TX_DEPOSIT,
        wallet_transaction__wallet__user_id=F("user_id"),
        wallet_transaction__amount=F("credit_usd"),
    )
    predicates = {
        "new": Q(date_joined__gte=now - timedelta(days=7)),
        "unassigned": ~Exists(accounts),
        "demo": Exists(scope_accounts(accounts, "demo")),
        "real": Exists(scope_accounts(accounts, "real")),
        "pending": Exists(EmailVerification.objects.filter(user_id=OuterRef("pk"), verified=False)),
        "funded": Exists(legacy) | Exists(luma),
    }
    filters = {}
    for key, (label, _, model) in CUSTOMER_CARDS.items():
        if model and not can_view(model):
            continue
        if key == "funded" and not can_view_luma(request.user):
            continue
        filters[key] = (label, predicates[key])
    if state is not None and state != "all":
        if state not in CUSTOMER_CARDS:
            raise Http404
        if state not in filters:
            raise PermissionDenied
    return Report("Clientes", customers, "date_joined", "", filters)


def _customer_summary(request, scope, now):
    report = _customer_report(request, now)
    totals = report.counts()
    return [
        {"key": key, "label": label, "note": note, "count": totals[key],
         "url": _url(scope, "customers", key)}
        for key, (label, note, _) in CUSTOMER_CARDS.items() if key in report.filters
    ]


def ops_context(request, scope, now):
    history, links, counts, errors, restricted = [], {}, {}, set(), set()
    ctx = dict(history=history, history_links=links, history_errors=errors,
               history_restricted=restricted, money_scope=scope in ("real", "unassigned"))
    try:
        ctx["customer_summary"] = _customer_summary(request, scope, now)
    except PermissionDenied:
        ctx["customer_summary"] = []
    except Exception:
        log.exception("Ops customer summary unavailable")
        ctx["customer_summary_error"] = True
    for key, report in reports(scope, now):
        group = {"key": key, "label": report.label}
        history.append(group)
        try:
            allowed = report.allowed(request)
            if not allowed:
                restricted.add(key)
                if key in ("ledger", "wallets", "transfers", "trades", "positions"):
                    group["restricted"] = True
                    continue
            if key == "users" and not request.user.has_perm("simulator.view_kycprofile"):
                report.filters.pop("missing")
            values = report.counts()
            if allowed:
                _latest(key, report, ctx)
                links[key] = {state: _url(scope, key, state) for state in values}
            counts[key] = values
            if not allowed:
                group["restricted"] = True
                continue
            group.update(total=values["all"], url=links.get(key, {}).get("all"), items=[
                (label, values[state], links.get(key, {}).get(state))
                for state, (label, *_) in report.filters.items()
            ])
        except Exception:
            log.exception("Ops report unavailable: %s", key)
            errors.add(key)
            group["error"] = True

    def value(key, state):
        if key in errors:
            return None
        return counts.get(key, {}).get(state, 0)

    ctx.update(
        open_tickets_count=value("support", "queue"),
        kyc_pending_count=value("kyc", "pending"),
        withdrawals_pending_count=value("withdrawals", "queue"),
        stuck_count=value("withdrawals", "late"),
        history_late_deposits=value("deposits", "late"),
        deposits_confirmed_count=value("deposits", "credited"),
        new_users_7d=value("users", "new"),
    )
    return ctx


# All fields are server-defined. Only fetch the columns displayed on the page.
DETAILS = {
    "users": ("is_active",),
    "accounts": ("account_type", "status"),
    "kyc": ("status", "submitted_at", "reviewed_at"),
    "support": ("status", "category"),
    "withdrawals": ("status", "amount_usd"),
    "ledger": ("tx_type", "amount", "wallet__currency"),
    "wallets": ("available_balance", "currency", "ledger_total"),
    "transfers": ("status", "trading_account_id", "direction", "amount"),
    "trades": ("symbol", "account_id", "account__currency", "lot_size", "profit_loss", "closed_at"),
    "positions": ("symbol", "side", "account_id", "qty"),
}


def _history_rows(report, key, state):
    qs = list(report.subsets(state))
    if key == "deposits":
        from django.db.models import CharField, Value
        from django.db.models.functions import Cast

        def payments(source, provider, amount, currency):
            return source.order_by().values(
                "created_at", "status", "credited_at", "user__username",
                ref=Cast("pk", CharField()), origin=Value(provider, output_field=CharField()),
                usd=F(amount), asset=F(currency),
            )
        legacy = payments(qs[0], "NOWPayments", "amount_usd", "crypto_currency")
        luma = payments(qs[1], "Luma", "credit_usd", "network")
        return legacy.union(luma, all=True).order_by("-created_at", "origin", "-ref")

    username = (report.owner + "__" if report.owner else "") + "username"
    return qs[0].order_by("-"+report.date, "-pk").values(
        "pk", report.date, *DETAILS[key], holder=F(username))


def _format_row(report, key, row):
    model = report.qs.model
    when = row[report.date]
    pk, user = row.get("pk"), row.get("holder")
    state, detail = "", ""
    if key == "deposits":
        pk, user = row["ref"], row["user__username"]
        if row["origin"] == "Luma":
            from uuid import UUID
            pk, model = UUID(pk), LumaQuote
        state = STATES.get(row["status"], row["status"])
        booked = "Abonado" if row["credited_at"] else "Sin fecha de abono"
        detail = f'{row["origin"]} · {row["usd"]:.2f} USD · {row["asset"]} · {booked}'
    elif key == "users":
        state = "Habilitado" if row["is_active"] else "Inactivo"
    elif key == "ledger":
        state = row["tx_type"]
        detail = f'{row["amount"]:+.2f} {row["wallet__currency"]}'
    elif key == "wallets":
        difference = row["available_balance"] - row["ledger_total"]
        state = "Diferencia" if difference else "Cuadrada"
        detail = f'Diferencia {difference:.2f} {row["currency"]}'
    elif key in ("positions", "trades"):
        state = f'#{row["account_id"]} · {row["symbol"]}'
        if key == "trades":
            pnl = row["profit_loss"]
            result = "—" if pnl is None else f'{pnl:.2f} {row["account__currency"]}'
            detail = f'{row["lot_size"]} lotes · Resultado {result}'
        else:
            detail = f'{row["side"]} · {row["qty"]}'
    else:
        state = dict(model._meta.get_field("status").choices or ()).get(row["status"], row["status"])
        if key == "kyc":
            date = row["reviewed_at"] or row["submitted_at"]
            detail = date.strftime("%Y-%m-%d %H:%M") if date else "—"
        elif key == "accounts":
            detail = row["account_type"]
        elif key == "support":
            detail = dict(SupportTicket.CATEGORY_CHOICES).get(row["category"], row["category"])
        elif key == "withdrawals":
            detail = f'{row["amount_usd"]:.2f} USD'
        elif key == "transfers":
            detail = f'#{row["trading_account_id"]} · {row["direction"]} · {row["amount"]:.2f}'
    return dict(pk=pk, user=user, when=when, state=state, detail=detail, url=_change(model, pk))


@staff_require_2fa
@require_GET
def admin_history(request, key, state):
    scope = request.GET.get("account_scope")
    if scope not in ACCOUNT_SCOPES:
        raise Http404
    global_customers = key == "customers"
    now = timezone.now()
    report = (_customer_report(request, now, state) if global_customers
              else dict(reports(scope, now)).get(key))
    if not report or (state != "all" and state not in report.filters):
        raise Http404
    if not report.allowed(request):
        raise PermissionDenied
    if key == "users" and state == "missing" and not request.user.has_perm("simulator.view_kycprofile"):
        raise PermissionDenied
    row_key = "users" if global_customers else key
    anchor = "#ops-customers" if global_customers else "#sec-history"
    page = Paginator(_history_rows(report, row_key, state), 50).get_page(request.GET.get("page"))
    request.current_app = admin.site.name
    return TemplateResponse(request, "admin/ops_history.html", {
        **admin.site.each_context(request),
        "title": report.label,
        "category": report.filters[state][0] if state != "all" else "Todos",
        "scope": "Resumen general" if global_customers else ACCOUNT_SCOPES[scope],
        "global_customers": global_customers,
        "ops_url": reverse("simulator:ops_panel") + "?" + urlencode({"account_scope": scope}) + anchor,
        "page": page, "rows": [_format_row(report, row_key, row) for row in page],
        "current": _url(scope, key, state),
        "full_history": _url(scope, key, "all"),
    })
