"""Bounded, read-only backup metadata. Never read the referenced data or remote."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat

from django.conf import settings


def read(path, *, root_owned=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 65536:
            raise ValueError("Invalid marker")
        if root_owned and (st.st_uid != 0 or st.st_mode & 0o022):
            raise ValueError("Untrusted review")
        data = json.loads(os.read(fd, 65537))
        if not isinstance(data, dict) or not data:
            raise ValueError("Missing fields")
        return data
    finally:
        os.close(fd)


def stamp(raw, now):
    if not isinstance(raw, str):
        raise ValueError("Missing time")
    ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if ts.tzinfo is None or ts > now:
        raise ValueError("Invalid time")
    return ts.astimezone(timezone.utc)


def marker(name):
    return read(Path(settings.BACKUP_METADATA_PATH)/(name + ".json"))


def failure(key, now):
    data = marker(key + "_failure")
    return stamp(data.get("timestamp_utc"), now) if data else None


def evaluate(key, data, success, now, status, threshold):
    """A successful transfer is not proof of a new snapshot."""
    try:
        failed = failure(key, now)
        if failed and failed >= success:
            return "failed"
        if key == "media_backup":
            count = data["file_count"]
            reference = data.get("reference_count", count)
            if type(reference) is not int or reference < 0:
                return "invalid"
            if count == 0 and getattr(settings, "APP_ENV", "") == "production":
                return "empty"
            if count * 2 < reference:
                return "depleted"
        if key == "backup" and "sha256" in data and not re.fullmatch("[0-9a-f]{64}", data["sha256"]):
            return "error"
        if key == "offsite":
            if "source_timestamp_utc" not in data and getattr(settings, "APP_ENV", "") != "production":
                return status
            local = marker("backup_success")
            # Allow a legacy pair only when the local file and size agree.
            if (not local or local.get("integrity_verified") is not True or
                    local.get("database_name") != data.get("database_name")):
                return "unlinked"
            local_at = stamp(local.get("timestamp_utc"), now)
            if local_at > success:
                return "pending" if (now-local_at).total_seconds() < 7200 else "unlinked"
            if (local.get("filename") != data.get("filename") or
                    local.get("size_bytes") != data.get("size_bytes") or
                    local.get("sha256", data["sha256"]) != data["sha256"]):
                return "unlinked"
            origin = stamp(data.get("source_timestamp_utc", local["timestamp_utc"]), now)
            if origin != local_at or origin > success:
                return "unlinked"
            if (now-origin).total_seconds() > threshold:
                return "stale"
        return status
    except (KeyError, OSError, TypeError, ValueError, OverflowError, RecursionError):
        return "error" if key == "backup" else "invalid"
