"""Aggregate queries only. No partner permission maps to an operational endpoint."""
from datetime import timedelta, timezone as tz

from django.contrib.auth import get_user_model
from django.utils import timezone

from . import models as m
from . import owner_finance
from .aml_models import ComplianceAlert
from .ops_book_flow import BOOK_B

SCOPED = {
    "book_a": "Libro A · seguimiento de rutas",
    "book_b": "Libro B · ejecución interna",
    "risk": "Riesgo y cuentas",
    "finance": "Resultado financiero",
}
GLOBAL = {
    "crm": "Clientes y registro",
    "ib": "Afiliados y comisiones",
    "deposits": "Depósitos",
    "withdrawals": "Retiros",
    "pamm": "PAMM · tarifas y reparto según el permiso financiero de REAL o DEMO",
    "funding": "Desafíos y fondeo",
    "kyc": "Identidad y cumplimiento",
    "support": "Soporte",
}
GROUPS = {
    scope: {key + "_" + scope: label for key, label in SCOPED.items()}
    for scope in ("real", "demo")
}
GROUPS["general"] = GLOBAL
LABELS = {key: scope.upper() + " · " + label
          for scope, items in GROUPS.items() for key, label in items.items()}


def _scoped(key, scope, now, pamm):
    if key == "finance":
        data = owner_finance.report("today", now.date(), now.date(), now, scope, pamm=pamm)
        notes = "Resultado parcial · hay registros por revisar." if (
            data["overview_gap"] or data["undated"]) else "Resultado registrado · corte UTC"
        if scope == "real":
            if pamm is None:
                notes += " Solo conceptos autorizados."
            elif data["pamm_gap"]:
                notes = "Resultado parcial · PAMM REAL sin verificar y fuera de los totales."
        return [("Hoy", data["today"]["label"]), ("Este mes", data["month"]["label"])], notes
    types = ["DEMO"] if scope == "demo" else m.TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES
    accounts = m.TradingAccount.objects.filter(account_type__in=types)
    if key == "risk":
        return [("Cuentas", accounts.count()),
                ("Posiciones abiertas", m.Position.objects.filter(account__in=accounts).count())], ""
    routes = m.RoutingDecision.objects.filter(account__in=accounts, decided_at__lte=now)
    if key == "book_b":
        routes = routes.filter(book=BOOK_B)
        title, note = "Decisiones internas", "Decisiones de enrutamiento al Libro B."
    elif key == "book_a":
        routes = routes.exclude(book=BOOK_B)
        title, note = "Rutas sin confirmar", "No acreditan ejecución del proveedor de liquidez."
    else:
        raise ValueError(key)
    return [(title, routes.count()), ("Últimas 24 h", routes.filter(
        decided_at__gte=now - timedelta(days=1)).count())], note


def _general(key, now):
    if key == "crm":
        users = get_user_model().objects.filter(is_staff=False, is_superuser=False)
        return [("Registros", users.count()), ("Últimos 7 días", users.filter(
            date_joined__gte=now - timedelta(days=7), date_joined__lte=now).count())], ""
    pairs = {
        "ib": (("Referidos", m.Referral), ("Obligaciones de comisión", m.IBCommissionObligation)),
        "deposits": (("Registros de depósito", m.Deposit),),
        "withdrawals": (("Solicitudes de retiro", m.WithdrawalRequest),),
        "pamm": (("Versiones de tarifas", m.PammSuccessFee),),
        "funding": (("Inscripciones", m.ChallengeEnrollment), ("Solicitudes de pago", m.FundedPayoutRequest)),
        "kyc": (("Perfiles KYC", m.KYCProfile), ("Alertas AML", ComplianceAlert)),
        "support": (("Tickets", m.SupportTicket),),
    }
    return [(label, model.objects.count()) for label, model in pairs[key]], "Total histórico"


def cards(scope, grants, *, now=None, pamm=None):
    if scope != "real" or not {"finance_real", "pamm"} <= set(grants):
        pamm = None
    now = now or timezone.now().astimezone(tz.utc)
    result = []
    for code, title in GROUPS[scope].items():
        if code not in grants:
            continue
        values, note = (_general(code, now) if scope == "general" else
                        _scoped(code.removesuffix("_" + scope), scope, now, pamm))
        result.append({"title": "PAMM · tarifas" if code == "pamm" else title, "values": values, "note": note})
    return result
