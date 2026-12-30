"""Read-only PAMM aggregates. REAL and DEMO share presentation, never their source."""
import logging
import re
from dataclasses import dataclass
from datetime import timezone as tz
from decimal import Decimal
from time import monotonic

from django.conf import settings
from django.http import Http404
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .pamm_customer_pilot import Unavailable
from .pamm_staff_portal import trial

logger = logging.getLogger(__name__)
# The private signed-statements endpoint returns at most 50 rows per page.
PAGE_SIZE = 50
MAX_PAGES = 100
BUDGET_SECONDS = 4


def _cash(text):
    # The wire format is a decimal string in USD, never a binary float.
    if not isinstance(text, str) or not re.fullmatch(r"-?[0-9]{1,20}(?:\.[0-9]{1,2})?", text):
        raise ValueError
    return int(Decimal(text) * 100)


def _usd(cents):
    whole, fraction = divmod(abs(cents), 100)
    return f"{'−' if cents < 0 else ''}${whole:,}.{fraction:02d}"


def _page(number, pages=None):
    record, status = trial("reports", {"pagina": str(number)})
    if status != 200 or not isinstance(record, dict):
        raise Unavailable
    count, rows = record["pages"], record["rows"]
    if (type(count) is not int or not 1 <= count <= MAX_PAGES
            or type(record["page"]) is not int or record["page"] != number
            or (pages is not None and pages != count) or not isinstance(rows, list)
            or len(rows) > PAGE_SIZE or (number < count and len(rows) != PAGE_SIZE)
            or (count > 1 and not rows)):
        raise Unavailable
    return count, rows


def _blank_totals():
    return {key: [0, 0, 0, 0] for key in ("Hoy", "Este mes", "Histórico")}


def _add(totals, now, signed, broker, manager, net):
    for key, values in totals.items():
        if key == "Hoy" and signed.date() != now.date():
            continue
        if key == "Este mes" and (signed.year, signed.month) != (now.year, now.month):
            continue
        values[0] += 1
        values[1] += broker
        values[2] += manager
        values[3] += net


def _approved_time(value):
    if not isinstance(value, str):
        raise ValueError
    signed = parse_datetime(value)
    if not signed or timezone.is_naive(signed):
        raise ValueError
    return signed.astimezone(tz.utc)


def _reference(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}", value):
        raise ValueError
    return value


@dataclass(frozen=True)
class RealStatement:
    summary: dict
    # UTC, broker, managers, investors. No fund, client or reconciliation references.
    splits: tuple = ()


def _real_totals(snapshot, now):
    """Consume one complete, reconciled USD snapshot from a trusted server adapter.

    The adapter must authenticate the live source and verify the settlement
    records upstream. Never use an HTTP parameter, DEMO endpoint or a fee
    schedule to construct these records. Values are signed decimal USD strings.
    """
    splits = []
    if (not isinstance(snapshot, dict) or snapshot["scope"] != "REAL"
            or snapshot["currency"] != "USD" or snapshot["complete"] is not True
            or type(snapshot["count"]) is not int or not isinstance(snapshot["closures"], list)
            or snapshot["count"] != len(snapshot["closures"])):
        raise ValueError
    cutoff = _approved_time(snapshot["as_of"])
    if cutoff > now:
        raise ValueError
    totals = _blank_totals()
    ids, periods = set(), set()
    latest = None
    for row in snapshot["closures"]:
        if (not isinstance(row, dict) or row["scope"] != "REAL" or row["currency"] != "USD"
                or row.get("book", "A") != "A" or row.get("source", "pamm_real") != "pamm_real"
                or row["status"] != "APPROVED" or row["reconciled"] is not True):
            raise ValueError
        key = _reference(row["close_id"])
        period = (_reference(row["fund_id"]), row["period"])
        if (type(period[1]) is not int or period[1] < 1
                or key in ids or period in periods):
            raise ValueError
        ids.add(key)
        periods.add(period)
        signed = _approved_time(row["approved_at"])
        if signed > cutoff:
            raise ValueError
        broker, manager, net, fee, gross = (_cash(row[k]) for k in (
            "broker_fee", "manager_fee", "investor_net", "total_fee", "gross_result"))
        if min(broker, manager) < 0 or broker + manager != fee or net + fee != gross or fee > max(0, gross):
            raise ValueError
        _add(totals, now, signed, broker, manager, net)
        splits.append((signed, broker, manager, net))
        latest = max(signed, latest) if latest else signed
    from pamm_config.settlement import gaps
    by_fund = {}
    for fund, number in periods:
        by_fund.setdefault(fund, []).append(number)
    if any(gaps(seq) for seq in by_fund.values()):
        return RealStatement({"state": "gap"})
    summary = {**_report(totals, latest), "as_of": cutoff.strftime("%d/%m/%Y %H:%M")}
    return RealStatement(summary, tuple(splits))


