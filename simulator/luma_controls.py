"""Limits can only narrow the operator's ceilings. No funds or credentials stored."""
import os
from decimal import Decimal, InvalidOperation
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

ZERO = Decimal('0')
FLOOR = Decimal('20')


def ceiling(kind):
    name = {'deposit':'LUMA_DEPOSIT_MAX_USDT','withdraw':'LUMA_WITHDRAWAL_MAX_USDT'}[kind]
    raw = getattr(settings,name,os.getenv(name,os.getenv('LUMA_PILOT_MAX_USDT','0')))
    try:
        n = Decimal(str(raw))
        if kind=='withdraw' and settings.APP_ENV!='development' and n.is_finite() and n==n.quantize(Decimal('.01')):
            n=min(n,Decimal('25'))  # ceiling agreed with the treasury pilot
        if n.is_finite() and n > 0 and n == n.quantize(Decimal('.01')):
            return min(n, Decimal('10000')) if kind == 'deposit' else n
    except (ValueError, InvalidOperation):
        pass
    return ZERO


class LumaPolicy(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    deposit = models.DecimalField('Máximo por depósito', max_digits=18, decimal_places=2)
    withdraw = models.DecimalField('Máximo por retiro en USD', max_digits=18, decimal_places=2)
    recover = models.BooleanField('Recuperar avisos agotados de depósitos nuevos',default=False)
    since = models.DateTimeField(null=True,editable=False)
    reason = models.CharField('Motivo',max_length=255)
    updated = models.DateTimeField(auto_now=True)
    class Meta:
        verbose_name = 'Luma · límites por operación'
        verbose_name_plural = 'Luma · límites por operación'
        constraints = [models.CheckConstraint(condition=models.Q(id=1,deposit__gt=0, withdraw__gte=20),
                                               name='luma_one_policy')]
    def clean(self):
        super().clean()
        for k,minimum in [('deposit',Decimal('.01')),('withdraw',FLOOR)]:
            value=getattr(self,k)
            if value is not None and not minimum <= value <= ceiling(k):
                raise ValidationError({k:f'Usa un importe entre {minimum} y {ceiling(k)}. Revisa también el tope del servidor.'})
    def __str__(self):
        return 'Límites del piloto y recuperación de avisos'


class LumaCase(models.Model):
    reference = models.CharField('Referencia',max_length=90,unique=True)
    reason = models.CharField('Motivo',max_length=120)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    owner = models.CharField('Responsable',max_length=150,blank=True)
    closed = models.BooleanField('Resuelto',default=False)
    note = models.CharField('Nota interna sin datos de clientes',max_length=250,blank=True)
    class Meta:
        verbose_name = 'Luma · incidencia de conciliación'
        verbose_name_plural = 'Luma · conciliación y cobertura'
        ordering = ['closed','-updated']
    def __str__(self):
        return self.reference


def report(reference, reason):
    LumaCase.objects.update_or_create(reference=reference, defaults={'closed':False,'reason':reason})


def effective(kind,policy):
    upper=ceiling(kind)
    return min(upper,getattr(policy,kind)) if policy else upper


def limit(kind):
    return effective(kind,LumaPolicy.objects.filter(pk=1).first())


def permits(amount,kind):
    try:
        n=Decimal(str(amount))
        return n.is_finite() and n==n.quantize(Decimal('.01')) and (FLOOR if kind=='withdraw' else Decimal('.01')) <= n <= limit(kind)
    except (TypeError,ValueError,InvalidOperation):
        return False


def verify_coverage(user, gross, challenge_id):
    """Checks before a debit and outside DB locks. No reservation or payment."""
    from .luma_withdrawals import LumaManualAdapter
    from .payout_providers import ProviderError
    from .luma_pilot import allowed
    import requests
    ref=f'OTP-{challenge_id}'
    if not allowed(user) or not permits(gross,'withdraw'):
        return 'Revisa el límite y la habilitación del retiro. No se descontaron fondos.'
    expected = {'customer_id':f'money-user:{user.pk}', 'currency':'USDT',
                'network':'USDT_TRC20', 'rate':'1.50', 'gross':format(gross,'.2f')}
    reason='No se pudo verificar la reserva en Luma'
    try:
        base,headers=LumaManualAdapter()._connection()
        result=requests.post(base+'/api/v1/withdrawals/coverage/',json=expected,
                             headers=headers,timeout=(3,5),allow_redirects=False)
        if result.status_code==200 and settings.LUMA_PROJECT_SLUG:
            data=result.json()
            if (isinstance(data,dict) and data.get('project')==settings.LUMA_PROJECT_SLUG
                    and all(data.get(k)==v for k,v in expected.items())):
                if data.get('covered') is True:
                    return ''
                if data.get('covered') is False:
                    reason='Tesorería debe verificar la cobertura antes del retiro'
    except (ProviderError,requests.RequestException,ValueError):
        pass
    report(ref,reason)
    return ('Tu retiro requiere revisión de tesorería. Tu saldo sigue disponible. '
            f'Referencia {ref}.')
