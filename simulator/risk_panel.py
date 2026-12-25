"""Read-only indicators for the selected report. Never submit or price an order."""
import logging
import math
from datetime import datetime

from django.utils import timezone
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from . import broker_monitoring as monitoring

CACHE_SECONDS = 5
MAX_AGE_SECONDS = 20


def snapshot_age(payload):
    """Use server time for Redis hits too. Reject naive or future timestamps."""
    try:
        stamp = datetime.fromisoformat(payload["ts"])
        age = (timezone.now() - stamp).total_seconds()
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return math.floor(age) if age >= 0 else None


def valuation_ready(book):
    return not book.unpriced_position_count and book.pricing_coverage_pct == 100


def risk_color(net):
    """Existing Control Center display bands, independent of direction."""
    magnitude = abs(net)
    return "bear" if magnitude > 10000 else "warn" if magnitude > 5000 else "bull"


def scope_alerts(scope, book):
    from .broker_alerts import collect_exposure_alerts, collect_pricing_alerts

    result = []
    for item in [*collect_pricing_alerts(book), *collect_exposure_alerts(book)]:
        result.append({"key": item.alert_id, "level": item.severity, "text": item.title.replace("Broker-wide exposure", "Exposición de la categoría")})
    for fn, label, options in (
            (monitoring.critical_margin_accounts, "Margen", {}),
            (monitoring.trader_risk_concentration, "Pérdida de patrimonio", {"top_n": None, "log_breaches": False})):
        try:
            rows = fn(account_scope=scope, **options)
            for state, severity in (("critical", "CRITICAL"), ("incomplete", "HIGH"),
                                    ("warning", "MEDIUM")):
                count = sum(row["risk_level"] == state for row in rows)
                if count:
                    result.append({"key": label + ":" + state, "level": severity,
                                   "text": f"{label} · {count} cuenta(s)"})
        except Exception:
            logging.getLogger(__name__).exception("Risk report unavailable for %s", label)
            result.append({"key": label + ":error", "level": "HIGH",
                           "text": f"{label} · evaluación incompleta"})
    rank = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2}
    return sorted(result, key=lambda item: rank.get(item["level"], 3))


# The observer, not a dashboard GET, owns durable global observations.
# Reviews append a separate staff action and never change the original event.
REVIEW_EVENT = "risk.panel.review"
NEXT = {"new": ("seen",), "seen": ("escalated", "closed"),
        "escalated": ("closed",), "closed": ()}
LABELS = {"new": "Pendiente", "seen": "Recibido", "escalated": "Escalado",
          "closed": "Revisión cerrada"}


def can_review(user):
    return user.is_active and user.is_staff and user.has_perms(
        ("simulator.view_brokerledger", "simulator.view_brokerauditevent")
    )


def _observations():
    from .broker_audit import EV_RISK_ALERT_OBSERVED
    from .models import BrokerAuditEvent
    return BrokerAuditEvent.objects.filter(event_type=EV_RISK_ALERT_OBSERVED)


def _history(ids):
    from .models import AuditLog
    return AuditLog.objects.filter(event_type=REVIEW_EVENT, request_id__in=[
        "risk-" + str(pk) for pk in ids]).order_by("-pk")


def observations(user, before):
    if not can_review(user):
        return None
    events = _observations()
    if before:
        events = events.filter(pk__lt=before)
    rows = list(events.order_by("-pk").values("id", "timestamp", "description", "severity")[:11])
    latest = {}
    for log in _history([row["id"] for row in rows[:10]]):
        latest.setdefault(log.request_id, log)
    items = []
    for row in rows[:10]:
        log = latest.get("risk-" + str(row["id"]))
        status = log.detail["state"] if log else "new"
        items.append({
            **row, "state": status, "label": LABELS[status],
            "updated": log.created_at if log else None,
            "actions": [action for action in NEXT[status] if action != "closed" or user.is_superuser],
        })
    return {"items": items, "before": rows[9]["id"] if len(rows) > 10 else None}


@require_POST
def review(request, event_id):
    from .models import AuditLog
    if not can_review(request.user):
        raise PermissionDenied
    state = request.POST.get("state")
    if state == "closed" and not request.user.is_superuser:
        raise PermissionDenied
    if state not in ("seen", "escalated", "closed") or not 0 < event_id < 2**63:
        return JsonResponse({"ok": False}, status=400)
    with transaction.atomic():
        # Serialize only reviews of the same immutable observation.
        event = _observations().select_for_update().only("pk").filter(pk=event_id).first()
        if not event:
            return JsonResponse({"ok": False}, status=404)
        previous = _history([event.pk]).first()
        old = previous.detail["state"] if previous else "new"
        if state != old:
            if state not in NEXT[old]:
                return JsonResponse({"ok": False}, status=409)
            AuditLog.objects.create(
                user=request.user, event_type=REVIEW_EVENT, request_id=f"risk-{event.pk}",
                endpoint=request.path, method="POST",
                action=f"Riesgo global · aviso {event.pk} · {LABELS[state]}",
                detail={"observation": event.pk, "previous": old, "state": state},
            )
    return JsonResponse({"ok": True, "state": state})
