"""Isolated A/B allocation rehearsal. Only HybridRule and HybridTrial may be written."""
import re
from decimal import Decimal as D, localcontext

from django.db import IntegrityError, transaction

from market_data.symbol_specs import get_spec
from .demo_terms import DEMO_SYMBOLS
from .fix_admin import exercise
from .liquidity_engine import valuation
from .models import HybridRule, HybridTrial


class TrialError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise TrialError(message)


def check_scope(scope, alias, symbol):
    require(scope in ("cuenta", "grupo", "general") and symbol in (*DEMO_SYMBOLS, "*"),
            "Elige una regla de laboratorio válida.")
    require(alias == "" if scope == "general" else re.fullmatch(r"SIM-[A-Z0-9_-]{1,20}", alias),
            "Usa un alias ficticio SIM-... para la cuenta o el grupo. En una regla general déjalo vacío.")


@transaction.atomic
def publish(*, author, scope, alias, symbol, percent, baseline, restore=None):
    check_scope(scope, alias, symbol)
    history = HybridRule.objects.filter(scope=scope, alias=alias, symbol=symbol)
    last = history.select_for_update().order_by("-revision").first()
    require(not last or last.pk <= baseline, "Esta regla cambió. Recarga el laboratorio.")
    version = last.revision if last else 0
    if restore is not None:
        require(last and last.pk == restore, "Solo se puede revertir la última versión.")
        previous = history.filter(revision=version - 1).first()
        percent = previous.percent if previous else None
    require(percent is None or (type(percent) is int and 0 <= percent <= 100), "Porcentaje inválido.")
    require(not last or last.percent != percent, "Esa regla ya está vigente.")
    try:
        with transaction.atomic():
            return HybridRule.objects.create(scope=scope, alias=alias, symbol=symbol,
                percent=percent, author=author, revision=version + 1,
                restored_from=version - 1 if restore is not None else None)
    except IntegrityError as exc:
        raise TrialError("Publicación simultánea. Recarga las reglas.") from exc


def match(account, group, symbol):
    check_scope("cuenta", account, symbol)
    check_scope("grupo", group, symbol)
    require(symbol in DEMO_SYMBOLS, "Selecciona un instrumento DEMO.")
    priorities = [(s, a, sym) for s, a in (("cuenta", account), ("grupo", group), ("general", ""))
                  for sym in (symbol, "*")]
    candidates = HybridRule.objects.filter(alias__in=(account, group, ""), symbol__in=(symbol, "*"))
    current = {}
    for item in candidates.order_by("-revision"):
        current.setdefault((item.scope, item.alias, item.symbol), item)
    for key in priorities:
        if key in current and current[key].percent is not None:
            return current[key]
    return None


def check_lots(spec, lots):
    low, high, step = (D(str(x)) for x in (spec.min_lot, spec.max_lot, spec.lot_step))
    require(low <= lots <= high and not (lots - low) % step,
            f"Cada tramo debe respetar el mínimo {low}, el máximo {high} y el paso {step}.")


def split(symbol, lots, percent):
    require(symbol in DEMO_SYMBOLS and type(percent) is int and 0 <= percent <= 100,
            "Instrumento o reparto inválido.")
    spec = get_spec(symbol)
    check_lots(spec, lots)
    external = lots * D(percent) / 100
    internal = lots - external
    for leg in (external, internal):
        if leg:
            check_lots(spec, leg)
    return external, internal


def usd(amount):
    return format(D(amount).quantize(D("0.00000001")), "f")


def leg(data, lots, side, price, scenario, partial=None):
    # exercise() uses the existing FIX loopback. It has no transport or customer account.
    report = exercise(dict(symbol=data["symbol"], qty=lots, price=price, side=side, scenario=scenario,
                           contract=None, rate=data["rate"], filled=partial, configured=data["configured"]))
    return {key: str(value) if isinstance(value, D) else value
            for key, value in report.items() if key != "trace"}


def reconcile(result, statement):
    """Compare allocated lots and the simulated books with a separate FIX statement."""
    a, b, total, filled, pending = (D(result[k]) for k in ("a", "b", "qty", "filled", "pending"))
    require(a + b == total and filled + pending == a and min(a,b,filled,pending) >= 0,
            "El volumen no cuadra.")
    if not result["confirmed"]:
        return False
    require(D(statement["opening"]) == filled == D(statement["closing"])
            and D(statement["cost"]) == D(result["cost"])
            and D(statement["venue_net"]) == D(result["venue_net"])
            and D(result["client"]) + D(result["broker"]) == D(result["venue_net"]),
            "El extracto ficticio presenta diferencias.")
    return True


