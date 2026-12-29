"""Evidence-only operations. No order, payment, account or provider callbacks."""
import hashlib
import json
import logging
import uuid
from datetime import timedelta
from django.core import signing
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import AuditLog, BrokerAuditEvent, TradingAccount
from .retention_models import (
    AuditActivity, AuditBatch, AuditHold, AuditPolicy, AuditRetry, AuditRun, AuditSnapshot,
)

SOURCES = {"user": (AuditLog, "created_at"), "broker": (BrokerAuditEvent, "timestamp")}
LIMIT = 250
SALT = "money.audit.archive.v1"
log = logging.getLogger(__name__)


def require(condition):
    if not condition:
        raise ValueError("La evidencia, la referencia o el estado de la solicitud no coinciden.")


def activity(actor, action, ref="", reason=""):
    AuditActivity.objects.create(actor=actor, action=action, reference=str(ref)[:100], reason=reason[:160])


def persist(model, **fields):
    """Isolate a failed audit insert, including its retry ticket, from the caller."""
    stamp = timezone.now()
    try:
        with transaction.atomic():
            if model is AuditLog:
                return model.objects.create(_audit_insert=True, **fields)
            return model.objects.create(**fields)
    except Exception as failure:
        try:
            with transaction.atomic():
                stream = "user" if model is AuditLog else "broker"
                values = {}
                for name, value in fields.items():
                    col = model._meta.get_field(name)
                    values[col.attname] = getattr(value, "pk", value) if col.is_relation else value
                AuditRetry.objects.create(
                    stream=stream, created=stamp, error=type(failure).__name__[:80],
                    payload=json.loads(json.dumps(values, cls=DjangoJSONEncoder, allow_nan=False)),
                )
        except Exception:
            log.critical("audit.retry_unavailable stream=%s", model._meta.model_name)
        raise


def recover(limit=50):
    ids = list(AuditRetry.objects.filter(next_try__lte=timezone.now(), attempts__lt=5)
               .order_by("next_try", "pk").values_list("pk", flat=True)[:limit])
    done = 0
    for key in ids:
        with transaction.atomic():
            ticket = AuditRetry.objects.select_for_update().filter(
                pk=key, attempts__lt=5, next_try__lte=timezone.now()).first()
            if not ticket:
                continue
            try:
                with transaction.atomic():
                    model, field = SOURCES[ticket.stream]
                    payload = dict(ticket.payload)
                    require("pk" not in payload and "id" not in payload)
                    item = model(**payload)
                    setattr(item, field, ticket.created)
                    # Raw insert into one of the two logs only. Preserve original timestamp.
                    item.save_base(raw=True, force_insert=True)
                    activity(None, "recovered", f"{ticket.stream}:{item.pk}")
                    ticket.delete()
                done += 1
            except Exception as error:
                ticket.attempts += 1
                ticket.error = type(error).__name__[:80]
                ticket.next_try = timezone.now() + timedelta(minutes=2 ** ticket.attempts)
                ticket.save(update_fields=("attempts", "error", "next_try"))
    return done


def scope_of(kind):
    if kind == "DEMO":
        return "demo"
    if kind in TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES:
        return "real"
    if kind in ("CHALLENGE", "FUNDED"):
        return "prop"
    return "general"


def plain(item):
    def scalar(v):
        return v.isoformat() if hasattr(v, "isoformat") else str(v) if isinstance(v, uuid.UUID) else v
    return {f.attname: scalar(getattr(item, f.attname)) for f in item._meta.concrete_fields}


def digest(data):
    return hashlib.sha256(json.dumps(data, separators=(",", ":"), ensure_ascii=True,
                                     sort_keys=True, allow_nan=False).encode()).hexdigest()


def make_snapshot(batch, data, scope):
    stream = batch.stream
    model, ts = SOURCES[stream]
    require(set(data) == {f.attname for f in model._meta.concrete_fields})
    require(scope in ("real", "demo", "general", "prop"))
    stamp = parse_datetime(data[ts])
    require(stamp and timezone.is_aware(stamp) and type(data["id"]) is int and data["id"] > 0)
    return AuditSnapshot(
        batch=batch.pk, stream=stream, source_id=data["id"], stamp=stamp, payload=data,
        scope=scope, checksum=digest([str(batch.pk), stream, scope, data]),
        event=data["event_type"], request_id=data["request_id"],
    )


