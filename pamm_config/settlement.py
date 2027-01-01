"""PAMM A-only. A disconnected trust store is intentional. No network or wallet writes."""
import hashlib
import json
import re
from datetime import timedelta, timezone as utc
from decimal import Decimal as D, InvalidOperation

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from . import real_accounting
from .models import FundPlan, RealPammClose, CloseProof

# No environment toggle, HTTP ingestion or production keys. Future onboarding
# must bind three independently administered keys to a specific fund/version.
_TRUST = {}
ROLES = ("statement", "operations", "reviewer")
TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}")
AMOUNTS = ("gross_cents", "fee_cents", "broker_cents", "manager_cents", "net_cents")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def fingerprint(data):
    return hashlib.sha256(canonical(data)).hexdigest()


def parse_instruments(text):
    rows = {}
    for line in text.strip().splitlines():
        parts = line.upper().split()
        require(len(parts) == 5 and re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,23}", parts[0]),
                "Usa una línea por símbolo, contrato, mínimo, máximo y paso.")
        symbol, *numbers = parts
        require(all(re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,8})?", x) for x in numbers),
                "Usa valores positivos con hasta ocho decimales.")
        size, low, high, step = map(D, numbers)
        require(symbol not in rows and 0 < low <= high and size > 0 and step > 0
                and low % step == high % step == 0, "Revisa símbolo, contrato, límites y paso.")
        rows[symbol] = dict(zip(("contract", "min", "max", "step"), numbers))
    require(0 < len(rows) <= 100, "Indica entre 1 y 100 instrumentos distintos.")
    return rows


def limits(plan, symbol, units):
    require(plan.book == "A" and plan.currency == "USD" and plan.master and plan.fund
            and symbol in plan.instruments, "Fondo o instrumento sin configurar.")
    item = plan.instruments[symbol]
    size, low, high, step = (D(item[k]) for k in ("contract", "min", "max", "step"))
    require(isinstance(units, D) and units.is_finite() and units > 0
            and units.as_tuple().exponent >= -8 and 0 < size and 0 < step
            and 0 < low <= units <= high and not units % step, "Cantidad fuera de los límites del fondo.")
    return size


def calendar(plan):
    return dict(first=plan.first_period, cut=plan.first_cut.astimezone(utc.utc).isoformat(),
                days=plan.interval_days)


def gaps(numbers, schedule=None, at=None):
    """Inclusive ranges. Never allocate space proportional to a supplied period number."""
    periods = sorted(set(numbers))
    if not schedule and not periods:
        return []
    start = schedule["first"] if schedule else periods[0]
    stop = periods[-1] if periods else start - 1
    if schedule:
        cut = parse_datetime(schedule["cut"])
        require(cut and timezone.is_aware(cut) and schedule["days"] in (1, 7)
                and start > 0 and (not periods or periods[0] >= start), "Calendario incompatible.")
        due = start + ((at or timezone.now()) - cut) // timedelta(days=schedule["days"])
        stop = max(stop, due)
    missing = []
    for n in periods:
        if n > start:
            missing.append((start, n - 1))
        start = n + 1
    if start <= stop:
        missing.append((start, stop))
    return missing


def verify_signature(document, signatures, keys):
    require(set(keys) == set(ROLES) == set(signatures) and len(set(keys.values())) == 3,
            "Faltan claves independientes de certificación.")
    for role in ROLES:
        try:
            Ed25519PublicKey.from_public_bytes(keys[role]).verify(
                bytes.fromhex(signatures[role]), canonical(document))
        except (InvalidSignature, ValueError, TypeError) as exc:
            raise ValueError("El extracto o sus firmas no son válidos.") from exc


