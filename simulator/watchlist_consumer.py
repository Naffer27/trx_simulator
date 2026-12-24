"""Bounded read-only snapshots; retain feeds without subscribing to tick queues.

The trading engine still receives every event. This display stream samples the
latest validated quotes once a second instead of queuing all 27 instruments.
"""
import asyncio
import logging
import math
import time
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from channels.db import database_sync_to_async
from market_data.feeds import get_feed_manager, _validate_quote_values
from market_data.symbol_specs import allowed_symbols
from . import commercial_pricing, dynamic_spread, crypto_runtime
from .spread_engine import broker_price, _get_config as _get_spread_config

log = logging.getLogger(__name__)

def display_quote(account, event):
    symbol=event['symbol']; bid=float(event['bid']); ask=float(event['ask']); stamp=float(event['time'])
    if event.get('source') in (None,'','sim') or not math.isfinite(stamp) or not 0 <= time.time()-stamp <= 15:
        return None
    if not _validate_quote_values(symbol,bid,ask): return None
    fields=account['commercial_pricing_fields']
    if crypto_runtime.opening_terms(account,symbol):
        from .crypto_spread import quote_context
        q=quote_context(symbol,{'bid':bid,'ask':ask,'time':stamp,'source':event['source']},fields,_get_spread_config(symbol))
        bid,ask=q['executable_bid'],q['executable_ask']
    else:
        profile=commercial_pricing.build_commercial_pricing_profile(fields,symbol)
        bid,ask=broker_price(symbol,bid,ask,markup_pips=profile.spread_markup_pips,
            min_spread_override=profile.min_spread_pips,max_spread_override=profile.max_spread_pips,
            dynamic_inputs=dynamic_spread.build_dynamic_inputs(symbol,profile,stamp))
    return {'type':'tick','symbol':symbol,'bid':bid,'ask':ask,'time':stamp,'source':event['source']}

@database_sync_to_async
def read_account(user_id,account_id):
    from .models import TradingAccount
    obj=TradingAccount.objects.filter(pk=account_id,user_id=user_id).first()
    if obj is None: return None
    from .gold_demo_policy import gold_trading_for_account
    from . import demo_instruments as instruments
    visible = None
    if instruments.demo(obj):
        instruments.bind(obj)
        visible = instruments.visible_symbols(obj, instruments.eligible(obj))
    return {'demo_symbols':visible,'gold_enabled':obj.account_type == 'DEMO' and gold_trading_for_account(obj),
            'currency':obj.currency,'account_type':obj.account_type,'leverage':obj.leverage,
            'commercial_pricing_fields':commercial_pricing.resolve_commercial_pricing_fields(obj)}

class WatchlistConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        self.subscribed=set();self.monitor=None
        user=self.scope.get('user')
        if not user or not user.is_authenticated:
            await self.close(code=4401);return
        self.account=await read_account(user.pk,self.scope['url_route']['kwargs']['account_id'])
        if self.account is None:
            await self.close(code=4403);return
        self.feed=get_feed_manager();self.last_ping=time.monotonic()
        await self.accept()
        self.monitor=asyncio.create_task(self.heartbeat())
        try:
            # Same account-specific catalogue as the chart selector.
            symbols = allowed_symbols()
            if self.account.get('gold_enabled'):
                symbols = symbols | {'XAU/USD'}
            if self.account.get('demo_symbols') is not None:
                symbols = symbols.intersection(self.account['demo_symbols'])
            for symbol in sorted(symbols):
                await self.feed.subscribe(symbol,self.channel_layer,self.channel_name,receive_events=False)
                self.subscribed.add(symbol)
            await self.refresh_quotes()
        except Exception:
            log.exception('Watchlist subscription failed')
            await self.cleanup()
            await self.close(code=1011)

    async def heartbeat(self):
        try:
            while True:
                await asyncio.sleep(1)
                if time.monotonic()-self.last_ping>90:
                    await self.cleanup(cancel_monitor=False)
                    await self.close(code=4408);return
                await self.refresh_quotes()
        except asyncio.CancelledError: pass

    async def refresh_quotes(self):
        for symbol in list(self.subscribed):
            q=self.feed.get_validated_quote(symbol,max_age_seconds=15)
            if q is not None:
                await self.price_tick({'symbol':symbol,'bid':q.bid,'ask':q.ask,'time':q.timestamp,'source':q.source})

    async def receive_json(self,content,**kwargs):
        if isinstance(content,dict) and content.get('action')=='ping':
            self.last_ping=time.monotonic()
        else:
            await self.send_json({'type':'error','code':'read_only_stream'})

    async def price_tick(self,event):
        if event.get('symbol') not in self.subscribed: return
        try: quote=display_quote(self.account,event)
        except (KeyError,ValueError,TypeError,ArithmeticError): return
        if quote: await self.send_json(quote)

    async def price_trade(self,event): pass
    async def candle_update(self,event): pass
    async def candle_kline(self,event): pass

    async def cleanup(self,cancel_monitor=True):
        if cancel_monitor and self.monitor:
            self.monitor.cancel();self.monitor=None
        for symbol in list(self.subscribed):
            try: await self.feed.unsubscribe(symbol,self.channel_layer,self.channel_name,receive_events=False)
            finally: self.subscribed.discard(symbol)

    async def disconnect(self,code):
        await self.cleanup()
