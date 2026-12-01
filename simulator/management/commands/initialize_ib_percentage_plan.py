"""Explicit initial activation; default is a read-only preview."""
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from simulator.ib_network import _lock_network
from simulator.ib_percentage import configure_percentage_plan
from simulator.models import IBNetworkPercentagePlan, OwnerRoot


class Command(BaseCommand):
    help = 'Preview or activate the general percentage plan prospectively; no payouts or rate changes.'

    def add_arguments(self, parser):
        parser.add_argument('--percentages', nargs=5, default=['60', '20', '10', '5', '5'])
        parser.add_argument('--owner-id', type=int, required=True)
        parser.add_argument('--reason', required=True)
        parser.add_argument('--apply', action='store_true')

    def handle(self, **options):
        owner = OwnerRoot.objects.select_related('user').filter(user_id=options['owner_id']).first()
        if owner is None or not owner.user.is_active:
            raise CommandError('El usuario indicado no es el dueño activo.')
        try:
            values = tuple(Decimal(v) for v in options['percentages'])
            candidate = IBNetworkPercentagePlan(created_by=owner.user, reason=options['reason'],
                **{f'level_{i}': v for i, v in enumerate(values, 1)})
            candidate.full_clean(exclude=['effective_from'], validate_constraints=False)
        except (ValidationError, InvalidOperation, ValueError) as exc:
            raise CommandError(str(exc)) from exc
        if not options['apply']:
            self.stdout.write(f'Vista previa: directo 100%; superiores {values}%. Tarifas actuales conservadas. Sin cambios.')
            return
        with transaction.atomic():
            _lock_network()
            existing = list(IBNetworkPercentagePlan.objects.filter(referral=None))
            if existing:
                if len(existing) == 1 and existing[0].effective_until is None and existing[0].percentages == values:
                    self.stdout.write(f'Ya configurado: programa #{existing[0].pk}. Sin cambios.')
                    return
                raise CommandError('Ya existe un historial general. Modifica su versión vigente desde administración.')
            try:
                plan = configure_percentage_plan(percentages=values, actor=owner.user, reason=options['reason'])
            except ValidationError as exc:
                raise CommandError(str(exc)) from exc
        self.stdout.write(f'Programa #{plan.pk} activo desde {plan.effective_from.isoformat()}. Sin abonos ni cambios históricos.')