def verify(plan, doc, signatures, keys, *, rehearsal=False):
    """Verify independent signed statements. Closed positions only, before cash flows."""
    verify_signature(doc, signatures, keys)
    require((doc["scope"], doc["book"], doc["currency"], doc["fund"], doc["master"], doc["revision"])
            == ("REHEARSAL" if rehearsal else "REAL", "A", "USD", plan.fund, plan.master, plan.revision)
            and plan.book == "A" and plan.currency == "USD" and type(doc["revision"]) is int
            and doc["configuration"] == fingerprint([calendar(plan), plan.instruments]),
            "El extracto no pertenece a esta ficha.")
    period = doc["period"]
    require(type(period) is int and 0 <= period - plan.first_period <= 100000, "Período no válido.")
    cutoff = plan.first_cut + timedelta(days=plan.interval_days * (period - plan.first_period))
    approved = parse_datetime(doc["approved_at"])
    require(parse_datetime(doc["cutoff"]) == cutoff and approved and timezone.is_aware(approved)
            and cutoff <= approved <= timezone.now(), "Hora de corte o aprobación incorrecta.")
    require(doc["complete"] is True and doc["flat"] is True and doc["approved"] is True,
            "Faltan confirmaciones, posiciones cerradas o aprobación.")
    for key in ("receipt", "close_id"):
        require(isinstance(doc[key], str) and TOKEN.fullmatch(doc[key]), "Referencia no válida.")
    require(all(type(doc[name]) is int and abs(doc[name]) < 2**63 for name in
                (*AMOUNTS, "opening", "closing", "available", "held")), "Se requieren centavos exactos.")
    require(0 <= doc["available"] <= doc["closing"] and doc["held"] >= 0
            and doc["available"] + doc["held"] == doc["closing"] and doc["opening"] >= 0,
            "El efectivo libre y las reservas no cuadran.")
    orders = doc["orders"]
    require(isinstance(orders, list) and len(orders) <= 10000 and
            (orders or (isinstance(doc["idle_reason"], str) and len(doc["idle_reason"].strip()) >= 8
                        and doc["fee_cents"] == doc["gross_cents"] == 0)),
            "Un corte sin operaciones requiere una justificación y resultado cero.")
    seen, external, position, change = set(), set(), {}, 0
    for order in orders:
        key, ref = order["id"], order["ref"]
        symbol = order["symbol"]
        require(TOKEN.fullmatch(key) and TOKEN.fullmatch(ref) and key not in seen and ref not in external
                and order["state"] == "filled" and order["side"] in ("buy", "sell")
                and order["account"] == plan.master and order["book"] == "A",
                "Orden repetida, ajena o sin resolver.")
        seen.add(key)
        external.add(ref)
        require(isinstance(order["units"], str) and re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,8})?", order["units"]),
                "Volumen no válido.")
        units = D(order["units"])
        require(limits(plan, symbol, units) == D(order["contract"]), "Contrato diferente al autorizado.")
        position[symbol] = position.get(symbol, D(0)) + (units if order["side"] == "buy" else -units)
        require(all(type(order[k]) is int for k in ("cash", "cost")) and order["cost"] >= 0,
                "Resultado o coste de ejecución incorrecto.")
        require(type(order.get("swap", 0)) is int, "Swap no válido.")
        change += order["cash"] - order["cost"] + order.get("swap", 0)
    funding = sum(lot["capital"] for join in doc.get("distribution", {}).get("joins", [])
                  for lot in join["lots"])
    require(not any(position.values()) and change == doc["closing"] - doc["opening"] - funding == doc["gross_cents"],
            "Las órdenes y el extracto no cuadran al centavo.")
    fields = dict(fund_id=plan.fund, period=period, approved_at=approved, book="A", scope="REAL",
                  status="APPROVED", currency="USD", reconciled=True, close_id=doc["close_id"],
                  receipt=doc["receipt"], **{k: doc[k] for k in AMOUNTS})
    real_accounting.validate(RealPammClose(**fields))
    return fields


def accept(document, signatures):
    """Internal handoff only. No adapter or production trust root is installed."""
    if not _TRUST:
        raise ValueError("Recepción real desconectada.")
    try:
        with transaction.atomic():
            # Always lock revisions in a consistent order, including corrections.
            FundPlan.objects.select_for_update().filter(fund=document["fund"]).order_by("pk").first()
            plan = FundPlan.objects.select_for_update().get(fund=document["fund"], revision=document["revision"])
            keys = _TRUST.get((plan.fund, plan.revision), {})
            fields = verify(plan, document, signatures, keys)
            digest = fingerprint(document)
            if CloseProof.objects.filter(digest=digest).exists():
                return False
            from .distribution import prepare, record
            prior = document.get("supersedes")
            close = None
            if prior:
                close = RealPammClose.objects.select_for_update().get(close_id=fields["close_id"],
                    fund_id=plan.fund, period=fields["period"])
                last = CloseProof.objects.filter(close=close).order_by("-version").first()
                require(last and last.plan_id == plan.pk and last.digest == prior and
                        fields["approved_at"] >= parse_datetime(last.evidence["document"]["approved_at"])
                        and isinstance(document.get("reason"), str) and len(document["reason"].strip()) >= 8
                        and not RealPammClose.objects.filter(receipt=fields["receipt"]).exists(),
                        "La rectificación debe justificar y enlazar la última versión.")
                version = last.version + 1
            body, members, refs, movement_rows = prepare(plan, document, close)
            if not prior:
                require(real_accounting._record_signed(source="pamm_real", **fields),
                        "Ya existe un cierre con esta referencia.")
                close = RealPammClose.objects.get(close_id=fields["close_id"])
                version = 1
            proof = CloseProof.objects.create(close=close, plan=plan, receipt=fields["receipt"], digest=digest,
                version=version, evidence={"document": document, "signatures": signatures},
                projection={"calendar": calendar(plan), "allocation": fingerprint(body), "members": len(members),
                            **{k: fields[k] for k in AMOUNTS}})
            record(proof, body, members, refs, movement_rows)
            return True
    except (FundPlan.DoesNotExist, RealPammClose.DoesNotExist, KeyError, TypeError, AttributeError, IntegrityError,
            InvalidOperation, OverflowError) as exc:
        raise ValueError("Cierre incompatible, duplicado o incompleto.") from exc
