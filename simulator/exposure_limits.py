"""Internal cumulative caps. Only DEMO. Never route or offset a hedge."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal as D

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max

from .demo_terms import DEMO_SYMBOLS
from .models import (AuditLog, BrokerRiskLock, DemoExposureLimit as Limit, IBNetworkLink,
                     Referral, RiskRule, TradingAccount)

ZERO = D("0")
ALL = "*"


def can_edit(user):
    return user.is_active and user.is_staff and (
        user.is_superuser or (user.has_perm("simulator.change_riskrule")
                              and user.has_perm("simulator.change_brokersnapshot")))


def current_rules():
    latest = Limit.objects.order_by().values("scope", "target").annotate(last=Max("id")).values("last")
    return list(Limit.objects.filter(pk__in=latest).exclude(mode="off"))


def demo_accounts():
    return TradingAccount.objects.filter(account_type="DEMO")


def validate_target(scope, target):
    if scope == "symbol" and target in DEMO_SYMBOLS:
        return
    if scope in ("client", "ib") and target == ALL:
        return
    if target.isascii() and target.isdecimal() and 0 < int(target) < 2**63 and str(int(target)) == target:
        if scope == "account" and demo_accounts().filter(pk=target).exists():
            return
        if scope == "client" and demo_accounts().filter(user_id=target).exists():
            return
        if scope == "ib" and Referral.objects.filter(pk=target).exists():
            return
    raise ValidationError("Comprueba el identificador, el instrumento y la modalidad DEMO.")


def validate_rule(rule):
    rule.full_clean(exclude=["prior_usd"])
    validate_target(rule.scope, rule.target)
    if not rule.reason.strip():
        raise ValidationError("Indica el motivo del cambio.")
    if rule.scope == "account" and rule.usd is not None and rule.usd > D("9999999999.99"):
        raise ValidationError("Supera el máximo del campo de cuenta.")
    if rule.mode == "off":
        if rule.lots is not None or rule.usd is not None:
            raise ValidationError("Para desactivar, deja ambos topes vacíos.")
    elif not any((rule.lots, rule.usd)) or any(
            n is not None and (not n.is_finite() or n <= 0) for n in (rule.lots, rule.usd)):
        raise ValidationError("Indica al menos un límite positivo.")


@transaction.atomic
def publish(actor, rule, previous, expected_usd=None):
    """Shares the order-open lock. No original rule is opted in by migration."""
    if not can_edit(actor):
        raise PermissionDenied
    if rule.pk is not None:
        raise ValidationError("Crea una nueva revisión.")
    rule.actor_id = actor.pk
    rule.prior_usd = None
    validate_rule(rule)
    BrokerRiskLock.objects.get_or_create(pk=1)
    BrokerRiskLock.objects.select_for_update().get(pk=1)
    last = Limit.objects.filter(scope=rule.scope, target=rule.target).first()
    if (last.pk if last else 0) != previous:
        raise ValidationError("La regla cambió. Vuelve a simular.")
    if rule.mode == "off" and (not last or last.mode == "off"):
        raise ValidationError("No hay un límite activo para desactivar.")
    if rule.scope == "account":
        from .risk_engine import get_or_create_risk_rule
        account = demo_accounts().select_for_update().filter(pk=rule.target).first()
        if not account:
            raise ValidationError("Cuenta de práctica no disponible.")
        old = RiskRule.objects.select_for_update().filter(account=account).first()
        if (old.max_exposure_usd if old else None) != expected_usd:
            raise ValidationError("El importe de cuenta cambió. Vuelve a simular.")
        # Restore the original reference when withdrawing the monetary override.
        was_usd = last is not None and last.usd is not None
        if rule.usd is not None or was_usd:
            existing = old or get_or_create_risk_rule(account)
            baseline = last.prior_usd if was_usd else existing.max_exposure_usd
            rule.prior_usd = baseline if rule.usd is not None else None
            existing.max_exposure_usd = rule.usd if rule.usd is not None else baseline
            existing.save(update_fields=["max_exposure_usd", "updated_at"])
    rule.save(force_insert=True)
    return rule


@dataclass(frozen=True)
class Usage:
    rule: Limit
    key: str
    lots: D = ZERO
    usd: D = ZERO
    missing: int = 0

    def plus(self, item):
        return Usage(self.rule, self.key, self.lots + item.gross_quantity,
                     self.usd + item.gross_notional, self.missing + item.unpriced_position_count)


def _lineage(referral, parents):
    seen = set()
    while referral:
        if referral in seen:
            raise ValidationError("La red de afiliación necesita revisión.")
        seen.add(referral)
        yield str(referral)
        referral = parents.get(referral)


def usage(book, rules, account_id=None, symbol=None):
    """Use the same valued book as the nine existing checks, including frozen marks."""
    if book.risk_scope != "demo":
        raise ValidationError("Se requiere una valoración de práctica.")
    need_ib = any(r.scope == "ib" for r in rules)
    grouped = need_ib or any(r.scope == "client" for r in rules)
    index = defaultdict(list)
    totals = {}
    for rule in rules:
        index[rule.scope, rule.target].append(rule)
        if rule.target != ALL:
            totals[rule.scope, rule.target, rule.pk] = Usage(rule, rule.target)
    ids = set(book.by_account)
    if account_id is not None:
        ids.add(account_id)
    parents = dict(IBNetworkLink.objects.values_list("child_id", "parent_id")) if need_ib else {}
    keys = {}
    if grouped or account_id is not None:
        fields = ["pk", "user_id"]
        if need_ib:
            fields.append("user__referral_attribution__referral_id")
        for row in demo_accounts().filter(pk__in=ids).values_list(*fields):
            pk, owner = row[:2]
            member = [("account", str(pk)), ("client", str(owner))]
            if need_ib:
                member.extend(("ib", code) for code in _lineage(row[2], parents))
            keys[pk] = member
        if ids != keys.keys():
            raise ValidationError("No se pudo confirmar el grupo DEMO.")
    for pk in ids:
        keys.setdefault(pk, [("account", str(pk))])
        for scope, key in keys[pk]:
            for rule in index.get((scope, key), []) + index.get((scope, ALL), []):
                slot = (scope, key, rule.pk)
                value = totals.setdefault(slot, Usage(rule, key))
                if pk in book.by_account:
                    totals[slot] = value.plus(book.by_account[pk])
    for slot, value in totals.items():
        if slot[0] == "symbol" and slot[1] in book.by_symbol:
            totals[slot] = value.plus(book.by_symbol[slot[1]])
    if account_id is None:
        return list(totals.values())
    relevant = set(keys[account_id] + [("symbol", symbol)])
    return [value for slot, value in totals.items() if slot[:2] in relevant]


def evaluate(book, account_id, symbol, qty, price, contract_size):
    from .broker_risk import RiskCheckResult, STATUS_PASS, STATUS_WARNING, STATUS_FAIL
    rules = current_rules()
    if not rules:
        return []
    if not qty.is_finite() or qty <= ZERO:
        raise ValidationError("Tamaño inválido.")
    amount = None
    if price is not None and contract_size is not None:
        amount = qty * D(str(price)) * D(str(contract_size))
        if not amount.is_finite() or amount <= ZERO:
            raise ValidationError("Importe inválido.")
    results = []
    for item in usage(book, rules, account_id, symbol):
        rule = item.rule
        if rule.scope == "account" and rule.usd is not None:
            stored = RiskRule.objects.filter(account_id=account_id).values_list("max_exposure_usd", flat=True).first()
            if stored != rule.usd:
                raise ValidationError("Revisar la regla de cuenta y su versión.")
        for unit, increment in (("lots", qty), ("usd", amount)):
            cap = getattr(rule, unit)
            if cap is None:
                continue
            if increment is None or (unit == "usd" and item.missing):
                if rule.mode == "block":
                    results.append(RiskCheckResult("DEMO_LIMIT_UNAVAILABLE", STATUS_FAIL,
                        "Valoración DEMO incompleta.", revision_id=rule.pk))
                continue
            used = getattr(item, unit)
            projected = used + increment
            status = STATUS_PASS
            if projected > cap and rule.mode == "block":
                status = STATUS_FAIL
            elif projected * 100 >= cap * rule.warning_pct:
                status = STATUS_WARNING
            code = f"DEMO_{rule.scope.upper()}_{unit.upper()}"
            # No other customer's exposure, affiliate identity or aggregate is sent to a trader.
            message = ("Límite de exposición DEMO. Reduce el tamaño o contacta a la mesa."
                       if status == STATUS_FAIL else "Exposición DEMO comprobada.")
            results.append(RiskCheckResult(code, status, message, used, increment, cap, rule.pk))
    return results


def record(decision, account_id, symbol, source):
    """Persist only warnings and rejections in the existing order transaction."""
    rows = [{"revision": c.revision_id, "rule": c.rule, "status": c.status,
             "used": str(c.current_value), "order": str(c.requested_value), "cap": str(c.limit_value)}
            for c in decision.risk_checks if getattr(c, "revision_id", None) and c.status != "PASS"]
    if rows or decision.reason_code == "DEMO_LIMIT_UNAVAILABLE":
        AuditLog.objects.create(account_id=account_id, event_type="demo.exposure.limit",
            action="Control de exposición DEMO", detail={"checks": rows, "source": source,
            "symbol": symbol, "passed_risk": decision.allowed, "code": decision.reason_code})
