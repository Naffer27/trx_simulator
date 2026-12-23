import json, os, sys, secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from unittest.mock import patch
from decimal import Decimal as D
root=Path(__file__).resolve().parent
sys.path.insert(0,str(root/'app'))
os.environ['DJANGO_SETTINGS_MODULE']='pamm_wallet.settings'
def isolated(event,args):
    if event in {'socket.connect','socket.sendto','socket.getaddrinfo'}:
        raise OSError('Prueba de distribución sin red')
sys.addaudithook(isolated)
from django.conf import settings
tmp=TemporaryDirectory(prefix='mb-jornada-')
directory=Path(tmp.name).resolve()
settings.PAMM_LOCAL_DATABASE_DIR=directory
# Synthetic ECN fixture in the temporary SQLite database only.
settings.PAMM_NATIVE_MASTER_PRODUCT='real-ecn'
settings.DATABASES['default']['NAME']=str(directory/'pamm.sqlite3')
import django
django.setup()
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, override_settings
from django.utils import timezone
from pamm_wallet import services, daily_offers
from pamm_wallet.fund_catalog import personal_wallet, wallet_summary
from pamm_wallet.models import FundOffer, ClientFeeRule
from simulator.models import AccountProduct,WalletTransaction,LedgerEntry,Trade,BrokerLedger,Position
from simulator.wallet_ledger import credit_wallet, reconcile_wallet
call_command('migrate',verbosity=0,interactive=False)
prod=json.loads((root/'product.json').read_text())
prod['allowed_symbols']=['EURUSD']
AccountProduct.objects.create(**prod)
User=get_user_model()
trader, a, b, treasury=[User.objects.create_user('qa-'+n) for n in ('gestor','inversor-a','inversor-b','tesoreria')]
wm,wa,wb,wt=[personal_wallet(u) for u in (trader,a,b,treasury)]
for w in (wa,wb):
    credit_wallet(w.pk,D('1000'),WalletTransaction.TX_BONUS,note='Saldo ficticio inicial')
ref=uuid4()
client=Client(HTTP_HOST='localhost');client.force_login(trader)
endpoint=f'/pamm/ofertas/{ref}/'
token=secrets.token_urlsafe(40)
(directory/'staff-web.json').write_text(json.dumps({'contracts':token}))
tz=ZoneInfo('America/New_York')
opening=datetime(2026,12,9,9,tzinfo=tz)
def accepted(response):
    assert response.status_code==200,response.content[:300]
    return response.json()
with patch('django.utils.timezone.now',return_value=opening):
    proposal=accepted(client.post(endpoint,dict(action='submit',version=0,name='Cierre a Wallet',description='Prueba de liquidación en USD ficticios',fee=20,minimum=100,symbols=['EUR/USD'],risk='Medio',visibility='public',redemption='close',profit_mode='wallet')))
    assert proposal['terms']['profit_mode']=='wallet'
    accepted(Client(HTTP_HOST='localhost').post('/integracion/ofertas/',dict(reference=ref,version=1,decision='approve',share=50),HTTP_AUTHORIZATION='Bearer '+token))
    accepted(client.post(endpoint,dict(action='open',version=2)))
pool=FundOffer.objects.get(pk=ref).pool
native=pool.trading_account
def deposit(user,w,t):
    with patch('django.utils.timezone.now',return_value=t):
        pool.members.add(w)
        terms,personal=ClientFeeRule.effective_terms(pool,w.pk)
        services.request_movement(pool.pk,user,pool.next_period,'aporte',D('1000'),uuid4(),accepted_version=terms.pk if terms else 0,accepted_client_fee=personal.pk if personal else 0)
def fill(value, t):
    # Realized execution fixtures, reconciled with the native account ledger.
    with patch('django.utils.timezone.now',return_value=t):
        native.refresh_from_db()
        trade=Trade.objects.create(account=native,symbol='EUR/USD',trade_type='BUY',lot_size=1,entry_price='1.11000',exit_price=D('1.11000')+value/100000,profit_loss=value,opened_at=t-timedelta(minutes=1),closed_at=t)
        native.balance+=value;native.equity=native.balance;native.save(update_fields=['balance','equity'])
        native.ledger.create(event_type=LedgerEntry.EV_REALIZED,amount=value,balance_after=native.balance,meta={'trade_id':trade.pk})
