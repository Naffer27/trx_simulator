"""Local wall-clock cutoffs, anchored to the fund's numbered periods."""
from datetime import datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")


def rules_for(pool):
    return list(pool.weekly_calendars.order_by("-from_period", "-pk"))


def rule_for(rules, number):
    return next((item for item in rules if item.from_period <= number), None)


def cutoff(rules, number):
    rule = rule_for(rules, number)
    if rule is None:
        return None
    day = rule.first_date + timedelta(days=getattr(rule, "interval_days", 7) * (number - rule.from_period))
    return utc_cutoff(day, rule.local_time, rule.zone_name)


def utc_cutoff(day, local_time, zone_name):
    # fold=0 picks the first occurrence on fall-back. During a spring gap,
    # converting the pre-transition offset to UTC shifts forward by the gap.
    return datetime.combine(day, local_time, ZoneInfo(zone_name)).astimezone(dt_timezone.utc)


def receiving_period(rules, number, now):
    # A first calendar can start just after an already-prepared manual period.
    if rules:
        number = max(number, rules[-1].from_period)
    deadline = cutoff(rules, number)
    while deadline is not None and now >= deadline:
        number += 1
        deadline = cutoff(rules, number)
    return number, deadline


def display_cutoff(rules, number):
    deadline = cutoff(rules, number)
    if deadline is None:
        return ""
    rule = rule_for(rules, number)
    return deadline.astimezone(ZoneInfo(rule.zone_name)).strftime("%d/%m/%Y %H:%M %Z")


@transaction.atomic
def configure(pool_id, author, *, weekday, local_time, zone_name, previous):
    from django.core.exceptions import PermissionDenied
    from simulator.permission_levels import is_owner_root
    from .services import locked_pool, ops

    pool = locked_pool(pool_id)
    if not ops(author) or not is_owner_root(author):
        raise PermissionDenied
    if hasattr(pool, "offer"):
        raise ValueError("Este fondo tiene cierre diario según su oferta aprobada.")
    rules = rules_for(pool)
    latest = rules[0] if rules else None
    if previous != (latest.pk if latest else 0):
        raise ValueError("El calendario cambió. Actualiza la ficha antes de guardar.")
    if latest and (weekday, local_time, zone_name) == (latest.weekday, latest.local_time, latest.zone_name):
        return latest
    now = timezone.now()
    if rules:
        receiving, _ = receiving_period(rules, pool.next_period, now)
        start = receiving + 1
        after = cutoff(rules, receiving)
    else:
        start = pool.next_period + int(pool.periods.filter(number=pool.next_period).exists())
        after = now
    zone = ZoneInfo(zone_name)
    day = after.astimezone(zone).date()
    if rules:
        day += timedelta(days=1)
    first = day + timedelta(days=(weekday - day.weekday()) % 7)
    if utc_cutoff(first, local_time, zone_name) <= after:
        first += timedelta(weeks=1)
    return pool.weekly_calendars.create(from_period=start, weekday=weekday, local_time=local_time,
                                        first_date=first, zone_name=zone_name, author=author)
