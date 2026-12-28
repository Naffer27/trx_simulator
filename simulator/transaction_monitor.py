"""Read-only wallet observation. The only writes target AML records."""
from collections import deque
from datetime import timedelta
from decimal import Decimal
from django.db.models import Count, OuterRef, Subquery, Q
from django.utils import timezone

from .aml_models import (ComplianceAlert as Alert, DueDiligence, MonitorPolicy,
                         MonitorCycle, MonitorEvidence)
from .models import WalletTransaction as Tx

RULES = ("flow", "repeated", "volume", "split", "deviation")
DEFAULTS = dict(count=5, minutes=60, volume="0", pieces=3, multiplier=0, high_percent=100)
DAY = timedelta(days=1)
STAGES = {"wallet": "Cartera", "identity": "Declaraciones", "fraud": "Antifraude",
          "notices": "Domicilio", "screen": "Cotejo AML"}


def current():
    return MonitorPolicy.objects.filter(effective__isnull=False).order_by("-pk").first()


def policies(start):
    approved = MonitorPolicy.objects.filter(effective__isnull=False)
    old = approved.filter(effective__lte=start).order_by("-pk").first()
    return ([old] if old else []) + list(approved.filter(effective__gt=start).order_by("effective", "pk"))


def detect(rows, start, versions, risk, overrides=None):
    """Rows in time/id order for ONE wallet. Keep requested and credited volumes separate."""
    window, previous = deque(), deque()
    total, history = {}, {}
    by_kind, pieces, subtotal = {}, {}, {}
    last_threshold = None
    deposit = None
    version, index, params = 0, 0, DEFAULTS
    for pk, kind, when, amount in rows:
        while index < len(versions) and versions[index].effective <= when:
            active = versions[index]
            version, params = active.pk, active.parameters
            index += 1
        params = {**params, **(overrides or {})}
        while window and window[0][2] < when - DAY:
            item = window.popleft()
            total[item[1]] -= item[3]
            by_kind[item[1]].popleft()
            if last_threshold and item[3]<last_threshold:
                pieces[item[1]].popleft()
                subtotal[item[1]] -= item[3]
            history[item[1]] = history.get(item[1], 0) + item[3]
            previous.append(item)
        while previous and previous[0][2] < when - 8 * DAY:
            item = previous.popleft()
            history[item[1]] -= item[3]
        amount = abs(amount)
        window.append((pk, kind, when, amount))
        total[kind] = total.get(kind, 0) + amount
        by_kind.setdefault(kind,deque()).append(window[-1])
        if kind == Tx.TX_DEPOSIT:
            deposit = window[-1]
        threshold = Decimal(params["volume"])
        if risk == "high":
            threshold = max(Decimal("0.01"), (threshold * params["high_percent"] / 100).quantize(Decimal("0.01"))) if threshold else threshold
        if threshold != last_threshold:
            pieces, subtotal = {}, {}
            if threshold:
                for row in window:
                    if row[3] < threshold:
                        pieces.setdefault(row[1],deque()).append(row)
                        subtotal[row[1]] = subtotal.get(row[1],0)+row[3]
            last_threshold = threshold
        elif amount < threshold:
            pieces.setdefault(kind,deque()).append(window[-1])
            subtotal[kind] = subtotal.get(kind,0)+amount
        if when < start:
            continue

        def emit(rule, first, number, value, label):
            source = "tx:"+str(pk) if rule == "flow" else "day:"+str(timezone.localdate(when))
            if rule in ("volume", "split", "deviation"):
                source += ":" + kind
            info = {**params, "risk": risk, "threshold": str(threshold), "direction": label,
                    "previous": str(history.get(kind, 0)), "begin": first[2].isoformat()}
            return rule, source, dict(posting=pk, first=first[0], occurred=when, amount=value,
                                      number=number, version=version, parameters=info,
                                      priority=2 if risk=="high" or rule in ("split","deviation") else 1)
        if kind == Tx.TX_WITHDRAW and deposit and when-deposit[2] <= timedelta(minutes=params["minutes"]):
            yield emit("flow", deposit, 2, amount, kind)
        if len(window) >= params["count"]:
            yield emit("repeated", window[0], len(window), sum(total.values()), "gross")
        if threshold and total[kind] >= threshold:
            same = by_kind[kind]
            yield emit("volume", same[0], len(same), total[kind], kind)
            parts = pieces.get(kind,())
            if amount < threshold and len(parts) >= params["pieces"] and subtotal[kind] >= threshold:
                yield emit("split", parts[0], len(parts), subtotal[kind], kind)
            old = history.get(kind, 0)
            if params["multiplier"] and old and total[kind] * 7 >= old * params["multiplier"]:
                yield emit("deviation", same[0], len(same), total[kind], kind)