def simulate(data, percent):
    with localcontext() as ctx:
        ctx.prec = 48
        symbol, qty, side = data["symbol"], data["qty"], data["side"]
        price, close, scenario = data["price"], data["close_price"], data["scenario"]
        require(side in ("BUY", "SELL") and price > 0 and close > 0, "Precios o sentido inválidos.")
        a, b = split(symbol, qty, percent)
        q = valuation(symbol, qty, close, rehearsal_rate=data["rate"])
        require(q.contract > 0, "Contrato inválido.")
        require(not data["filled"] or scenario == "partial", "Elimina la cantidad parcial.")
        if scenario == "partial":
            partial = data["filled"]
            require(partial and 0 < partial < a, "El parcial debe ser inferior al tramo A.")
            check_lots(get_spec(symbol), partial)
        require(a or scenario == "full", "El Libro B al 100 % no solicita informes FIX. Usa ejecución completa.")
        direction = 1 if side == "BUY" else -1
        opposite = "SELL" if side == "BUY" else "BUY"
        ratio = q.notional_usd / close / qty
        pl = (close - price) * ratio * direction
        entry = leg(data, a, side, price, "recover" if scenario == "late" else scenario,
                    data["filled"]) if a else None
        result = dict(symbol=symbol, percent=percent, qty=str(qty), a=str(a), b=str(b),
                      contract=str(q.contract), confirmed=False, filled="0", pending=str(a),
                      opening=entry, closing=None, cost=None, broker=None, client=None,
                      venue_net=None, residual=str(qty), status="Sin confirmar")
        if entry and not entry["confirmed"]:
            return result
        filled = D(entry["filled"]) if entry else D(0)
        exit_report = leg(data, filled, opposite, close, "full") if filled else None
        if exit_report:
            require(exit_report["confirmed"] and D(exit_report["contract"]) == q.contract == D(entry["contract"])
                    and exit_report["order_id"] != entry["order_id"] and D(entry["price"]) == price
                    and D(exit_report["price"]) == close, "El cierre no coincide con la apertura.")
        costs = sum((D(r["cost"]) for r in (entry, exit_report) if r), D(0))
        # No automatic transfer of rejected or cancelled volume to B. Only matched legs settle.
        client = D(usd(pl * (filled + b)))
        net = D(usd(pl * filled - costs))
        result.update(confirmed=True, closing=exit_report, filled=str(filled),
                      pending=str(a-filled), residual=str(qty-filled),
                      cost=usd(costs), client=usd(client), broker=usd(net-client), venue_net=usd(net),
                      status=entry["status"] if entry else "Solo B")
        statement = dict(opening=entry["filled"] if entry else "0",
                         closing=exit_report["filled"] if exit_report else "0",
                         cost=usd(costs), venue_net=usd(0))
        if exit_report:
            statement["venue_net"] = usd((D(exit_report["price"])-D(entry["price"])) *
                                         direction * D(statement["closing"]) * ratio - costs)
        result["statement"] = statement
        reconcile(result, statement)
        if scenario == "late":
            # Lab fixture: the exchange received the transaction but its report is delayed.
            # Persist the original identifiers and receipt. A later lookup never submits again.
            return dict(symbol=symbol, percent=percent, qty=str(qty), a=str(a), b=str(b),
                        confirmed=False, filled="0", pending=str(a), residual=str(qty),
                        status="Informe tardío", order_id=entry["order_id"], delayed=result)
        return result


def serial(data):
    return {k: format(v, "f") if isinstance(v, D) else v for k, v in data.items()}


@transaction.atomic
def rehearse(author, token, data, baseline):
    original = serial(data)
    trial, created = HybridTrial.objects.get_or_create(
        token=token, defaults=dict(request_data=original, author=author, result={}))
    require(trial.author == author and trial.request_data == original, "Identificador ya utilizado.")
    if created:
        rule = match(data["account"], data["group"], data["symbol"])
        require(not HybridRule.objects.filter(pk__gt=baseline).exists(),
                "Las reglas cambiaron. Vuelve a cargar el laboratorio.")
        trial.rule_id_snapshot = rule.pk if rule else None
        trial.result = simulate(data, rule.percent if rule else 0)
        trial.save(update_fields=("result", "rule_id_snapshot"))
    return trial


@transaction.atomic
def recover(author, token):
    trial = HybridTrial.objects.select_for_update().filter(token=token, author=author).first()
    require(trial and trial.result.get("delayed"), "Sin informe disponible. No se reenvió la orden.")
    if not trial.resolution:
        receipt = trial.result["delayed"]
        require(receipt["opening"]["order_id"] == trial.result["order_id"]
                and reconcile(receipt, receipt["statement"]), "El informe no coincide.")
        trial.resolution = receipt
        trial.save(update_fields=["resolution"])
    return trial
