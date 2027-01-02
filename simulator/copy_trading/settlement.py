"""Versioned virtual commission policy in the private, append-only COPY journal."""
from decimal import Decimal, ROUND_HALF_UP
import json
from django.db.models import Sum

from .models import CopyRecord

POLICY = "Reparto de comisión DEMO"
MONEY = "Crédito virtual de Money"
TRADER = "Crédito virtual del trader"


def policy(source=0):
    # Source zero is the default for applications. A source without a policy
    # predates split fees and keeps 100% of its fee, even after a default change.
    row = CopyRecord.objects.filter(action=POLICY, source=source).order_by("-pk").first()
    if row is None:
        return 0
    value = json.loads(row.detail)["money_pct"]
    if type(value) is not int or not 0 <= value <= 100:
        raise ValueError("Revisa el reparto de la comisión de COPY.")
    return value


def set_policy(actor, percent, source=0):
    if type(percent) is not int or not 0 <= percent <= 100:
        raise ValueError("Porcentaje de Money fuera de rango.")
    CopyRecord.objects.create(action=POLICY, source=source, actor=actor,
                              detail=json.dumps({"money_pct": percent, "trader_pct": 100-percent}))


def split(total, percent):
    broker = (total * percent / 100).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    return total - broker, broker


def credit(leg, fee):
    # Called under the book and source locks after the final virtual close.
    percent = policy(leg.link.source_id)
    trader, broker = split(fee, percent)
    for action, amount in ((TRADER, trader), (MONEY, broker)):
        if amount:
            CopyRecord.objects.create(action=action, source=leg.link.source_id, leg=leg.pk,
                                      result=amount, detail=f"Cierre COPY #{leg.pk} · Money {percent} %")


def totals(source=None):
    credits = CopyRecord.objects.filter(action__in=(TRADER, MONEY))
    if source is not None:
        credits = credits.filter(source=source)
    sums = dict(credits.values_list("action").annotate(amount=Sum("result")))
    return sums.get(TRADER, Decimal(0)), sums.get(MONEY, Decimal(0))
