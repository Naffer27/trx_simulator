"""Read new business events after AML commits. Only the territorial log may change."""
import hashlib
import logging
from datetime import datetime, date, timedelta

from django.db import transaction
from django.db.models import Count,Q
from django.utils import timezone

from . import geography as geo
from .aml_models import GeoCycle, GeoDeclaration, GeoObservation as Event, GeoPolicy, DueDiligence
from .models import (KYCProfile, TradingAccount, Deposit, InternalTransfer, ChallengeEnrollment,
                     PendingOrder, LotExecutionEvent, WithdrawalRequest)
from .luma_models import LumaQuote


def events(start, end):
    real = TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES
    def window(model, stamp="created_at", **filters):
        return model.objects.filter(**{stamp+"__gte":start, stamp+"__lt":end}, **filters)
    streams = [
        (window(TradingAccount, account_type__in=real), "user_id", "account", "alta"),
        (window(InternalTransfer, direction=InternalTransfer.DIR_TO_ACCOUNT,
                trading_account__account_type__in=real), "wallet__user_id","fund","cartera"),
        (window(Deposit, challenge_product__isnull=True), "user_id","deposit","psp"),
        (window(Deposit, challenge_product__isnull=False), "user_id","challenge","solicitud PSP"),
        (window(LumaQuote),"user_id","luma","cotización"),
        (window(WithdrawalRequest),"user_id","withdraw","solicitud"),
        (window(PendingOrder, account__account_type__in=real), "account__user_id","trading","pendiente"),
        (window(KYCProfile,"updated_at"),"user_id","identity","perfil"),
        (window(DueDiligence,"submitted_at"),"profile__user_id","identity","AML"),
        (window(GeoDeclaration,"created"),"subject","identity","declaración"),
    ]
    for qs, field, channel, origin in streams:
        stamp = {"perfil":"updated_at", "AML":"submitted_at", "declaración":"created"}.get(origin,"created_at")
        for pk,uid,when in qs.order_by().values_list("pk",field,stamp).iterator():
            if uid:
                yield uid,channel,origin,pk,when
    orders = window(LotExecutionEvent,account__account_type__in=real)
    for pk,uid,when,kind in orders.values_list("pk","account__user_id","created_at","entry_path").iterator():
        if uid:
            yield uid,"trading",kind,pk,when
    joins = window(ChallengeEnrollment,"enrolled_at")
    for pk,uid,when,kind in joins.values_list("pk","user_id","enrolled_at","enrollment_source").iterator():
        if uid:
            yield uid,"challenge","alta "+kind,pk,when


def classify_change(person, channel, rule, today):
    if channel != "identity":
        return geo.classify(person,channel,rule,today)
    # Only check data quality and age on a profile change, not the account-opening policy.
    result,reason = geo.classify(person,"account",rule,today)
    return ("allow","profile") if reason=="policy" else (result,reason)


def enabled_at(rules, day):
    return any(p.channels and (not p.until or p.until >= day) for p in rules.values())


