"""Read-only, aggregate view of approved closes in the isolated PAMM rehearsal."""
import logging
import re
from datetime import timezone as tz
from decimal import Decimal
from time import monotonic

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


def _totals():
    deadline = monotonic() + BUDGET_SECONDS
    pages, first = _page(1)
    now = timezone.now().astimezone(tz.utc)
    totals = {key: [0, 0, 0, 0] for key in ("Hoy", "Este mes", "Histórico")}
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
            for key, values in totals.items():
                if key == "Hoy" and signed.date() != now.date():
                    continue
                if key == "Este mes" and (signed.year, signed.month) != (now.year, now.month):
                    continue
                values[0] += 1
                values[1] += broker
                values[2] += manager
                values[3] += net
    # A new approval can move an item between pages while they are being read.
    if monotonic() > deadline or (pages > 1 and _page(1, pages)[1] != first):
        raise Unavailable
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
