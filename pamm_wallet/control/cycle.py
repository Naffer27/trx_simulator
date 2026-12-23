"""A deterministic run from an empty rehearsal through the last participant's exit."""
from decimal import Decimal
from uuid import uuid4

from django.conf import settings

from simulator.models import Wallet, WalletTransaction, BrokerLedger
from .reconcile import check, inspect_close
from .. import services
from ..persistent import new_passwords
from ..rehearsal import seed
from ..venue_rehearsal import rehearse


def run():
    services.local_only()
    check(not Wallet.objects.exists() and not BrokerLedger.objects.exists()
          and settings.PAMM_REHEARSAL_ADAPTER_FACTORY == 'pamm_wallet.fictitious_venue.make_venue'
          and not settings.PAMM_CERTIFICATION_ADAPTERS, 'Se requiere un ensayo ficticio vacío.')
    pool, users = seed(new_passwords())
    pool.master_contracts.create(master=pool.master, share_percent='62.50', from_period=2,
                                 author=users['revisor'], reference='ensayo-interno')
    blocked = ['pending', 'rejected', 'offline', 'mismatch']
    for scenario in blocked:
        result = rehearse(pool.execution_account, 2, pool.equity, scenario)
        check(result.valuation is None and result.reason, 'Extracto incompleto aceptado.')
    trace = []
    changes = ('-0.08', '0.10', '0', '-0.023', '0.037', '0.004')
    pnl = Decimal('0.00')
    for number in range(2, 63):
        if number in (2, 5, 11, 27):
            services.request_movement(pool.pk, users['inversor-c'], number, 'aporte', '499.99', uuid4())
        if number % 10 == 0:
            services.request_movement(pool.pk, users['inversor-b'], number, 'rescate', '12.35', uuid4())
        if number == 62:
            for name in ('inversor-a', 'inversor-b', 'inversor-c', 'master'):
                services.request_movement(pool.pk, users[name], number, 'rescate', 100, uuid4())
        change = Decimal(changes[(number - 2) % len(changes)]) if number < 62 else Decimal(0)
        gain = (pool.equity * change).quantize(Decimal('.01'))
        pnl += gain
        gross = pool.equity + gain
        services.prepare(pool.pk, users['operador'], number, gross, gross)
        signed = services.approve(pool.pk, users['revisor'], number)
        count = WalletTransaction.objects.count()
        repeated = services.approve(pool.pk, users['revisor'], number)
        check(signed.pk == repeated.pk and count == WalletTransaction.objects.count(), 'Se duplicó el abono.')
        pool.refresh_from_db()
        status, detail = inspect_close(pool, signed)
        check(status == 'ok', detail)
        wallets = sum(Wallet.objects.values_list('available_balance', flat=True), Decimal('0.00'))
        revenue = sum(BrokerLedger.objects.values_list('amount', flat=True), Decimal('0.00'))
        delta = pool.equity + wallets + revenue - (18000 + pnl)
        check(delta == 0, 'El patrimonio global no conserva los flujos.')
        report = signed.statement
        trace.append(dict(period=number, pnl=str(gain), gross=report['gross'], fee=report['fee'],
                          deposits=report['deposits'], withdrawals=report['withdrawals'],
                          equity=report['equity'], difference=str(delta)))
    check(pool.equity == 0 and not pool.lots.exists(), 'Quedaron unidades tras la salida total.')
    return dict(scope='PAMM · ensayo ficticio', currency='USD', periods=trace, blocked=blocked,
                initial='18000.00', pnl=str(pnl), wallets=str(wallets), revenue=str(revenue),
                remaining=str(pool.equity), difference=str(delta))
