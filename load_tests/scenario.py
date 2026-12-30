"""Entry point run only by isolated.py. Any incomplete step fails the exercise."""
import asyncio
from collections import defaultdict
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal
import json
import hashlib
import logging
import math
import os
from pathlib import Path
import resource
import secrets
import sys
import time
from unittest.mock import patch

if __name__ != '__main__' or os.getenv('DJANGO_SETTINGS_MODULE') != 'settings44' or sys.flags.optimize:
    raise RuntimeError('Ejecuta isolated.py en la copia')

import settings44  # noqa: F401  # install the isolation guard before application imports
import django
django.setup()
from celery import Celery
from celery.contrib.testing.worker import start_worker
from channels.testing import HttpCommunicator, WebsocketCommunicator
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.db.backends.utils import CursorWrapper
from django.test import Client
from redis import Redis
from simulator.models import TradingAccount, Position, PendingOrder, Trade, Wallet, WalletTransaction
from simulator.book_b_reporting import ledger_trace
from simulator.tests.factories import make_user, make_account, make_wallet
from simulator.broker_pnl import calculate_broker_pnl
from market_data.feeds import get_feed_manager
from market_data.contracts import OrderPolicy
from trx_simulator.asgi import application

SYMBOL = 'EUR/USD'
feed = get_feed_manager()
redis = Redis.from_url(settings.REDIS_URL)
clock = time.perf_counter
metrics = defaultdict(list)
worker = Celery('probe44', broker='memory://', backend='cache+memory://', fixups=[], set_as_current=False)
worker.conf.update(task_default_queue='probe44', broker_transport_options={'polling_interval': .05},
                   worker_hijack_root_logger=False, worker_enable_remote_control=False)

@worker.task(name='probe44.echo', shared=False)
def echo(token):
    return token


def check_queue():
    start=clock()
    key=secrets.token_hex(6)
    pending=echo.delay(key)
    assert pending.get(timeout=8,interval=.02,disable_sync_subtasks=False)==key
    pending.forget()
    record('queue',start)



def record(key, start):
    metrics[key].append((clock()-start)*1000)


def summary(values):
    values=sorted(values)
    return [len(values)] + [round(values[math.ceil(len(values)*q)-1],2) for q in (.5,.95,.99,1)]


def synthetic_price(index):
    bid = 1.1 + (index % 7)*0.00001
    ask = bid + .0001
    now = time.time()
    with feed._lock:
        feed._price_ts[SYMBOL] = now
        feed._price_source[SYMBOL] = 'laboratorio'
        feed._bids[SYMBOL], feed._asks[SYMBOL] = bid, ask
        feed._prices[SYMBOL] = (bid+ask)/2
    return dict(type='price.tick', symbol=SYMBOL, mid=(bid+ask)/2, bid=bid, ask=ask,
                time=now, source='laboratorio')


def create(i):
    key=secrets.token_urlsafe(24)
    user=make_user(username='synthetic44_'+str(i), password=key)
    account=make_account(user=user,account_type='DEMO',balance=Decimal(10000+i))
    make_wallet(user=user,initial_balance=Decimal(i+1))
    client=Client(enforce_csrf_checks=True, REMOTE_ADDR='192.0.2.'+str(i+1))
    start=clock()
    assert client.get('/login/').status_code==200
    r=client.post('/login/',{'username':user.username,'password':key,
        'csrfmiddlewaretoken':client.cookies['csrftoken'].value})
    assert r.status_code==302 and r.url=='/home/' and client.session.get('_auth_user_id')==str(user.pk), (r.status_code,getattr(r,'url',''))
    record('login',start)
    token=client.cookies[settings.SESSION_COOKIE_NAME].value
    headers=[(b'host',b'testserver'),(b'cookie',(settings.SESSION_COOKIE_NAME+'='+token).encode()),(b'origin',b'http://testserver')]
    return account.pk,i,headers


async def receive(ws,kind):
    async with asyncio.timeout(20):
        for _ in range(128):
            m=await ws.receive_json_from(timeout=18)
            if m.get('type')==kind:
                return m
            if m.get('type') in ('warn','error','order_rejected','error_pending'):
                raise AssertionError((kind,m.get('code'),m.get('message')))
    raise AssertionError(kind)