def closing(t):
    with patch('django.utils.timezone.now',return_value=t):
        previous=pool.periods.count()
        daily_offers.run_due()
        assert pool.periods.count()==previous+1, list(pool.dailycloseissue_set.values('reason')) if hasattr(pool,'dailycloseissue_set') else 'Falta el cierre automático'
        assert not daily_offers.close_one(pool.pk,now=t)
    pool.refresh_from_db();native.refresh_from_db()
    from pamm_wallet.control.reconcile import inspect_close
    review=inspect_close(pool,pool.periods.get(number=pool.next_period-1))
    assert review[0]=='ok',review
    assert pool.equity==native.equity
    assert all(reconcile_wallet(w.pk)['ok'] for w in (wa,wb,wm,wt))
    return [D(wallet_summary(u)['available']) for u in (a,b,trader,treasury)]
deposit(a,wa,opening+timedelta(minutes=5))
fill(D('100.00'),opening+timedelta(hours=1))
deposit(b,wb,opening+timedelta(hours=2))
fill(D('260.00'),opening+timedelta(hours=3))
fill(D('-50.00'),opening+timedelta(hours=4))
end=opening.replace(hour=17)
assert not daily_offers.close_one(pool.pk,now=end-timedelta(seconds=1))
assert not pool.periods.exists()
with patch('pamm_wallet.wallet_distribution.credit_wallet',side_effect=ValueError('Fallo de abono simulado')), patch('django.utils.timezone.now',return_value=end):
    try:
        daily_offers.close_one(pool.pk,now=end)
    except ValueError as ex:
        assert 'simulado' in str(ex)
    else:
        raise AssertionError('No se detectó el fallo simulado')
    assert not pool.periods.exists()
    assert not BrokerLedger.objects.filter(revenue_type=BrokerLedger.REV_PAMM_SUCCESS_FEE).exists()
    assert all(D(wallet_summary(u)['available'])==0 for u in (a,b,trader,treasury))
balances=closing(end)
assert balances==[D('168'),D('80'),D('31'),D('0')], balances
assert native.balance==D('2000')
assert all(wallet_summary(u)['has_profit_credit'] for u in (a,b,trader))
assert not wallet_summary(treasury)['has_profit_credit']
broker=BrokerLedger.objects.get(revenue_type=BrokerLedger.REV_PAMM_SUCCESS_FEE)
assert broker.amount==D('31')
trace={'ganancia_realizada':'310.00','wallet_inversor_A':str(balances[0]),'wallet_inversor_B':str(balances[1]),'wallet_trader':str(balances[2]),'libro_broker':str(broker.amount),'maestra':str(native.balance)}
signed=pool.periods.get(number=1)
book=signed.statement
receipt={
    'entorno':'Copia local aislada. USD ficticios.',
    'corte_nueva_york':signed.valued_at.astimezone(tz).isoformat(),
    'zona':tz.key,
    'resultado_operaciones':[str(x) for x in native.trade_set.order_by('closed_at').values_list('profit_loss',flat=True)],
    'saldo_antes_del_reparto':str(signed.gross),'saldo_despues_del_reparto':str(pool.equity),
    'comision_total':book['fee'],'porcentaje_de_la_comision_para_el_trader':book['master_share'],
    'movimientos':[
        {'destino':'Wallet cliente A','asiento':book['profit_entries'][str(wa.pk)],'usd':str(balances[0])},
        {'destino':'Wallet cliente B','asiento':book['profit_entries'][str(wb.pk)],'usd':str(balances[1])},
        {'destino':'Wallet trader','asiento':signed.fee_entry_id,'usd':str(signed.fee_entry.amount)},
        {'destino':'Libro del bróker','asiento':signed.broker_fee_entry_id,'usd':str(broker.amount)}
    ],
    'diferencia_usd':str(signed.gross-pool.equity-sum(balances)-broker.amount)}
assert D(receipt['diferencia_usd'])==0
assert BrokerLedger.objects.filter(revenue_type=BrokerLedger.REV_PAMM_SUCCESS_FEE).count()==1
for delta,pl in [(1,-100),(2,100),(3,0)]:
    fill(D(pl),end+timedelta(days=delta,hours=-1))
    assert closing(end+timedelta(days=delta))==balances
assert native.balance==D('2000')
print(json.dumps(trace,ensure_ascii=False))
print('Abono completo, ingreso intradía, pérdida, recuperación, cero, reintento y reversión atómica verificados.')

# A trade remains open over two cutoffs. Realized and floating dollars must be distinguishable.
day4=end+timedelta(days=4)
with patch('django.utils.timezone.now',return_value=day4-timedelta(hours=2)):
    pos=Position.objects.create(account=native,symbol='EUR/USD',side='BUY',qty=D('.10'),avg_price=D('1.10000'))