def postings(start, now, active, overrides):
    from itertools import groupby
    versions = policies(start)
    lookback = 8 if any(p.parameters["multiplier"] for p in versions) else 1
    rows = Tx.objects.filter(tx_type__in=(Tx.TX_DEPOSIT, Tx.TX_WITHDRAW),
                             created_at__range=(start-lookback*DAY, now)).order_by(
        "wallet_id","created_at","pk").values_list("wallet__user_id","wallet_id","pk","tx_type","created_at","amount")
    active_wallets = Tx.objects.filter(tx_type__in=(Tx.TX_DEPOSIT,Tx.TX_WITHDRAW),
                                        created_at__range=(start,now)).values("wallet_id")
    rows = rows.filter(wallet_id__in=active_wallets)
    for (uid, wallet), group in groupby(rows.iterator(chunk_size=500), key=lambda r:r[:2]):
        risk = DueDiligence.objects.filter(profile__user_id=uid, profile__status="approved").order_by(
            "-pk").values_list("state","risk").first()
        level = risk[1] if risk and risk[0]=="done" and risk[1] else "unknown"
        def events():
            for user, _, pk, kind, when, amount in group:
                if when >= start:
                    active.add(user)
                yield pk,kind,when,amount
        for rule, source, evidence in detect(events(), start, versions, level, overrides):
            yield uid, rule, source, evidence


def observe(uid, rule, source, evidence, now):
    alert, created = Alert.objects.select_for_update().get_or_create(user_id=uid, rule=rule, source=source)
    if not created:
        if alert.observations.filter(posting=evidence["posting"]).exists():
            return
        # Do not reopen reviewed legacy cases for events already covered at the time of review.
        if alert.state=="closed" and not alert.observations.exists():
            closed = alert.entries.order_by("-pk").values_list("created_at",flat=True).first()
            if evidence["occurred"] <= (closed or alert.created_at):
                return
    action = "created" if created else "updated"
    if not created:
        if alert.state=="closed":
            alert.state, alert.reviewer, action = "new", None, "reopened"
        alert.revision += 1
        alert.save(update_fields=["state","reviewer","revision"])
    due = now + timedelta(hours=4 if evidence["priority"]==2 else 24)
    if action == "updated":
        first_due = alert.observations.order_by("-pk").values_list("due",flat=True).first()
        if first_due:
            due = min(first_due,due)
    MonitorEvidence.objects.create(alert=alert,action=action,due=due,**evidence)
    return action


def queue():
    recent = MonitorEvidence.objects.filter(alert_id=OuterRef("pk")).order_by("-pk")
    return Alert.objects.filter(rule__in=RULES).annotate(
        priority=Subquery(recent.values("priority")[:1]),due=Subquery(recent.values("due")[:1]),
        latest=Subquery(recent.values("detected")[:1]))


def health():
    last = MonitorCycle.objects.order_by("-pk").first()
    good = MonitorCycle.objects.filter(complete=True).order_by("-pk").first()
    now = timezone.now()
    stale = not last or last.started < now - timedelta(minutes=32)
    state = ("Sin ciclos registrados" if not last else "Monitor retrasado" if stale else
             "Ciclo incompleto" if not last.finished and now-last.started>timedelta(minutes=3) else
             "En curso" if not last.finished else "Ciclo completo" if last.complete else "Ciclo parcial")
    stats = queue().exclude(state="closed").aggregate(
        pending=Count("pk"), overdue=Count("pk",filter=Q(due__lt=now)),
        high=Count("pk",filter=Q(priority=2)), escalated=Count("pk",filter=Q(state="escalate")))
    return dict(**stats, state=state, ok=bool(last and last.complete and not stale),
                last=last, good=good, failures=[v for k,v in STAGES.items() if last and last.stages.get(k)=="error"])


def simulate(params):
    from types import SimpleNamespace
    now = timezone.now().replace(microsecond=0)
    limit = Decimal(params["volume"]) or Decimal("1000")
    sample = SimpleNamespace(effective=now-9*DAY,pk=1,parameters=params)
    examples = [
        ("Depósito y solicitud de retiro",[(0,Tx.TX_DEPOSIT,100),(0,Tx.TX_WITHDRAW,20)]),
        ("Actividad repetida",[(0,Tx.TX_DEPOSIT,1)]*params["count"]),
        ("Depósitos fraccionados",[(0,Tx.TX_DEPOSIT,(limit/params["pieces"]).quantize(Decimal(".01"))+Decimal(".01"))]*params["pieces"]),
        ("Cambio frente al historial",[(2,Tx.TX_DEPOSIT,Decimal("0.01")),(0,Tx.TX_DEPOSIT,limit)]),
        ("Movimiento aislado",[(0,Tx.TX_DEPOSIT,limit*Decimal(".8"))])]
    for title, example in examples:
        results = []
        for risk in ("low","high"):
            rows = [(i,k,now-age*DAY,Decimal(a)) for i,(age,k,a) in enumerate(example,1)]
            hits = {rule for rule,_,_ in detect(rows, now-DAY,[sample],risk)}
            results.append([Alert.Rule(r).label for r in sorted(hits)])
        yield title,*results
