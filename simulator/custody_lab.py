"""Offline three-way comparison. All references must be synthetic.
Do not use this module as a payment authorizer or a source of customer balances.
"""
import csv
import hashlib
import io
import json
import re
from datetime import datetime, timedelta, timezone as tz
from decimal import Decimal as D

from django.db import transaction
from django.utils import timezone

from .custody_lab_models import ASSETS, ENTITIES, CustodyEvent, CustodyPolicy, CustodyTrial

NETWORK = {"USD": "BANK", "EUR": "BANK", "USDT": "TRC20"}
HEADER = ("ref", "cliente", "cartera", "trading", "resultado", "pamm", "ib", "pendiente", "retenido")
PROOF = ("entidad", "activo", "red", "cuenta", "corte_utc", "referencia", "saldo")
DEFAULT = dict(version=0, provider="pending", title="pending", separation="pending",
               evidence="pending", jurisdiction="", max_age=60)
REASONS = (("proof", "Verificar evidencia"), ("books", "Revisar los libros"),
           ("funding", "Revisar cobertura"), ("ok", "Cuadre comprobado"))
ZERO = D("0")


class Invalid(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise Invalid(message)


def money(text, asset, signed=False):
    places = 6 if asset == "USDT" else 2
    pattern = (r"-?" if signed else "") + r"[0-9]{1,12}(?:\.[0-9]{1," + str(places) + "})?"
    require(isinstance(text, str) and re.fullmatch(pattern, text), "Importe o precisión inválidos.")
    return D(text)


def rows(raw, header):
    require(0 < len(raw) <= 16000, "Revisa el tamaño del CSV.")
    try:
        data = list(csv.reader(io.StringIO(raw.strip()), strict=True))
    except csv.Error as exc:
        raise Invalid("CSV incorrecto.") from exc
    require(2 <= len(data) <= 101 and tuple(data[0]) == header, "Revisa la cabecera y las filas del CSV.")
    for row in data[1:]:
        require(len(row) == len(header), "Faltan o sobran columnas.")
        yield row


def config(entity, asset, lock=False):
    require(entity in dict(ENTITIES) and asset in NETWORK, "Entidad o activo inválido.")
    qs = CustodyPolicy.objects.filter(entity=entity, asset=asset)
    if lock:
        qs = qs.select_for_update()
    value = qs.order_by("-version").values(*DEFAULT, "account").first()
    return value or dict(DEFAULT, account=f"SIM-{entity}-{asset}-01")


def example(entity, asset, account, cutoff, scenario="short"):
    def csv_text(header, values):
        return ",".join(header)+"\n"+",".join(values)
    sample = csv_text(HEADER, ("SIM-0001","SIM-01","10","5","0","0","0","5","0"))
    if scenario == "profit":
        sample = sample.replace(",5,0,0,0,5,", ",5,4,0,0,5,")
    amount = "18" if scenario == "short" else "20"
    proof = csv_text(PROOF, (entity,asset,NETWORK[asset],account,cutoff.strftime("%Y-%m-%dT%H:%MZ"),
                             "SIM-EXT-01",amount))
    return dict(cutoff=cutoff.strftime("%Y-%m-%dT%H:%M"), positions=sample, book=amount,
                own="0", external="" if scenario=="missing" else proof)


def evaluate(entity, asset, policy, cutoff, positions, book, own, external, now):
    require(entity in dict(ENTITIES) and asset in NETWORK, "Ámbito no válido.")
    require(now-timedelta(days=31) <= cutoff <= now, "Usa un corte UTC de los últimos 31 días.")
    seen, clients = set(), []
    total = held = waiting = ZERO
    for ref, client, *fields in rows(positions, HEADER):
        require(re.fullmatch(r"SIM-[0-9]{4}", ref) and re.fullmatch(r"SIM-[0-9]{2}", client),
                "Usa exclusivamente referencias SIM-0001 y clientes SIM-01 de ensayo.")
        require(ref not in seen and client not in seen, "Cliente o referencia duplicada.")
        seen.update((ref, client))
        wallet, trading, pnl, pamm, ib, pending, unknown = [
            money(v, asset, i == 2) for i, v in enumerate(fields)]
        require(trading+pnl >= 0, "Revisa el resultado negativo de trading antes del corte.")
        debt = wallet+trading+pnl+pamm+ib+pending
        total += debt
        held += unknown
        waiting += pending
        clients.append({"client":client,"debt":str(debt),"pending":str(pending)})
    # Own funds are reported separately and never bridge a client shortfall.
    ledger = money(book, asset)
    company = money(own, asset)
    needed = total + held
    age, actual = None, None
    if external.strip():
        evidence = list(rows(external, PROOF))
        require(len(evidence)==1, "Usa un único saldo consolidado por cuenta y corte.")
        ent, unit, net, account, date, source, value = evidence[0]
        require((ent,unit,net,account)==(entity,asset,NETWORK[asset],policy["account"]),
                "El extracto no corresponde a esta entidad, cuenta, activo y red.")
        require(re.fullmatch(r"SIM-EXT-[0-9]{2,8}", source), "Referencia de extracto inválida.")
        try:
            stamp = datetime.strptime(date, "%Y-%m-%dT%H:%MZ").replace(tzinfo=tz.utc)
        except ValueError as exc:
            raise Invalid("Fecha del extracto inválida.") from exc
        require(stamp == cutoff, "Los tres saldos deben tener el mismo corte UTC.")
        age = int((now-stamp).total_seconds()//60)
        actual = money(value, asset)
    delta = ledger-needed
    gap = None if actual is None else actual-needed
    stale = age is not None and age >= policy["max_age"]
    if delta < 0 or (gap is not None and gap < 0 and not stale):
        status = "short"
    elif actual is None:
        status = "missing"
    elif stale:
        status = "stale"
    elif ledger != actual:
        status = "different"
    elif delta > 0:
        status = "extra"
    elif held or not needed:
        status = "review"
    else:
        status = "balanced"
    return dict(status=status, clients=clients, debt=str(total), held=str(held), needed=str(needed),
                pending=str(waiting), book=str(ledger), own=str(company), internal_diff=str(delta),
                actual=str(actual) if actual is not None else None, age=age, stale=stale,
                external_diff=str(gap) if gap is not None else None)


@transaction.atomic
def configure(actor, token, entity, asset, version, **settings):
    current = config(entity, asset, lock=True)
    require(current["version"]==version, "Configuración desactualizada. Recarga el centro.")
    require(re.fullmatch(f"SIM-{entity}-{asset}-[0-9]{{2}}", settings["account"]), "Usa la cuenta SIM indicada.")
    require(asset != "USDT" or settings["provider"] != "bank", "Para USDT usa una modalidad cripto.")
    require(asset == "USDT" or settings["provider"] != "self", "La custodia propia solo se estudia para cripto.")
    policy = CustodyPolicy(entity=entity, asset=asset, version=version+1, actor=actor, **settings)
    policy.full_clean(validate_constraints=False)
    policy.save(force_insert=True)
    CustodyEvent.objects.create(key=token,actor=actor,kind="policy",
        details={"entity":entity,"asset":asset,"revision":policy.version,"before":current,"after":settings})
    return policy


@transaction.atomic
def record(actor, token, entity, asset, version, cutoff, **values):
    policy = config(entity, asset, lock=True)
    require(policy["version"]==version, "La configuración cambió. Vuelve a cargar el ejemplo.")
    result = evaluate(entity,asset,policy,cutoff,now=timezone.now(),**values)
    source = dict(values, policy=policy, cutoff=cutoff.isoformat(), entity=entity, asset=asset)
    fingerprint = hashlib.sha256(json.dumps(source,sort_keys=True).encode()).hexdigest()
    trial = CustodyTrial.objects.create(id=token,actor=actor,entity=entity,asset=asset,revision=version,
        cutoff=cutoff,fingerprint=fingerprint,source=source,result=result,verdict=result["status"])
    CustodyEvent.objects.create(key=token,actor=actor,kind="cut",trial=trial.pk,
        details={"fingerprint":fingerprint,"result":trial.verdict})
    return trial


@transaction.atomic
def inspect(actor, token, trial_id, reason):
    trial = CustodyTrial.objects.select_for_update().get(pk=trial_id)
    require(trial.actor != actor, "La segunda revisión requiere otro superadministrador.")
    require(trial.review=="open", "Este corte ya se revisó.")
    require(reason in dict(REASONS), "Motivo inválido.")
    if reason=="ok":
        policy = config(trial.entity,trial.asset,lock=True)
        require(trial.revision == policy["version"], "La configuración cambió. Repite el corte.")
        require(trial.verdict=="balanced" and timezone.now()-trial.cutoff < timedelta(minutes=policy["max_age"]),
                "Solo se puede cerrar un ensayo cuadrado y vigente.")
    outcome = "closed" if reason=="ok" else "escalated"
    changed = CustodyTrial.objects.filter(pk=trial_id,review="open").update(review=outcome)
    require(changed==1, "Otra persona ya revisó este corte.")
    CustodyEvent.objects.create(key=token,actor=actor,trial=trial_id,kind=outcome,details={"reason":dict(REASONS)[reason]})
    trial.review=outcome
    return trial