async def connect(user,retry=False):
    pk,i,headers=user
    t=clock()
    ws=WebsocketCommunicator(application,f'/ws/trading/{pk}/?tf=15m',headers=headers)
    assert (await ws.connect(timeout=18))[0]
    snap=await receive(ws,'account:update')
    assert Decimal(str(snap['balance']))==Decimal(10000+i) + (Decimal(str(retry)) if retry is not False else Decimal(0))
    msg=await receive(ws,'ack')
    assert msg['action']=='connected' and msg['timeframe']=='15m'
    record('reconnect' if retry is not False else 'ready',t)
    view=WebsocketCommunicator(application,f'/ws/watchlist/{pk}/',headers=headers)
    assert (await view.connect(timeout=18))[0]
    tick=await receive(view,'tick')
    assert tick['symbol']==SYMBOL and tick['ask']>=tick['bid']
    record('watch',t)
    return ws,view


async def web(user,path):
    pk,i,headers=user
    t=clock()
    http=HttpCommunicator(application,'GET',path,headers=headers)
    r=await http.get_response(timeout=20)
    await http.wait(timeout=10)
    assert r['status']==200,(path,r['status'])
    if 'wallet' in path:
        assert Decimal(json.loads(r['body'])['balance'])==i+1
        record('wallet',t)
    else:
        assert b'<html' in r['body'].lower() and b'logout' in r['body'].lower()
        record('history',t)


async def send(ws,action,response,**params):
    t=clock()
    await ws.send_json_to(dict(action=action,**params))
    result=await receive(ws,response)
    record('retry' if response=='warn' else action,t)
    return result


async def orders(ws):
    args=dict(symbol=SYMBOL,side='buy',qty=.01)
    limit=await send(ws,'order:pending:new','order_pending_new',**args,order_type='limit',trigger_price=1.08)
    cancelled=await send(ws,'order:pending:cancel','order_pending_cancel',id=limit['id'])
    assert cancelled['id']==limit['id']
    start=clock()
    await ws.send_json_to(dict(action='order:new',type='market',**args))
    accepted=await receive(ws,'order_ack')
    fill=await receive(ws,'order_fill')
    assert fill['order_id']==accepted['order_id'] and fill['symbol']==SYMBOL and accepted['status']=='accepted'
    record('open',start)
    return fill['order_id'],limit['id']


async def close(ws,ids):
    closed=await send(ws,'order:close','order_close',id=ids[0])
    assert closed['id']==ids[0] and not closed['partial']
    warn=await send(ws,'order:close','warn',id=ids[0])
    assert warn['message']=='order_close_not_found'
    return closed['trade_id'],closed['realized_pnl']


async def tick(ws,stamp,start):
    t=await receive(ws,'tick')
    assert t['symbol']==SYMBOL and t['time']==stamp and 0<t['bid']<=t['ask']
    record('tick',start)


async def scenario(users,hold):
    async def batch(fn, *cols):
        return await asyncio.gather(*(fn(*args) for args in zip(*cols,strict=True)))
    async def disconnect():
        await asyncio.gather(*(s.disconnect(timeout=20) for s in [*sockets,*views]))
    async def publish(index):
        msg=synthetic_price(index)
        t=clock()
        await get_channel_layer().group_send(feed.group_for(SYMBOL),msg)
        await asyncio.gather(*(tick(ws,msg['time'],t) for ws in sockets))
    synthetic_price(0)
    sockets,views=zip(*await batch(connect,users))
    await publish(1)
    await batch(web,users,['/history/']*len(users))
    synthetic_price(1)
    ids=await batch(orders,sockets)
    await publish(2)
    closed=await batch(close,sockets,ids)
    await disconnect()
    synthetic_price(3)
    sockets,views=zip(*await batch(connect,users,[x[1] for x in closed]))
    start=clock()
    rounds=0
    while rounds<2 or clock()-start<hold:
        await asyncio.gather(publish(4+rounds),batch(web,users,['/api/wallet-balance/']*len(users)),
                             asyncio.to_thread(check_queue))
        for ws in views:
            await ws.send_json_to({'action':'ping'})
            while not ws.output_queue.empty():
                assert (await ws.receive_json_from(timeout=4))['type']=='tick'
        await asyncio.gather(*(send(ws,'ping','pong') for ws in sockets))
        rounds+=1
        if hold:
            await asyncio.sleep(.5)
            if rounds % 60 == 0:
                print(f'MB44 {len(users)} usuarios, {rounds} ciclos completos, {int(clock()-start)} segundos',flush=True)
    await disconnect()
    await get_channel_layer().close_pools()
    return [(*a,*b) for a,b in zip(ids,closed,strict=True)],rounds,round(clock()-start,2)


