"""Owner-only prospective plans, resolved at the original execution time."""
from decimal import Decimal, InvalidOperation

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import IBNetworkPercentagePlan
from .permission_levels import is_owner_root


def resolve_percentage_plan(referral, at_time=None):
    at_time = at_time or timezone.now()
    candidates = IBNetworkPercentagePlan.objects.filter(effective_from__lte=at_time).filter(
        Q(effective_until__isnull=True) | Q(effective_until__gt=at_time)
    )
    for scope in (referral, None):
        rows = list(candidates.filter(referral=scope)[:2])
        if len(rows) > 1:
            raise ValidationError('Hay programas IB porcentuales superpuestos. Requieren revisión.')
        if rows:
            return rows[0]
    return None


def configure_percentage_plan(*, referral=None, percentages, actor, reason, expected_plan_id=None):
    """Create a new version now; never alter obligations, direct rates or wallets.

    expected_plan_id protects a submitted edit from replacing a newer version
    created after its form was opened. Passing None is an initial creation.
    """
    if not getattr(actor, 'is_active', False) or not is_owner_root(actor):
        raise PermissionDenied('Solo el dueño puede configurar este programa.')
    try:
        values = tuple(Decimal(str(v)) for v in percentages)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValidationError('Indica cinco porcentajes válidos.') from exc
    if len(values) != 5:
        raise ValidationError('Se requieren los cinco niveles.')
    from .ib_network import _lock_network
    with transaction.atomic():
        _lock_network()
        now = timezone.now()
        existing = list(IBNetworkPercentagePlan.objects.select_for_update().filter(
            referral=referral, effective_until__isnull=True,
        ))
        if len(existing) > 1:
            raise ValidationError('Hay programas abiertos superpuestos.')
        current = existing[0] if existing else None
        other_intervals = IBNetworkPercentagePlan.objects.filter(referral=referral).filter(
            Q(effective_until__isnull=True) | Q(effective_until__gt=now)
        )
        if current:
            other_intervals = other_intervals.exclude(pk=current.pk)
        if other_intervals.exists():
            raise ValidationError('Existen otros intervalos vigentes o futuros. Revisa el historial antes de cambiarlo.')
        if (current.pk if current else None) != expected_plan_id:
            raise ValidationError('El programa cambió mientras lo editabas. Recarga y revisa los valores actuales.')
        if current and (current.effective_from >= now or current.percentages == values):
            raise ValidationError('No hay un cambio nuevo válido para aplicar.')
        plan = IBNetworkPercentagePlan(
            referral=referral, effective_from=now, created_by=actor, reason=reason,
            **{f'level_{i}': value for i, value in enumerate(values, 1)},
        )
        # Validate economic fields before closing anything. DB constraints are
        # revalidated after the old interval is closed inside this transaction.
        plan.full_clean(validate_constraints=False)
        if current:
            current.effective_until = now
            current.save(update_fields=['effective_until'])
        plan.full_clean()
        plan.save()
        return plan
