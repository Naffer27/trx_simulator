"""Advisory matches between distinct profiles. Never decide or initiate payments."""
import logging
import os
import re
import secrets
from collections import defaultdict, deque
from datetime import timedelta
from itertools import combinations

from django.core import signing
from django.db import transaction
from django.db.models import Count, Min, Q
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .fraud_models import FraudBrowser, FraudCase, FraudEvent, FraudPolicy, FraudRun

log = logging.getLogger(__name__)
State = FraudCase.State
DONE = (State.CLEAR, State.REFERRED)
LABELS = {"destination": "Mismo destino de retiro y red", "browser": "Navegador compartido",
          "rapid": "Retiro solicitado tras depósito", "frequent": "Alta frecuencia de movimientos"}
SCENARIOS = {"single": "Un titular con varias cuentas", "shared": "Navegador compartido",
             "destination": "Mismo destino de retiro", "combined": "Destino, navegador y retiros rápidos",
             "separate": "Misma dirección en redes diferentes"}
ACTIONS = {"new": "Abrir caso", "update": "Actualizar señales", "review": "Tomar caso",
           "escalated": "Escalar", "clear": "Descartar", "referred": "Derivar a cumplimiento",
           "reopen": "Reabrir", "take": "Reasignarme el caso"}
REASONS = {"detected": "Detección del monitor", "sample": "Ejemplo de ensayo",
           "new_activity": "Actividad posterior", "analysis": "Inicio de revisión",
           "shared": "Uso compartido legítimo", "insufficient": "Indicios insuficientes",
           "check": "Requiere segunda revisión", "refer": "Revisión de cumplimiento necesaria",
           "handoff": "Cambio de responsable", "correction": "Revisión de la decisión"}
COOKIE = "__Host-mb-observation"
TTL = 30 * 86400


def pilot():
    # No wildcard or implicit enrolment. The limit bounds the pairwise workload.
    raw = os.getenv("MB_FRAUD_REVIEW_IDS", "")
    if not raw:
        return set()
    parts = raw.split(",")
    if len(parts) > 100 or any(not re.fullmatch(r"[1-9][0-9]{0,17}", s) for s in parts):
        raise ValueError("Lista de observación inválida")
    return {int(s) for s in parts}


def tag(kind, value):
    return salted_hmac("mb30." + kind, value, algorithm="sha256").hexdigest()


def browser_observation(request, response):
    """An optional first-party, expiring random marker. Never read IP, UA or hardware."""
    from .two_factor import totp_session_verified
    if (os.getenv("MB_FRAUD_BROWSER") != "1" or request.method != "GET"
            or request.path != "/home/" or response.status_code != 200 or not request.is_secure()):
        return
    user = request.user
    if (not user.is_authenticated or user.is_staff or not user.is_active
            or user.pk not in pilot() or not totp_session_verified(request)):
        return
    raw = request.COOKIES.get(COOKIE, "")
    try:
        value = signing.loads(raw, salt=COOKIE, max_age=TTL)
    except signing.BadSignature:
        value = None
    now = timezone.now()
    if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not isinstance(value.get("end"), int) or not (
            now.timestamp() < value["end"] <= now.timestamp() + TTL):
        value = {"id": secrets.token_hex(24), "end": int(now.timestamp()) + TTL}
        raw = signing.dumps(value, salt=COOKIE)
        response.set_cookie(COOKIE, raw, max_age=TTL, secure=True, httponly=True, samesite="Lax", path="/")
    expires = now + timedelta(seconds=value["end"] - now.timestamp())
    FraudBrowser.objects.get_or_create(profile=user.pk, tag=tag("browser", value["id"]),
                                       defaults={"expires": expires})


def policy(scope):
    return (FraudPolicy.objects.filter(scope=scope).order_by("-version").first()
            or FraudPolicy(scope=scope, version=0))


