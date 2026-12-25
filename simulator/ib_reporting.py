"""Read-only reporting shared by the affiliate portal and the staff directory."""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Min, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from .crm_metrics import confirmed_deposit_sources
from .models import LotExecutionEvent, ReferralAttribution, TradingAccount
from .onboarding import customers_at


def direct_clients(referral, now=None):
    now = now or timezone.now()
    return ReferralAttribution.objects.filter(
        referral=referral, referred_user__in=customers_at(now), attributed_at__lte=now,
    )


def commercial_lots(now=None):
    now = now or timezone.now()
    return LotExecutionEvent.objects.filter(
        account__account_type__in=TradingAccount.WITHDRAWABLE_ACCOUNT_TYPES,
        account__user__in=customers_at(now), created_at__lte=now,
    )


def deposit_metrics(user_ids, now, start):
    """First credit per customer over all time, cash flow only for the selected period.

    Aggregate per customer/day in SQL, combining the two sources before
    rounding. This avoids materializing the full transaction history.
    """
    first = {}
    daily = defaultdict(Decimal)
    for source, field, _ in confirmed_deposit_sources(user_ids, now):
        rows = source.order_by().values("user_id").annotate(first=Min("credited_at"))
        for row in rows.iterator():
            uid, date = row["user_id"], row["first"]
            first[uid] = min(first.get(uid, date), date)
        if start is not None:
            source = source.filter(credited_at__gte=start)
        rows = source.order_by().values(day=TruncDate("credited_at")).annotate(total=Sum(field))
        for row in rows.iterator():
            daily[row["day"]] += row["total"]
    series = [{"time": day.isoformat(), "value": float(daily[day])} for day in sorted(daily)]
    return first, sum(daily.values(), Decimal("0.00")), series
