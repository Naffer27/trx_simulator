"""Read-only filesystem indicators. A failed attempt never replaces the last success.
See backup_evidence for source matching, population checks and failure precedence.
"""
from collections import namedtuple

from datetime import timezone as utc_zone
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

BackupStaleness = namedtuple(
    "BackupStaleness",
    ["status", "last_success_at", "age_seconds", "stale_after_seconds"],
)


_REQUIRED_FIELDS = {
    "schema_version", "timestamp_utc", "database_name", "filename",
    "size_bytes", "integrity_verified", "hostname",
}


def inspect_backup_staleness(*, stale_after_seconds: int = None) -> BackupStaleness:
    """Return a bounded status and the last verified timestamp, including on subsequent failure."""
    threshold = (
        settings.BACKUP_STALE_SECONDS if stale_after_seconds is None
        else stale_after_seconds
    )
    from .backup_evidence import evaluate, failure, marker
    def unavailable(state):
        return BackupStaleness(state, None, None, threshold)
    try:
        data = marker("backup_success")
        if not data:
            return unavailable("failed" if failure("backup", timezone.now()) else "missing")
    except (ValueError, TypeError, OverflowError, OSError, RecursionError):
        return unavailable("error")

    if not isinstance(data, dict) or not _REQUIRED_FIELDS.issubset(data.keys()):
        return BackupStaleness(
            status="error", last_success_at=None,
            age_seconds=None, stale_after_seconds=threshold,
        )

    if data.get("integrity_verified") is not True:
        return BackupStaleness(
            status="error", last_success_at=None,
            age_seconds=None, stale_after_seconds=threshold,
        )

    size_bytes = data.get("size_bytes")
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, (int, float)) or not 0 < size_bytes < 2**63:
        return BackupStaleness(
            status="error", last_success_at=None,
            age_seconds=None, stale_after_seconds=threshold,
        )

    timestamp_raw = data.get("timestamp_utc")
    try:
        ts = parse_datetime(timestamp_raw) if isinstance(timestamp_raw, str) else None
    except (ValueError, OverflowError):
        return unavailable("error")
    if ts is None:
        return BackupStaleness(
            status="error", last_success_at=None,
            age_seconds=None, stale_after_seconds=threshold,
        )
    if timezone.is_naive(ts):
        ts = timezone.make_aware(ts, utc_zone.utc)

    now = timezone.now()
    if ts > now:
        return BackupStaleness(
            status="error", last_success_at=None,
            age_seconds=None, stale_after_seconds=threshold,
        )

    age_seconds = (now - ts).total_seconds()
    status = "stale" if age_seconds > threshold else "ok"
    status = evaluate("backup", data, ts, now, status, threshold)
    return BackupStaleness(
        status=status, last_success_at=ts,
        age_seconds=age_seconds, stale_after_seconds=threshold,
    )
