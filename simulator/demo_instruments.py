"""Per-account DEMO overlays. Never change global pricing or product permissions."""
from dataclasses import dataclass, asdict, replace
from datetime import timezone as utc
from decimal import Decimal as D

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from market_data.symbol_specs import get_spec, allowed_symbols

from .demo_terms import DEMO_SYMBOLS
from .gold_demo_policy import gold_demo_for_account
from .models import DemoInstrumentRevision as Revision, Position, PendingOrder, TradingAccount


def demo(account):
    return account.account_type == "DEMO" and account.currency == "USD"


def eligible(account):
    if not demo(account):
        return set()
    symbols = set(allowed_symbols()) & DEMO_SYMBOLS
    if gold_demo_for_account(account):
        symbols.add("XAU/USD")
    permitted = account.allowed_symbols_snapshot
    if permitted is not None:
        symbols.intersection_update(permitted)
    return symbols


def read_rules(account):
    if not demo(account) or not account.pk:
        return {}
    # One query for all symbols, including reset markers. No process cache.
    from django.db.models import Max
    ids = (Revision.objects.filter(account=account).values("symbol")
           .annotate(last=Max("id")).values("last"))
    return {r.symbol: dict(r.rules or {}, revision=r.pk)
            for r in Revision.objects.filter(pk__in=ids)}


def bind(account):
    account.demo_rules = read_rules(account)
    return account.demo_rules


def rule_for(account, symbol):
    def read(key):
        return account.get(key) if isinstance(account, dict) else getattr(account, key, None)
    if read("account_type") == "DEMO" and read("currency") == "USD":
        return (read("demo_rules") or {}).get(symbol, {})
    return {}


def effective(spec, rule):
    if not rule.get("mode"):
        return spec
    return replace(spec, min_lot=float(rule["minimum"]), max_lot=float(rule["maximum"]),
                   lot_step=float(rule["step"]), contract_size=float(rule["contract"]),
                   max_leverage=int(rule["leverage"]))


def session_open(rule, now=None):
    now = (now or timezone.now()).astimezone(utc.utc)
    minute = now.hour * 60 + now.minute
    return str(now.weekday()) in rule["days"] and rule["start"] <= minute < rule["end"]


def check(account, symbol, qty, client=None):
    """Run inside the account lock, before any position or pending write."""
    if not demo(account):
        return None
    rules = bind(account)
    rule = rules.get(symbol, {})
    if client is not None and rule_for(client, symbol).get("revision") != rule.get("revision"):
        return "demo_refresh", "La configuración cambió. Recarga Charts antes de operar."
    if not rule.get("mode"):
        return None
    try:
        validate_rule(account, symbol, {k:v for k,v in rule.items() if k != "revision"})
    except ValidationError:
        return "demo_refresh", "Los límites de esta DEMO cambiaron. Contacta con soporte."
    if rule["mode"] != "trade":
        return "demo_close_only", "No se permiten nuevas órdenes en este instrumento."
    from market_data.contracts import OrderPolicy
    from market_data.sessions.service import evaluate_market_session_for_symbol
    if (not session_open(rule) or
            evaluate_market_session_for_symbol(symbol).order_policy != OrderPolicy.OPEN_NORMAL):
        return "demo_closed", "Fuera del horario de apertura de esta DEMO."
    q = D(str(qty))
    if (not q.is_finite() or not D(rule["minimum"]) <= q <= D(rule["maximum"])
            or q % D(rule["step"]) or
            (account.max_lot_size_snapshot is not None and q > account.max_lot_size_snapshot)):
        return "demo_volume", "Comprueba el mínimo, el máximo y el paso de lotes de esta DEMO."
    return None


@dataclass(frozen=True)
class DemoTerms:
    symbol: str
    contract_size: str
    effective_leverage: int
    version: str = "demo-contract-v1"

    def snapshot(self):
        return asdict(self)


def frozen(account, symbol):
    rule = rule_for(account, symbol)
    if rule.get("mode") == "trade":
        base = get_spec(symbol)
        lev = int(account["leverage"] if isinstance(account, dict) else account.leverage)
        cap = min(int(rule["leverage"]), lev, base.max_leverage)
        size = D(rule["contract"])
        if size == D(str(base.contract_size)) and cap == min(lev, base.max_leverage):
            return None  # Lot or schedule changes must not split an existing net position.
        return DemoTerms(symbol, format(size.normalize(), "f"), cap)
    return None