@transaction.atomic
def configure(scope, version, minutes, movements, high, actor):
    if scope not in ("sample", "pilot") or not (
            1 <= minutes <= 1440 and 2 <= movements <= 100 and 2 <= high <= 4):
        raise ValueError
    FraudRun.objects.get_or_create(scope=scope)
    FraudRun.objects.select_for_update().get(scope=scope)
    if policy(scope).version != version:
        raise ValueError
    return FraudPolicy.objects.create(scope=scope, version=version+1, minutes=minutes,
                                      movements=movements, high=high, actor=actor)


def source(ids, now):
    # Read only the explicit pilot cohort. Use posted debits for flows, actual requests for destinations.
    from .models import WalletTransaction as Tx, WithdrawalRequest
    day = now - timedelta(days=1)
    start = now - timedelta(days=30)
    rows = Tx.objects.filter(wallet__user_id__in=ids, created_at__range=(day-timedelta(days=1), now),
                             tx_type__in=[Tx.TX_DEPOSIT, Tx.TX_WITHDRAW]).order_by("wallet_id", "created_at", "pk")
    events = rows.values_list("wallet__user_id", "wallet_id", "tx_type", "created_at").iterator()
    withdrawals = WithdrawalRequest.objects.filter(user_id__in=ids, created_at__range=(start, now))
    destinations = []
    for uid, route, address, when in withdrawals.values_list("user_id","crypto_currency","wallet_address","created_at").iterator():
        route, address = route.lower().strip(), address.strip()
        if route and address:
            if route in {"eth", "bnbbsc", "usdterc20"}:
                address = address.lower()
            destinations.append((uid, tag("destination", route + "|" + address), when))
    devices = []
    if os.getenv("MB_FRAUD_BROWSER") == "1":
        devices = [(uid, key, expiry - timedelta(seconds=TTL))
                   for uid, key, expiry in FraudBrowser.objects.filter(
                       profile__in=ids, expires__gt=now).values_list("profile", "tag", "expires")]
    return destinations, devices, events


def example(name, now):
    if name not in SCENARIOS:
        raise ValueError
    a, b = "A-" + name, "B-" + name
    t = now - timedelta(minutes=10)
    dst = [(a, "red1:x", t), (b, "red1:x", t)] if name in ("combined", "destination") else []
    dev = [(a, "browser-a", t), (b, "browser-a", t)] if name in ("combined", "shared") else []
    events = []
    if name == "single":
        dev = [(a, "browser-a", t)] * 2
        dst = [(a, "red1:x", t)] * 2
    if name == "separate":
        dst = [(a, "red1:x", t), (b, "red2:x", t)]
    if name == "combined":
        for uid in (a,b):
            events.extend([(uid, uid, "DEPOSIT", t-timedelta(minutes=15)), (uid, uid, "WITHDRAW", t)])
    return dst, dev, events


def detect(destinations, devices, events, now, rules=None):
    """Merge evidence per pair. A shared browser alone is low priority."""
    rules = rules or FraudPolicy()
    activity = defaultdict(dict)
    last_deposit, window = {}, defaultdict(lambda: deque(maxlen=rules.movements))
    for user, wallet, kind, when in events:
        if when > now or kind not in ("DEPOSIT", "WITHDRAW"):
            continue
        if kind == "DEPOSIT":
            last_deposit[wallet] = when
        if when < now - timedelta(days=1):
            continue
        if kind == "WITHDRAW" and wallet in last_deposit and when - last_deposit[wallet] <= timedelta(minutes=rules.minutes):
            activity[user]["rapid"] = when
        q = window[wallet]
        q.append(when)
        if len(q) >= rules.movements:
            activity[user]["frequent"] = when
    matches = defaultdict(dict)
    for group, rows in (("destination", destinations), ("browser", devices)):
        members = defaultdict(dict)
        for user, key, when in rows:
            if key and now-timedelta(days=30) <= when <= now:
                users = members[key]
                users[user] = max(when, users.get(user, when))
        for users in members.values():
            for pair in combinations(sorted(users), 2):
                seen = max(users[x] for x in pair)
                entry = matches[pair]
                entry[group] = max(seen, entry.get(group, seen))
    for pair, reasons in sorted(matches.items()):
        for user in pair:
            for k, v in activity[user].items():
                reasons[k] = max(v, reasons.get(k, v))
        points = len(reasons) + int("destination" in reasons)
        score = 3 if points >= rules.high else min(2, points)
        yield pair, sorted(reasons), score, max(reasons.values())


