"""PAMM REAL settlement boundary. No network, orders, account or wallet writes.

Only the trusted settlement producer may call record_close after it verifies
approval and reconciliation. The receipt is the unique reconciliation reference
for this close, not an account number. There is no user-facing ingestion route.
All monetary inputs are signed integer USD cents. Dates are approval instants.
"""
import re
from datetime import datetime, timezone as tz
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import RealPammClose


def validate(row, *, at=None):
    if (row.scope, row.currency, row.book, row.status) != ("REAL", "USD", "A", "APPROVED") or row.reconciled is not True:
        raise ValueError("Se requiere un cierre conciliado de PAMM REAL en Libro A y USD.")
    for ref in (row.close_id, row.fund_id, row.receipt):
        if not isinstance(ref, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}", ref):
            raise ValueError("Referencia de cierre no válida.")
    if (type(row.period) is not int or not 1 <= row.period < 2**63
            or not isinstance(row.approved_at, datetime) or timezone.is_naive(row.approved_at)
            or row.approved_at > (at or timezone.now())):
        raise ValueError("Período o fecha de cierre no válidos.")
    amounts = (row.broker_cents, row.manager_cents, row.net_cents, row.fee_cents, row.gross_cents)
    if (any(type(n) is not int or abs(n) >= 2**63 for n in amounts)
            or min(row.broker_cents, row.manager_cents) < 0
            or row.broker_cents + row.manager_cents != row.fee_cents
            or row.net_cents + row.fee_cents != row.gross_cents
            or row.fee_cents > max(0, row.gross_cents)):
        raise ValueError("Los importes del cierre no cuadran.")


def record_close(*, source, close_id, fund_id, period, receipt, approved_at, scope, currency, book,
                 status, reconciled, broker_cents, manager_cents, net_cents, fee_cents, gross_cents):
    """Idempotent receipt. Return True on insert, False on an exact retry."""
    if source != "pamm_real":
        raise ValueError("Origen contable no admitido.")
    fields = dict(close_id=close_id, fund_id=fund_id, period=period, receipt=receipt,
                  approved_at=approved_at, scope=scope, currency=currency, book=book,
                  status=status, reconciled=reconciled, broker_cents=broker_cents,
                  manager_cents=manager_cents, net_cents=net_cents, fee_cents=fee_cents,
                  gross_cents=gross_cents)
    validate(RealPammClose(**fields))
    try:
        with transaction.atomic():
            _, created = RealPammClose.objects.get_or_create(**fields)
            return created
    except IntegrityError as exc:
        raise ValueError("Conflicto en la referencia, conciliación o período del cierre.") from exc


def _amount(cents):
    return format(Decimal(cents).scaleb(-2), ".2f")


def read_snapshot(*, at=None):
    """One consistent SELECT from the isolated internal journal, never practice data."""
    rows = []
    records = RealPammClose.objects.order_by("-approved_at", "-pk")
    cutoff = (at or timezone.now()).astimezone(tz.utc)
    for row in records.iterator(chunk_size=500):
        validate(row, at=cutoff)
        rows.append(dict(scope=row.scope, currency=row.currency, book=row.book, status=row.status,
                         reconciled=row.reconciled, close_id=row.close_id, fund_id=row.fund_id,
                         period=row.period, approved_at=row.approved_at.isoformat(),
                         broker_fee=_amount(row.broker_cents), manager_fee=_amount(row.manager_cents),
                         investor_net=_amount(row.net_cents), total_fee=_amount(row.fee_cents),
                         gross_result=_amount(row.gross_cents)))
    return dict(scope="REAL", currency="USD", complete=True, as_of=cutoff.isoformat(),
                count=len(rows), closures=rows)