def validate_rule(account, symbol, rule):
    if not demo(account) or symbol not in DEMO_SYMBOLS:
        raise ValidationError("Solo se admiten instrumentos registrados y cuentas DEMO en USD.")
    if rule is None:
        return
    spec = get_spec(symbol)
    if symbol not in eligible(account):
        raise ValidationError("No hay permiso de producto o fuente habilitada para este símbolo.")
    minimum, maximum, step, contract = (D(rule[k]) for k in ("minimum","maximum","step","contract"))
    if (not D(str(spec.min_lot)) <= minimum <= maximum <= D(str(spec.max_lot))
            or step <= 0 or step % D(str(spec.lot_step)) or minimum % step or maximum % step):
        raise ValidationError("Respeta el rango del motor y los múltiplos del paso de lote.")
    if account.max_lot_size_snapshot is not None and maximum > account.max_lot_size_snapshot:
        raise ValidationError("El máximo supera el límite de esta cuenta.")
    if not 1 <= rule["leverage"] <= min(account.leverage, spec.max_leverage):
        raise ValidationError("El apalancamiento supera el límite del instrumento o de la cuenta.")
    if not 0 < contract <= D(str(spec.contract_size)):
        raise ValidationError("El contrato debe ser positivo y no exceder el contrato del motor.")
    if (rule["mode"] not in ("trade", "close", "hide") or not rule["days"]
            or set(rule["days"]) - set("0123456") or not 0 <= rule["start"] < rule["end"] <= 1440):
        raise ValidationError("Revisa el estado, los días y la franja horaria en UTC.")


@transaction.atomic
def publish(actor, account_id, symbol, rule, reason, previous, restore=None):
    if not (actor.is_active and actor.is_staff and actor.is_superuser):
        raise PermissionDenied
    account = (TradingAccount.objects.select_for_update()
               .filter(pk=account_id, account_type="DEMO", currency="USD").first())
    if account is None:
        raise ValidationError("Selecciona una cuenta DEMO en USD.")
    current = Revision.objects.filter(account=account, symbol=symbol).order_by("-pk").first()
    if (current.pk if current else 0) != previous:
        raise ValidationError("La versión cambió. Vuelve a revisar los valores.")
    if restore is not None:
        row = Revision.objects.filter(account=account, symbol=symbol, pk=restore).first()
        if not row or row.rules != rule:
            raise ValidationError("Esa versión no corresponde a esta cuenta e instrumento.")
    validate_rule(account, symbol, rule)
    if not reason.strip() or len(reason) > 240 or rule == (current.rules if current else None):
        raise ValidationError("Se requiere un cambio y un motivo.")
    if PendingOrder.objects.filter(account=account, symbol=symbol, status=PendingOrder.PENDING).exists():
        raise ValidationError("Hay órdenes pendientes. No se alteró ninguna. Espera su resolución.")
    if Position.objects.filter(account=account, symbol=symbol).exists():
        if rule and rule["mode"] == "hide":
            raise ValidationError("Con posiciones abiertas usa solo cierre para mantenerlas visibles.")
        def economics(rules):
            spec = effective(get_spec(symbol), rules or {})
            return spec.contract_size, min(account.leverage, spec.max_leverage)
        if economics(current.rules if current else None) != economics(rule):
            raise ValidationError("Para cambiar contrato o apalancamiento espera al cierre de la posición.")
    if rule and rule["mode"] == "hide":
        hidden = {s for s, r in read_rules(account).items() if r.get("mode") == "hide"}
        if not eligible(account) - hidden - {symbol}:
            raise ValidationError("La cuenta debe conservar al menos un instrumento visible.")
    return Revision.objects.create(account=account, actor=actor, symbol=symbol, rules=rule,
                                   reason=reason.strip(), restored_from=restore)


def visible_symbols(account, available):
    if not demo(account):
        return available
    result = set(available)
    permitted = account.allowed_symbols_snapshot
    if permitted is not None:
        result.intersection_update(permitted)
    result.difference_update(s for s,r in account.demo_rules.items() if r.get("mode") == "hide")
    return result


def frontend(account, symbols, crypto):
    result = {s: {"min":0.01,"step":0.01,"dec":2} for s in symbols if crypto.opening_terms(account,s)}
    if demo(account):
        for s in symbols:
            spec = crypto.order_spec(account, s)
            rule = rule_for(account, s)
            result[s] = dict(min=spec.min_lot, max=spec.max_lot, step=spec.lot_step,
                             dec=max(0,-D(str(spec.lot_step)).normalize().as_tuple().exponent),
                             leverage=min(account.leverage,spec.max_leverage),
                             demo=True, mode=rule.get("mode","trade"), revision=rule.get("revision"))
    return result


def stale(account, symbol, data):
    if account.get("account_type") != "DEMO":
        return False
    return rule_for(account, symbol).get("revision") != data.get("demo_revision")



def snapshot(account, symbol):
    terms = frozen(account, symbol)
    return terms.snapshot() if terms else None