with patch('pamm_wallet.native_marks.sides',return_value=(D('1.12000'),D('1.12001'))):
    assert closing(day4)==balances
    assert native.balance==D('2000') and native.equity==D('2200')
    fill(D('100.00'),day4+timedelta(hours=23))
    mixed=closing(day4+timedelta(days=1))
    assert mixed==[D('208'),D('120'),D('41'),D('0')], mixed
    assert native.balance==D('2000') and native.equity==D('2200')
pos.delete()
fill(D('200'),day4+timedelta(days=2,hours=-1))
paid=closing(day4+timedelta(days=2))
assert paid==[D('288'),D('200'),D('61'),D('0')], paid
assert native.balance==native.equity==D('2000')
print('Posición abierta +200,00 sin abono; con +100,00 realizados se reparten 80,00 a clientes, 10,00 al trader y 10,00 al libro del bróker. Al realizar los 200,00 se reparten en el siguiente corte.')

# Redeeming at the same close must not pay twice the profit included in the redemption.
last=day4+timedelta(days=3)
with patch('django.utils.timezone.now',return_value=last-timedelta(hours=2)):
    request=services.request_movement(pool.pk,a,pool.next_period,'rescate',D('50'),uuid4())
fill(D('100'),last-timedelta(hours=1))
after=closing(last)
request.refresh_from_db()
assert request.entry.amount==D('520')
assert after==[D('828'),D('240'),D('71'),D('0')],after
assert native.balance==D('1500')
print('Rescate parcial y abono en el mismo cierre: 520,00 de rescate y 20,00 de ganancia adicional al cliente A; su capital restante es 500,00.')

small=last+timedelta(days=1)
fill(D('.01'),small-timedelta(hours=1))
after_cent=closing(small)
assert sum(after_cent)-sum(after)==D('.01')
assert native.balance==D('1500')
print('Un centavo de ganancia se distribuyó una sola vez.')

exit_day=small+timedelta(days=1)
with patch('django.utils.timezone.now',return_value=exit_day-timedelta(hours=2)):
    pos=Position.objects.create(account=native,symbol='EUR/USD',side='BUY',qty=D('.10'),avg_price=D('1.10000'))
    exit_all=services.request_movement(pool.pk,a,pool.next_period,'rescate',D('100'),uuid4())
with patch('pamm_wallet.native_marks.sides',return_value=(D('1.11500'),D('1.11501'))):
    at_exit=closing(exit_day)
    exit_all.refresh_from_db()
    assert exit_all.entry.amount==D('540'),exit_all.entry.amount
    assert native.equity==D('1100') and native.balance==D('950')
    assert at_exit[1]==after_cent[1]
    assert closing(exit_day+timedelta(days=1))==at_exit
pos.delete()
fill(D('150'),exit_day+timedelta(days=2,hours=-1))
after_exit=closing(exit_day+timedelta(days=2))
assert after_exit[1]-at_exit[1]==D('80')
assert native.balance==D('1000')
print('Rescate total con una posición abierta: el inversor saliente cobra 540,00; al liquidar la posición el restante recibe solo los 80,00 netos que ganó.')
(root/'comprobante.json').write_text(json.dumps(receipt,indent=2,ensure_ascii=False)+'\n')

# A legacy period did not record the allocation currency keys for per-lot checks.
from pamm_wallet.participation import Ownership
from pamm_wallet.wallet_distribution import check_native_cash
from django.db import connection,transaction
early=pool.movements.filter(kind="aporte").order_by("pk").first()
early.participation.pop("lot_id",None)
early.save(update_fields=["participation"])
assert Ownership(pool, [], by_lot=True).latest
native.refresh_from_db()
with transaction.atomic():
    last_entry=native.ledger.order_by("-pk").first()
    with connection.cursor() as cursor:
        cursor.execute("UPDATE simulator_tradingaccount SET balance=balance+0.002 WHERE id=%s",[native.pk])
        cursor.execute("UPDATE simulator_ledgerentry SET balance_after=balance_after+0.002 WHERE id=%s",[last_entry.pk])
    native.refresh_from_db()
    assert abs(D(check_native_cash(native)["subcent_difference"]))<D(".01")
    with connection.cursor() as cursor:
        cursor.execute("UPDATE simulator_ledgerentry SET amount=amount+0.01 WHERE id=%s",[last_entry.pk])
    try:
        check_native_cash(native)
    except ValueError as error:
        assert "libro" in str(error)
    else:
        raise AssertionError("No se detuvo la diferencia al centavo")
    transaction.set_rollback(True)
print("Aportes históricos, conciliación subcentavo y bloqueo si cambia el saldo al centavo verificados.")