def verify(users,ids):
    assert len({x[0] for x in ids})==len(users) and not Position.objects.exists()
    for (pk,i,_),(pid,limit_id,tid,pnl_value) in zip(users,ids,strict=True):
        account=TradingAccount.objects.get(pk=pk,account_type='DEMO')
        trade=Trade.objects.get(account=account,symbol=SYMBOL)
        assert trade.closed_at and trade.lot_size==Decimal('.01') and trade.pk==tid
        assert abs(Decimal(str(pnl_value))-trade.profit_loss)<Decimal('.01')
        assert account.balance == Decimal(10000+i)+trade.profit_loss
        assert PendingOrder.objects.get(account=account,pk=limit_id).status==PendingOrder.CANCELLED
        assert ledger_trace('demo',pk)['final_difference']==0
        w=Wallet.objects.get(user=account.user)
        assert w.available_balance==i+1 and WalletTransaction.objects.filter(wallet=w).count()==1
    pnl=calculate_broker_pnl(account_scope='demo')
    n=TradingAccount.objects.count()
    assert pnl.missing_counterpart_count==0 and pnl.counterpart_entry_count==n
    assert Trade.objects.count()==PendingOrder.objects.count()==n


def execute():
    with connection.cursor() as c:
        c.execute("SELECT oid, inet_server_addr() IS NULL FROM pg_database WHERE datname=current_database()")
        assert c.fetchone()==(int(os.environ['LAB_OID']),True)
        assert not connection.introspection.table_names()
    call_command('migrate',interactive=False,verbosity=0)
    assert not TradingAccount.objects.exists()
    logging.getLogger('simulator').setLevel(logging.ERROR)
    logging.disable(logging.WARNING)
    result={'version':1,'at':datetime.now(timezone.utc).isoformat(),'levels':[],'goal':int(os.environ['LAB_GOAL'])}
    orig=CursorWrapper.execute
    def measured(self,sql,*args,**kwargs):
        start=clock()
        output=orig(self,sql,*args,**kwargs)
        if 'brokerrisklock' in sql.lower() and 'FOR UPDATE' in sql:
            record('lock',start)
        return output
    with start_worker(worker,pool='solo',concurrency=1,perform_ping_check=False,loglevel='ERROR'):
        run_stages(result, measured)


def run_stages(result, measured):
    levels=json.loads(os.environ['LAB_LEVELS'])
    for n in levels:
        metrics.clear()
        start=clock()
        cpu=time.process_time()
        users=[create(i) for i in range(TradingAccount.objects.count(),TradingAccount.objects.count()+n)]
        hold=int(os.environ['LAB_HOLD']) if n==max(levels) else 0
        with ExitStack() as stack:
            stack.enter_context(patch.object(CursorWrapper,'execute',measured))
            stack.enter_context(patch.object(feed,'_ensure_running'))
            stack.enter_context(patch.object(feed,'ensure_position_feed_reconciliation_started'))
            from market_data.sessions.service import evaluate_market_session_for_symbol
            from dataclasses import replace
            session=replace(evaluate_market_session_for_symbol(SYMBOL),order_policy=OrderPolicy.OPEN_NORMAL)
            stack.enter_context(patch('market_data.sessions.service.evaluate_market_session_for_symbol',return_value=session))
            ids,rounds,elapsed=asyncio.run(scenario(users,hold))
        verify(users,ids)
        assert len(metrics['open']) == len(metrics['order:close']) == len(metrics['lock']) == n
        assert redis.ping() and int(redis.get('trx:metrics:ws_connections') or 0)==0
        assert len(metrics['tick']) == n*(rounds+2)
        assert len(metrics['wallet']) == len(metrics['ping']) == n*rounds
        assert len(metrics['queue']) == rounds and len(metrics['watch']) == 2*n
        assert len(metrics) == 15
        assert all(len(v)==n for k,v in metrics.items() if k not in {'watch','wallet','tick','ping','queue'})
        times={k:summary(v) for k,v in metrics.items()}
        duration=clock()-start
        row=dict(n=n,rounds=rounds,hold=elapsed,seconds=round(duration,2),
                 cpu=round((time.process_time()-cpu)*100/duration,1),
                 rss=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/(1048576 if sys.platform=='darwin' else 1024),2),
                 redis=round(redis.info('memory')['used_memory']/1048576,2),
                 verified=len(ids),errors=0,metrics=times)
        print(json.dumps(row),flush=True)
        result['levels'].append(row)
        result['driver']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        assert not result['goal'] or times['open'][2]<=result['goal'], 'p95 de apertura fuera de objetivo'
    (Path(os.environ['HOME'])/'measurements.json').write_text(json.dumps(result,sort_keys=True,indent=2)+'\n')


execute()