def record(case, action, reason, actor=None, version=None):
    FraudEvent.objects.create(case_id=case.pk, actor=actor, revision=case.revision, action=action, reason=reason,
                              evidence={"policy":version, "signals":case.signals, "priority":case.priority, "state":case.state})


@transaction.atomic
def scan(scope="pilot", *, scenario=None, actor=None, persist=False):
    if scope == "pilot" and scenario is None:
        ids = pilot()
        if not ids:
            if persist:
                FraudBrowser.objects.filter(expires__lte=timezone.now()).delete()
            return [], 0
    elif scope != "sample" or scenario not in SCENARIOS:
        raise ValueError
    if persist:
        FraudRun.objects.get_or_create(scope=scope)
        run = FraudRun.objects.select_for_update().get(scope=scope)
    now = timezone.now()
    if scope == "pilot":
        if persist:
            FraudBrowser.objects.filter(expires__lte=now).delete()
        data = source(ids, now)
    else:
        data = example(scenario, now)
    rules = policy(scope)
    hits = list(detect(*data, now, rules))
    changed = 0
    results = []
    for pair, signals, priority, latest in hits:
        if not persist:
            results.append(None)
            continue
        signature = tag("pair", "|".join(map(str,pair)))
        if scope == "sample":
            signature = tag("sample", f"{rules.version}/{signature}")
        case, created = FraudCase.objects.select_for_update().get_or_create(
            scope=scope, pair=signature, defaults=dict(profiles=list(pair), signals=signals,
                                                    priority=priority, latest=latest))
        results.append(case)
        if created:
            record(case, "new", "sample" if scope == "sample" else "detected", actor, rules.version)
        elif scope == "pilot" and (latest > case.latest or set(signals) - set(case.signals)):
            # Loss of a time-limited indicator alone must not revive a completed investigation.
            reopen = case.state in DONE
            if reopen:
                case.state, case.reviewer = State.NEW, None
            case.latest = max(latest, case.latest)
            case.signals, case.priority = signals, priority
            case.revision += 1
            case.save()
            record(case, "reopen" if reopen else "update", "new_activity", version=rules.version)
        else:
            continue
        changed += 1
    if persist:
        run.checked, run.matches = now, len(hits)
        run.save()
    return results, changed


def choices(case, actor):
    if case.state == State.NEW:
        return {"review": ("analysis",)}
    if case.state in DONE:
        return {"reopen": ("correction",)}
    if case.reviewer != actor:
        return {"take": ("handoff",)}
    moves = {"clear": ("shared","insufficient")}
    if case.state == State.REVIEW:
        moves["escalated"] = ("check",)
    else:
        moves["referred"] = ("refer",)
    return moves


@transaction.atomic
def review(key, revision, actor, action, reason):
    case = FraudCase.objects.select_for_update().get(pk=key)
    if case.revision != revision or reason not in choices(case, actor).get(action, ()):
        raise ValueError
    case.reviewer = actor
    if action != "take":
        case.state = State.REVIEW if action == "reopen" else action
    case.revision += 1
    case.save()
    record(case, action, reason, actor)
    return case


def overview(scope):
    rows = FraudCase.objects.filter(scope=scope)
    pending = ~Q(state__in=DONE)
    data = rows.aggregate(total=Count("id"), pending=Count("id", filter=pending),
                          high=Count("id",filter=pending & Q(priority=3)),
                          cleared=Count("id",filter=Q(state=State.CLEAR)),
                          referred=Count("id",filter=Q(state=State.REFERRED)),
                          escalated=Count("id",filter=Q(state=State.ESCALATED)),
                          oldest=Min("created", filter=pending))
    data["run"] = FraudRun.objects.filter(scope=scope).first()
    return data
