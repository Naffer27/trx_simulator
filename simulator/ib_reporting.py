"""Read-only reporting shared by the affiliate portal and the staff directory."""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Min, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from .crm_metrics import confirmed_deposit_sources
from .models import IBCommissionRule, LotExecutionEvent, ReferralAttribution, TradingAccount
from .onboarding import customers_at


def commission_rate_label(ob):
    """Use the beneficiary's frozen rate, including historical fixed plans."""
    if ob.rule_type == IBCommissionRule.RULE_SUB_IB_PER_LOT:
        data = ob.metadata or {}
        level = data.get('level')
        prefix = f"#{level} · " if level else ""
        if ob.applied_percentage_rate is not None:
            pct = f"{ob.applied_percentage_rate:.3f}".rstrip("0").rstrip(".")
            basis = f" × ${ob.basis_amount:.2f}" if ob.basis_amount is not None else ""
            return f"{prefix}{pct}%{basis}"
        rate = data.get('base_rate')
        if rate is None:
            rate = ob.applied_fixed_rate
        if rate is None:
            return None
        divisor = data.get('divisor', '1')
        reduction = f" ÷ {divisor}" if str(divisor) != '1' else ""
        return f"{prefix}${rate}/lot{reduction}"
    if ob.applied_fixed_rate is not None:
        return f"${ob.applied_fixed_rate}/lot"
    return f"{ob.applied_percentage_rate}%" if ob.applied_percentage_rate is not None else None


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
