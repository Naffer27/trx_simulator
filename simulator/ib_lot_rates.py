"""Prospective IB lot tariffs. Periods are half-open, with an independent global tier."""
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import IBCommissionRule as Rule

LOT_TYPES = (Rule.RULE_PER_LOT, Rule.RULE_SUB_IB_PER_LOT, Rule.RULE_SUB_IB_BUDGET)


def usd_rate(raw):
    try:
        value = Decimal(str(raw).strip())
        if (value.is_finite() and 0 < value <= Decimal('9999999999.99')
                and value == value.quantize(Decimal('.01'))):
            return value.quantize(Decimal('.01'))
    except (InvalidOperation, ValueError, TypeError):
        pass
    raise ValidationError('La tarifa debe ser positiva, con hasta dos decimales y un máximo de USD 9999999999,99.')


def lock_rates():
    # Lock even the empty/global scope. All interactive writers and the two
    # initialization commands serialize on this same, permanent PostgreSQL row.
    ContentType.objects.select_for_update().get(app_label='simulator', model='ibcommissionrule')


def check_window(kind, owner, start, end, enabled, pk=None):
    if end is not None and end <= start:
        raise ValidationError('La fecha final debe ser posterior al inicio.')
    others = Rule.objects.filter(rule_type=kind, referral_id=owner).exclude(pk=pk)
    if owner is not None and end is None and others.filter(effective_until=None).exists():
        raise ValidationError('Ya existe una regla sin fecha final. Indica cuándo termina esta versión.')
    if not enabled:
        return
    overlapping = others.filter(enabled=True).filter(
        Q(effective_until=None) | Q(effective_until__gt=start))
    if end is not None:
        overlapping = overlapping.filter(effective_from__lt=end)
    if overlapping.exists():
        raise ValidationError('Ya hay una tarifa para ese periodo y destinatario. Revisa las fechas.')


def replace_lot_rate(referral, kind, amount, actor, unchanged, expected=None, reason=""):
    """Called with the scope lock and the referral row locked in the same transaction."""
    amount = usd_rate(amount)
    reason = reason.strip()
    if len(reason) > 240:
        raise ValidationError('El motivo debe tener 240 caracteres como máximo.')
    now = timezone.now()
    windows = list(Rule.objects.select_for_update().filter(
        rule_type=kind, referral=referral
    ).filter(Q(effective_until=None) | Q(effective_until__gt=now)).order_by('effective_from','pk'))
    active = [r for r in windows if r.enabled and r.effective_from <= now]
    if len(active) > 1:
        raise ValidationError('Hay tarifas individuales superpuestas. Revisa el calendario.')
    old = active[0] if active else None
    if expected is not None and expected != str(old.pk if old else ''):
        raise ValidationError('La tarifa cambió. Vuelve a abrir el formulario.')
    if old and old.fixed_amount == amount:
        raise unchanged('La tarifa ya está vigente.')
    # Never modify a scheduled row. Fill only the period before its start
    # or the previously agreed end, whichever comes first.
    limits = [r.effective_from for r in windows if r.effective_from > now
              and (r.enabled or r.effective_until is None)]
    if old and old.effective_until:
        limits.append(old.effective_until)
    end = min(limits, default=None)
    for row in windows:
        if row == old or (not row.enabled and row.effective_from <= now and
                          row.effective_until is None and end is None):
            if row.effective_from >= now:
                raise ValidationError('Actualiza la pantalla y vuelve a intentar el cambio.')
            row.effective_until = now
            row.save(update_fields=['effective_until','updated_at'])
    check_window(kind, referral.pk, now, end, True)
    note = f'Directorio IB. Sustituye tarifa #{old.pk}.' if old else 'Directorio IB. Tarifa individual.'
    return Rule.objects.create(
        rule_type=kind, referral=referral, fixed_amount=amount,
        effective_from=now, effective_until=end, created_by=actor,
        notes=f'{note} {reason}'.strip(),
    )


class RateForm(forms.ModelForm):
    class Meta:
        model = Rule
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if 'effective_from' in self.fields:
            self.fields['effective_from'].required = False
            self.fields['effective_from'].help_text = (
                'Por lote, deja en blanco para comenzar ahora o elige una fecha futura.')
        if 'effective_until' in self.fields:
            self.fields['effective_until'].help_text = (
                'El final es exclusivo. La siguiente versión puede comenzar en ese instante.')

    def clean(self):
        data = super().clean()
        obj = self.instance
        kind = data.get('rule_type', obj.rule_type)
        if kind not in LOT_TYPES:
            if not obj.pk and 'effective_from' in data and not data['effective_from']:
                self.add_error('effective_from','Indica la fecha de inicio.')
            return data
        if self.errors:
            return data
        # Admin's POST transaction extends through save_model. Repeat the
        # check on write for callers validating outside that transaction.
        with transaction.atomic():
            lock_rates()
            now = timezone.now()
            initial = Rule.objects.get(pk=obj.pk) if obj.pk else None
            if initial and initial.updated_at != obj.updated_at:
                raise ValidationError('Se modificó la regla. Actualiza la página.')
            if initial:
                start = initial.effective_from
                owner = initial.referral_id
            else:
                start = data.get('effective_from') or now
                if start < now:
                    raise ValidationError('La fecha de inicio no puede ser retroactiva.')
                data['effective_from'] = start
                data['fixed_amount'] = usd_rate(data.get('fixed_amount'))
                if data.get('percentage') is not None:
                    raise ValidationError('Para esta regla indica solo el importe por lote.')
                owner = getattr(data.get('referral'), 'pk', None)
            enabled = data.get('enabled',obj.enabled)
            end = data.get('effective_until')
            if initial:
                prior = initial.effective_until
                if prior and end == prior.replace(microsecond=0):
                    data['effective_until'] = end = prior
                if prior != end and ((prior and prior <= now) or (end and end <= now)):
                    raise ValidationError('No se puede cambiar una vigencia pasada.')
                if start <= now and initial.enabled != enabled:
                    raise ValidationError('Para terminar una tarifa vigente, indica una fecha final futura.')
            check_window(kind, owner, start, end, enabled, obj.pk)
        return data