def real_statement(now):
    """One immutable cut for both the partner totals and the split in the same request."""
    try:
        from pamm_config.real_accounting import read_snapshot
        reader = getattr(settings, "PAMM_REAL_CLOSURES_READER", read_snapshot)
        if reader is None:
            return RealStatement({"state": "disconnected", "periods": [{"label": k} for k in _blank_totals()]})
        data = read_snapshot(at=now) if reader is read_snapshot else reader()
        if reader is read_snapshot and data.get("missing"):
            return RealStatement({"state": "gap"})
        return _real_totals(data, now.astimezone(tz.utc))
    except Exception:
        logger.warning("No se pudo verificar el informe de cierres PAMM REAL.")
        return RealStatement({"state": "unavailable"})


def real_summary():
    return real_statement(timezone.now()).summary


def _totals():
    deadline = monotonic() + BUDGET_SECONDS
    pages, first = _page(1)
    now = timezone.now().astimezone(tz.utc)
    totals = _blank_totals()
    seen = set()
    latest = previous = None
    for number in range(1, pages + 1):
        if monotonic() > deadline:
            raise Unavailable
        rows = first if number == 1 else _page(number, pages)[1]
        for row in rows:
            account, period = row["account"], row["period"]
            if (not isinstance(account, str) or not account.strip() or type(period) is not int
                    or period < 1 or (account, period) in seen):
                raise ValueError
            seen.add((account, period))
            signed = parse_datetime(row["signed"])
            if not signed or timezone.is_naive(signed):
                raise ValueError
            signed = signed.astimezone(tz.utc)
            if signed > (previous or now):
                raise ValueError
            latest = latest or signed
            previous = signed
            broker, manager, net, fee = (_cash(row[k]) for k in ("broker", "trader", "client_gain", "fee"))
            if broker < 0 or manager < 0 or broker + manager != fee:
                raise ValueError
            # client_gain already deducts the split fee. A wallet distribution
            # moves capital out of the pool, it is not another gain.
            _add(totals, now, signed, broker, manager, net)
    # A new approval can move an item between pages while they are being read.
    if monotonic() > deadline or (pages > 1 and _page(1, pages)[1] != first):
        raise Unavailable
    return _report(totals, latest)


def _report(totals, latest):
    if not latest:
        return {"state": "empty"}
    periods = []
    for label, (count, broker, manager, net) in totals.items():
        periods.append({"label": label, "count": count, "broker": _usd(broker),
                        "manager": _usd(manager), "investors": _usd(net),
                        "gross": _usd(broker + manager + net), "loss": net < 0})
    return {"state": "ready", "periods": periods, "latest": latest.strftime("%d/%m/%Y %H:%M")}


def summary():
    try:
        return _totals()
    except (Unavailable, Http404, KeyError, TypeError, ValueError, OverflowError):
        # Never expose report payloads, partial sums or a spurious zero.
        logger.warning("Resumen PAMM de socios no disponible o sin conciliar.")
        return {"state": "unavailable"}