def observe(start, end, policies):
    cache = {}
    count = 0
    today = timezone.localdate(end)
    for uid,channel,origin,pk,when in events(start,end):
        digest = hashlib.sha256(f"{channel}:{origin}:{pk}:{when.isoformat()}".encode()).hexdigest()
        if channel != "identity" and Event.objects.filter(fingerprint=digest).exists():
            continue
        if uid not in cache:
            cache[uid] = geo.facts(uid,today)
        person = cache[uid]
        rule = policies.get(person.code)
        decision,reason = classify_change(person,channel,rule,today)
        _,created = Event.objects.get_or_create(fingerprint=digest,defaults={
            "subject":uid,"channel":channel,"origin":origin,"code":person.code,
            "source":person.source,"reason":reason,"version":rule.pk if rule else 0,
            "result":decision,"occurred":when,"state":"noted" if decision=="allow" else "open"})
        count += int(created)
        if channel == "identity":
            # Reassess unresolved channels once per change. Preserve the original evidence.
            affected = (Event.objects.filter(subject=uid, occurred__lt=when)
                        .exclude(state__in=["resolved","noted"]).exclude(channel="identity")
                        .order_by().values_list("channel",flat=True).distinct())
            for prior_channel in list(affected):
                outcome, reason = geo.classify(person,prior_channel,rule,today)
                updated = hashlib.sha256(f"{digest}:review:{prior_channel}".encode()).hexdigest()
                _, created = Event.objects.get_or_create(fingerprint=updated, defaults={
                    "subject":uid, "channel":prior_channel, "origin":"revisión de perfil",
                    "code":person.code, "source":person.source, "reason":reason,
                    "version":rule.pk if rule else 0, "result":outcome, "occurred":when,
                    "state":"noted" if outcome=="allow" else "open"})
                count += int(created)
    return count


def periodic():
    now = timezone.now()
    try:
        policies = geo.current_rules()
        if not enabled_at(policies,timezone.localdate(now)):
            return
        first = GeoPolicy.objects.filter(published__isnull=False).order_by("published").first()
        last = GeoCycle.objects.filter(result="ok").order_by("-started").first()
        # Overlap for delayed commits. A repeated event cannot overwrite a decision.
        start = max(first.published,last.started-timedelta(minutes=30)) if last else first.published
        # Run each time window with the approved version in force at the time.
        # A restart after a pause must not collect activity from the pause.
        timeline = GeoPolicy.objects.filter(published__isnull=False,published__lt=now).order_by("published","pk")
        history = {}
        total = 0
        def segment(lo, hi):
            if hi <= lo or not enabled_at(history,timezone.localdate(lo)):
                return 0
            last = max((r.until or date.max) for r in history.values() if r.channels)
            if last < timezone.localdate(hi):
                stop = timezone.make_aware(datetime.combine(last+timedelta(days=1),datetime.min.time()))
                hi = min(hi,stop)
            return observe(lo,hi,history)
        for version in timeline:
            if version.published > start:
                total += segment(start,version.published)
                start = version.published
            history[version.code] = version
        total += segment(start,now)
        GeoCycle.objects.create(started=now,finished=timezone.now(),result="ok",count=total)
    except Exception:
        logging.getLogger(__name__).error("Ciclo geográfico incompleto. Se reintentará en el siguiente ciclo.")
        with transaction.atomic():
            GeoCycle.objects.create(started=now,finished=timezone.now(),result="error")


def summary():
    now = timezone.now()
    latest = GeoCycle.objects.order_by("-started").first()
    rules = geo.current_rules()
    enabled = [r for r in rules.values() if r.channels]
    state = "Sin políticas publicadas"
    if enabled and not enabled_at(rules,timezone.localdate(now)):
        state = "Políticas vencidas · en pausa"
    elif enabled:
        if not latest or latest.started < max(r.published for r in enabled):
            state = "Pendiente del primer ciclo"
        elif latest.result == "error":
            state = "Error · reintento pendiente"
        elif latest.started < now-timedelta(minutes=32):
            state = "Ciclo retrasado"
        else:
            state = "En observación"
    counts = Event.objects.exclude(state__in=["resolved","noted"]).aggregate(
        pending=Count("pk"),unknown=Count("pk",filter=Q(reason="unknown")),
        age=Count("pk",filter=Q(reason__startswith="age")),flagged=Count("pk",filter=Q(result="flag")),
        discrepancies=Count("pk",filter=Q(reason__in=["conflict","invalid","unverified","stale","pending"])))
    expired = sum(bool(p.until and p.until < timezone.localdate()) for p in enabled)
    return dict(counts,policies=len(enabled)-expired,expired=expired,latest=latest,status=state,
                proposals=GeoPolicy.objects.filter(decided__isnull=True).count())
