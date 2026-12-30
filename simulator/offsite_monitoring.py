"""Read-only filesystem indicators. A failed attempt never replaces the last success.
See backup_evidence for source matching, population checks and failure precedence.
"""
from collections import namedtuple

from datetime import timezone as utc_zone
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

OffsiteBackupStaleness = namedtuple(
    "OffsiteBackupStaleness",
    ["status", "last_verified_at", "age_seconds", "stale_after_seconds"],
)


_REQUIRED_FIELDS = {
    "schema_version", "timestamp_utc", "database_name", "filename",
    "size_bytes", "sha256", "restorability_verified", "remote_target",
    "hostname",
}

_REQUIRED_NONEMPTY_STRING_FIELDS = (
    "database_name", "filename", "remote_target", "hostname",
)


def inspect_offsite_backup_staleness(*, stale_after_seconds: int = None) -> OffsiteBackupStaleness:
    """Return a bounded status and the last verified timestamp, including on subsequent failure."""
    if not getattr(settings, "OFFSITE_CONFIGURED", False):
        return OffsiteBackupStaleness(
            status="not_configured", last_verified_at=None,
            age_seconds=None, stale_after_seconds=None,
        )

    threshold = (
        settings.OFFSITE_STALE_SECONDS if stale_after_seconds is None
        else stale_after_seconds
    )
    from .backup_evidence import evaluate, failure, marker
    def unavailable(state):
        return OffsiteBackupStaleness(state, None, None, threshold)
    try:
        data = marker("offsite_success")
        if not data:
            return unavailable("failed" if failure("offsite", timezone.now()) else "missing")
    except (ValueError, TypeError, OverflowError, OSError, RecursionError):
        return unavailable("invalid")

    if not isinstance(data, dict) or not _REQUIRED_FIELDS.issubset(data.keys()):
        return OffsiteBackupStaleness(
            status="invalid", last_verified_at=None,
            age_seconds=None, stale_after_seconds=threshold,
        )

    if data.get("restorability_verified") is not True:
        return OffsiteBackupStaleness(
            status="invalid", last_verified_at=None,
            age_seconds=None, stale_after_seconds=threshold,
        )

    sha256_val = data.get("sha256")
    if (not isinstance(sha256_val, str) or len(sha256_val) != 64 or
            any(v not in "0123456789abcdefABCDEF" for v in sha256_val)):
        return OffsiteBackupStaleness(
            status="invalid", last_verified_at=None,
            age_seconds=None, stale_after_seconds=threshold,
        )
    try:
        int(sha256_val, 16)
    except ValueError:
        return OffsiteBackupStaleness(
            status="invalid", last_verified_at=None,
            age_seconds=None, stale_after_seconds=threshold,
        )

    size_bytes = data.get("size_bytes")
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, (int, float)) or not 0 < size_bytes < 2**63:
        return OffsiteBackupStaleness(
            status="invalid", last_verified_at=None,
            age_seconds=None, stale_after_seconds=threshold,
        )

    for field_name in _REQUIRED_NONEMPTY_STRING_FIELDS:
        value = data.get(field_name)
        if not isinstance(value, str) or not value:
            return OffsiteBackupStaleness(
                status="invalid", last_verified_at=None,
                age_seconds=None, stale_after_seconds=threshold,
            )

    timestamp_raw = data.get("timestamp_utc")
    try:
        ts = parse_datetime(timestamp_raw) if isinstance(timestamp_raw, str) else None
    except (ValueError, OverflowError):
        return unavailable("invalid")
    if ts is None:
        return OffsiteBackupStaleness(
            status="invalid", last_verified_at=None,
            age_seconds=None, stale_after_seconds=threshold,
        )
    if timezone.is_naive(ts):
        ts = timezone.make_aware(ts, utc_zone.utc)

    now = timezone.now()
    if ts > now:
        return OffsiteBackupStaleness(
            status="invalid", last_verified_at=None,
            age_seconds=None, stale_after_seconds=threshold,
        )

    age_seconds = (now - ts).total_seconds()
    status = "stale" if age_seconds > threshold else "fresh"
    status = evaluate("offsite", data, ts, now, status, threshold)
    return OffsiteBackupStaleness(
        status=status, last_verified_at=ts,
        age_seconds=age_seconds, stale_after_seconds=threshold,
    )