def checked(row):
    model, ts = SOURCES[row.stream]
    require(row.checksum == digest([str(row.batch), row.stream, row.scope, row.payload]))
    require(row.payload["id"] == row.source_id and parse_datetime(row.payload[ts]) == row.stamp
            and row.payload["event_type"] == row.event and row.request_id == row.payload["request_id"])
    return row.payload


def manifest(batch, rows):
    return digest([str(batch.pk), batch.stream, batch.created.isoformat(), batch.size,
                   [r.checksum for r in rows]])


def read_batch(batch):
    rows = list(AuditSnapshot.objects.filter(batch=batch.pk).order_by("source_id")[:LIMIT + 1])
    require(0 < len(rows) == batch.size <= LIMIT and batch.digest == manifest(batch, rows))
    for row in rows:
        require(row.stream == batch.stream)
        checked(row)
    return rows


@transaction.atomic
def archive(stream):
    policy = AuditPolicy.objects.select_for_update().filter(stream=stream).first()
    if not policy or not policy.days or not policy.approved_by:
        return 0
    model, ts = SOURCES[stream]
    cutoff = timezone.now() - timedelta(days=policy.days)
    items = (model.objects.filter(**{ts+"__lt": cutoff})
             .filter(~Exists(AuditSnapshot.objects.filter(stream=stream, source_id=OuterRef("pk"))))
             .order_by("pk").values_list("pk", flat=True)[:LIMIT])
    keys = list(items)
    if not keys:
        return 0
    # Read just the type to classify the event. No balances or identities are fetched.
    from django.db.models import F
    records = model.objects.filter(pk__in=keys).annotate(kind=F("account__account_type")).order_by("pk")
    batch = AuditBatch(stream=stream, size=len(keys))
    rows = [make_snapshot(batch, plain(item), scope_of(item.kind)) for item in records]
    batch.digest = manifest(batch, rows)
    batch.save(force_insert=True)
    AuditSnapshot.objects.bulk_create(rows)
    read_batch(batch)
    batch.verified = timezone.now()
    batch.save(update_fields=["verified"])
    activity(None, "archive", batch.pk)
    return batch.size


def cycle():
    run = AuditRun.objects.create()
    try:
        run.recovered = recover()
        for stream in SOURCES:
            run.saved += archive(stream)
        # Validate one older batch per cycle, even when there are no new events.
        with transaction.atomic():
            batch = AuditBatch.objects.select_for_update().order_by("verified", "pk").first()
            if batch:
                read_batch(batch)
                batch.verified = timezone.now()
                batch.save(update_fields=["verified"])
    except Exception as error:
        run.error = type(error).__name__[:80]
        raise
    finally:
        run.finished = timezone.now()
        run.save()
    return {"deleted": 0, "archived": run.saved, "recovered": run.recovered}


@transaction.atomic
def change_policy(stream, actor, days, reason, revision, action):
    require(stream in SOURCES and len(reason.strip()) >= 5)
    policy, _ = AuditPolicy.objects.select_for_update().get_or_create(stream=stream)
    require(policy.revision == revision and actor)
    if action == "propose":
        require(1 <= days <= 36500)
        policy.proposer, policy.proposed_days = actor, days
    elif action == "approve":
        require(policy.proposer and policy.proposer != actor and policy.proposed_days == days)
        policy.days, policy.approved_by, policy.approved_at = days, actor, timezone.now()
        policy.proposer = policy.proposed_days = None
    else:
        require(action == "pause")
        policy.days = policy.proposer = policy.proposed_days = policy.approved_by = policy.approved_at = None
    policy.revision += 1
    policy.save()
    activity(actor, action, f"{stream}:{days}:v{policy.revision}", reason)


@transaction.atomic
def hold(stream, key, actor, reason, release=False):
    require(stream in SOURCES and actor and key > 0 and len(reason.strip()) >= 5)
    AuditPolicy.objects.select_for_update().get_or_create(stream=stream)
    model = SOURCES[stream][0]
    require(model.objects.filter(pk=key).exists() or
            AuditSnapshot.objects.filter(stream=stream, source_id=key).exists())
    if release:
        obj = AuditHold.objects.select_for_update().get(stream=stream, source_id=key)
        require(obj.by != actor)
        obj.delete()
    else:
        AuditHold.objects.create(stream=stream, source_id=key, by=actor, reason=reason)
    activity(actor, "release" if release else "hold", f"{stream}:{key}", reason)


def export_batch(batch):
    rows = read_batch(batch)
    return signing.dumps({"id": str(batch.pk), "stream": batch.stream, "date": batch.created.isoformat(),
                          "size": batch.size, "digest": batch.digest,
                          "rows": [[r.scope, r.payload] for r in rows]}, salt=SALT)


