"""IB policy and estimates for fills on the persistent fictitious venue only."""
from collections import defaultdict
from fractions import Fraction

from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from simulator.ib_commission import AmbiguousCommissionRuleError, resolve_applicable_rule
from simulator.models import IBCommissionRule, Referral, ReferralAttribution
from simulator.permission_levels import is_owner_root

from . import services
from .models import IBVolumeFill, IBVolumePolicy

# Contract specification of PAMM-TEST in this rehearsal only.
TEST_UNITS_PER_LOT = 10


def current_policy(pool, when):
    return pool.ib_policies.filter(replaced_by__isnull=True, effective_from__lte=when).order_by("-effective_from", "-pk").first()


class PolicyForm(forms.Form):
    enabled = forms.BooleanField(label="Activar estimación por volumen", required=False)
    sides = forms.ChoiceField(label="Ejecuciones que cuentan", choices=IBVolumePolicy.Sides.choices)
    fixed_rate = forms.DecimalField(label="Tarifa del fondo en USD por lote", required=False,
                                   min_value=0, max_digits=12, decimal_places=2,
                                   help_text="En blanco se usa la tarifa por lote vigente de cada IB.")
    funding = forms.ChoiceField(label="Quién asumiría el costo", choices=IBVolumePolicy.Funding.choices)
    effective_from = forms.DateTimeField(label="Vigencia desde (UTC)", required=False,
                                         widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
                                         help_text="En blanco comienza al guardar.")
    reason = forms.CharField(label="Motivo o referencia del acuerdo", max_length=250)
    previous = forms.IntegerField(min_value=0, widget=forms.HiddenInput)


@transaction.atomic
def save_policy(pool, actor, data):
    services.local_only()
    if not (services.ops(actor) and is_owner_root(actor)):
        raise PermissionDenied
    pool = services.locked_pool(pool.pk)
    latest = pool.ib_policies.order_by("-pk").first()
    if data["previous"] != (latest.pk if latest else 0):
        raise ValidationError("Otra persona cambió la regla. Abre de nuevo esta pantalla.")
    now = timezone.now()
    starts = data["effective_from"] or now
    if starts < now:
        raise ValidationError("La vigencia debe comenzar ahora o en una fecha futura.")
    row = pool.ib_policies.create(enabled=data["enabled"], sides=data["sides"], funding=data["funding"],
                                  fixed_rate=data["fixed_rate"], effective_from=starts, author=actor, reason=data["reason"])
    # A pending schedule is explicitly replaced when the owner publishes a revision.
    pool.ib_policies.filter(replaced_by__isnull=True, effective_from__gt=now).exclude(pk=row.pk).update(replaced_by=row)
    return row


def estimate_fill(order, previous_units, executed_at):
    """Called in the same transaction as the fill, while the pool is locked."""
    policy = current_policy(order.pool, executed_at)
    side = IBVolumePolicy.Sides.OPEN if order.side == "buy" else IBVolumePolicy.Sides.CLOSE
    if not policy or not policy.enabled or policy.sides not in (side, IBVolumePolicy.Sides.BOTH):
        return
    lots = Fraction(order.filled - previous_units, TEST_UNITS_PER_LOT)
    if lots <= 0 or order.ib_fills.filter(cumulative_units=order.filled).exists():
        return
    owners = defaultdict(Fraction)
    for user_id, units in order.pool.lots.values_list("wallet__user_id", "units"):
        owners[user_id] += Fraction(units)
    fixed = order.pool.movements.filter(period=order.period, settled=False, cancelled=False,
                                        redemption_quote__isnull=False, accepted_at__lte=executed_at)
    for user_id, quote in fixed.values_list("wallet__user_id", "redemption_quote"):
        owners[user_id] -= sum(Fraction(part["units"]) for part in quote["parts"])
        if not owners[user_id]:
            del owners[user_id]
    total = sum(owners.values(), Fraction())
    owners.pop(order.pool.master.user_id, None)  # The master's own capital stays in the denominator.
    referrals = ReferralAttribution.objects.select_related("referral__user").filter(
        referred_user_id__in=owners, attributed_at__lte=executed_at, referral__risk_status=Referral.RISK_ACTIVE)
    grouped = defaultdict(Fraction)
    for link in referrals:
        grouped[link.referral] += owners[link.referred_user_id]
    allocations = []
    for ib, units in sorted(grouped.items(), key=lambda item: item[0].pk):
        rate, rule_id, issue = policy.fixed_rate, None, ""
        if rate is None:
            try:
                rule = resolve_applicable_rule(ib, IBCommissionRule.RULE_PER_LOT, at_time=executed_at)
                rate, rule_id = (rule.fixed_amount, rule.pk) if rule else (None, None)
                if rate is None:
                    issue = "Sin tarifa vigente"
            except AmbiguousCommissionRuleError:
                issue = "Tarifas superpuestas"
        share = units / total
        base = lots * share
        amount = base * Fraction(rate) if rate is not None else None
        allocations.append(dict(ib_id=ib.pk, ib=ib.user.username, share=str(share), lots=str(base),
                                rate=str(rate) if rate is not None else None, rule_id=rule_id,
                                amount=str(amount) if amount is not None else None, issue=issue))
    IBVolumeFill.objects.create(order=order, cumulative_units=order.filled, executed_at=executed_at,
                                policy=policy, lots=str(lots), fund_units=str(total), allocations=allocations)