def decode_batch(token):
    doc = signing.loads(token, salt=SALT)
    require(doc["stream"] in SOURCES and 0 < len(doc["rows"]) == doc["size"] <= LIMIT)
    batch = AuditBatch(id=uuid.UUID(doc["id"]), stream=doc["stream"], created=parse_datetime(doc["date"]),
                       digest=doc["digest"], size=doc["size"])
    rows = [make_snapshot(batch, data, scope) for scope, data in doc["rows"]]
    require(manifest(batch, rows) == batch.digest)
    require(len(set(r.source_id for r in rows)) == batch.size)
    return batch, rows


@transaction.atomic
def restore(token):
    """Repair archive tables only, idempotently, without recreating any business event."""
    batch, rows = decode_batch(token)
    found = AuditBatch.objects.select_for_update().filter(pk=batch.pk).first()
    if found:
        require(found.digest == batch.digest and found.stream == batch.stream)
        batch = found
    else:
        batch.save(force_insert=True)
    for row in rows:
        prior = AuditSnapshot.objects.select_for_update().filter(stream=row.stream, source_id=row.source_id).first()
        if prior:
            require(prior.batch == batch.pk)
            row.pk = prior.pk
        row.save()
    read_batch(batch)
    batch.verified = timezone.now()
    batch.removal_by = batch.confirmed_by = batch.policy_version = None
    batch.save()
    activity(None, "restore", batch.pk)
    return batch


@transaction.atomic
def authorize_retirement(batch_id, actor, reason, confirm):
    """Authorizes a separate, explicit operator command. Never delete via HTTP."""
    policy = AuditPolicy.objects.select_for_update().get(stream="user")
    b = AuditBatch.objects.select_for_update().get(pk=batch_id, stream="user")
    require(actor and len(reason.strip()) >= 5 and policy.days and b.verified and not b.retired)
    read_batch(b)
    if confirm:
        require(b.removal_by and actor != b.removal_by and not b.confirmed_by and policy.revision == b.policy_version)
        b.confirmed_by = actor
    else:
        b.removal_by, b.confirmed_by, b.policy_version = actor, None, policy.revision
    b.save()
    activity(actor, "confirm_retire" if confirm else "request_retire", b.pk, reason)


@transaction.atomic
def retire(token):
    """Manual rotation of user log only. Requires independent file and two staff approvals."""
    imported, _ = decode_batch(token)
    policy = AuditPolicy.objects.select_for_update().get(stream="user")
    batch = AuditBatch.objects.select_for_update().get(pk=imported.pk, stream="user")
    require(batch.digest == imported.digest and policy.days and policy.approved_by
            and batch.policy_version == policy.revision and not batch.retired
            and batch.confirmed_by and batch.removal_by and batch.confirmed_by != batch.removal_by)
    rows = read_batch(batch)
    # These audit events double as live risk/stress workflow evidence.
    protected = {"demo.stress.run", "demo.stress.review", "risk.panel.review", "demo.exposure.limit"}
    require(not any(row.event in protected for row in rows))
    keys = [r.source_id for r in rows]
    require(not AuditHold.objects.filter(stream="user", source_id__in=keys).exists())
    originals = list(AuditLog.objects.select_for_update().filter(
        pk__in=keys, created_at__lt=timezone.now()-timedelta(days=policy.days)).order_by("pk"))
    require([plain(item) for item in originals] == [r.payload for r in rows])
    removed, _ = AuditLog.objects.filter(pk__in=keys).delete()
    require(removed == batch.size)
    batch.retired = timezone.now()
    batch.save(update_fields=["retired"])
    activity(None, "retired", batch.pk)
    return removed


def health():
    last = AuditRun.objects.order_by("-pk").first()
    latest = AuditBatch.objects.order_by("-created").first()
    return {
        "last": last, "batch": latest, "pending": AuditRetry.objects.count(),
        "integrity": AuditActivity.objects.filter(action="integrity_error",
            created__gt=timezone.now() - timedelta(hours=24)).exists(),
        "failed": AuditRetry.objects.filter(attempts__gte=5).count(),
        "late": not last or last.created < timezone.now() - timedelta(hours=26)
                or (not last.finished and last.created < timezone.now() - timedelta(minutes=20)),
        "active": AuditPolicy.objects.filter(days__isnull=False).count(),
        "holds": AuditHold.objects.count(),
    }

