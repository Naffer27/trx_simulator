"""End-to-end fixture for a demo weekend order; no provider, Redis or live DB."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import patch
from django.test import TestCase
from simulator.broker_risk import validate_new_order
from simulator.broker_exposure import calculate_broker_exposure
from simulator.closed_market_valuation import closed_quote
from simulator.fx_conversion import ConversionUnavailable
from simulator.models import LastKnownMarketPrice, Position
from simulator.consumers import TradingConsumer
from .factories import make_account, make_position
from .test_market_price_unavailable_guard import _clear_price, _consumer, _seed_fresh_price

GOLD = 'XAU/USD'
UTC = timezone.utc
FRI = datetime(2026,12,18,21,0,22,tzinfo=UTC)
SUN = datetime(2026,12,20,20,56,22,tzinfo=UTC)


class SessionClock(datetime):
    """One clock for both the session calendar and Django, including reopen."""
    @classmethod
    def now(cls, tz=None):
        from django.utils import timezone as clock
        moment = clock.now()
        return moment.astimezone(tz) if tz is not None else moment.replace(tzinfo=None)


class DemoCase(TestCase):
    def setUp(self):
        self.clock = patch('django.utils.timezone.now', return_value=SUN)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.enterContext(patch("market_data.sessions.service.datetime", SessionClock))
        self.trader = make_account(account_type='DEMO', balance=D('92509.64'))
        self.other = make_account(account_type='DEMO')
        self.pos = make_position(self.other, symbol=GOLD, qty=1, avg_price='2400')
        make_position(self.other, symbol='ETHUSD', qty='.01', avg_price='2300')
        for sym in ('BTCUSD','ETHUSD',GOLD):
            _clear_price(sym)
            self.addCleanup(_clear_price, sym)
        _seed_fresh_price('BTCUSD',46566.65,46567.46)
        _seed_fresh_price('ETHUSD',2299,2301)
        self.row = LastKnownMarketPrice.objects.create(
            symbol=GOLD, source='massive', bid=D('2399.75'), ask=D('2400.25'),
            mid=D('2400'), observed_at=FRI+timedelta(milliseconds=517))

    def order(self, **kwargs):
        values=dict(account_id=self.trader.pk,account_type='DEMO',symbol='BTCUSD',
                    qty=D('0.01'),side='buy',price=D('46567.46'),contract_size=D('1'))
        return validate_new_order(**dict(values,**kwargs))

    def atomic_order(self,acct):
        return TradingConsumer._db_open_position_atomic.__wrapped__(
            _consumer(acct.pk),'BTCUSD','buy',0.01,46567.46,None,None,
            commission=0.0,new_balance=float(acct.balance))

    def test_rejection_without_evidence(self):
        book=calculate_broker_exposure(risk_scope='demo')
        self.assertEqual(book.pricing_coverage_pct,D('50'))
        self.assertEqual(book.stale_or_missing_symbols,[GOLD])
        self.assertEqual(self.order().reason_code,'RISK_PRICING_INCOMPLETE')
        result=self.atomic_order(self.trader)
        self.assertFalse(result['ok'])
        self.assertIn('50.00%',result['message'])
        self.assertFalse(Position.objects.filter(account=self.trader).exists())

from simulator import demo_gold_close as archive
import asyncio
from market_data.feeds import get_feed_manager


class VerifiedCloseTests(DemoCase):
    def setUp(self):
        super().setUp()
        self.enable=patch('market_data.feeds._MASSIVE_ENABLED_SYMBOLS',frozenset({GOLD}))
        self.enable.start()
        self.addCleanup(self.enable.stop)
        self.quote={'participant_timestamp':int(FRI.timestamp())*10**9,
                    'bid_price':self.row.bid, 'ask_price':self.row.ask}
        self.bar={'t':int(FRI.timestamp())//60*60000,'c':self.row.bid}
        self.q={'status':'OK','results':[self.quote]}
        self.b={'status':'OK','ticker':'C:XAUUSD','results':[self.bar]}
        self.end=FRI.replace(hour=22,minute=0,second=0)
        for name,val in [('_proof',None),('_next_try',0.0),('_task',None)]:
            p=patch.object(archive,name,val)
            p.start()
            self.addCleanup(p.stop)

    def load(self):
        with patch.object(archive,'_get',side_effect=[self.q,self.b]) as request:
            asyncio.run(archive._refresh(self.end))
            self.assertEqual(request.call_count,2)
        return archive._proof

    def test_demo_crypto_restores_order_but_no_real_tick_or_balance(self):
        self.assertIsNotNone(self.load())
        before=LastKnownMarketPrice.objects.get(pk=self.row.pk)
        with patch.object(archive,'_get',side_effect=AssertionError('network in order')):
            self.assertTrue(self.order().allowed)
            result=self.atomic_order(self.trader)
        self.assertTrue(result['ok'],result)
        self.assertEqual(Position.objects.filter(account=self.trader,symbol='BTCUSD').count(),1)
        self.assertEqual(Position.objects.filter(symbol=GOLD).count(),1)
        self.row.refresh_from_db()
        self.assertEqual(before.observed_at,self.row.observed_at)
        self.assertEqual(before.updated_at,self.row.updated_at)
        self.assertFalse(get_feed_manager().has_price(GOLD))
        with self.assertRaises(ConversionUnavailable):closed_quote(GOLD)
        self.assertEqual(calculate_broker_exposure(risk_scope='demo').pricing_coverage_pct,D('66.67'))

    def test_atomic_crypto_same_account_and_ask_bid(self):
        self.load()
        self.assertTrue(self.atomic_order(self.other)['ok'])
        self.assertEqual(archive.for_order('DEMO','ETHUSD')['ask'],self.row.ask)

    def test_gross_net_position_limits_remain_in_force(self):
        self.load()
        decision=self.order()
        self.assertTrue(decision.allowed,decision.reason_message)
        self.assertEqual(len(decision.risk_checks),9)
        limits={c.rule:c for c in decision.risk_checks}
        self.assertGreaterEqual(limits['MAX_GROSS_NOTIONAL'].current_value,D('240000'))
        for limit,value in [('MAX_GROSS_NOTIONAL',239999),('MAX_NET_NOTIONAL',239999),
                            ('MAX_POSITION_SIZE_LOTS',D('0.001')),('MAX_OPEN_POSITIONS_BROKER_WIDE',2)]:
            with self.subTest(limit=limit),patch('simulator.broker_risk.'+limit,D(value)):
                d=self.order()
                self.assertFalse(d.allowed)
                self.assertNotEqual(d.reason_code,'RISK_PRICING_INCOMPLETE')
        self.assertFalse(self.order(price=None).allowed)
        self.assertFalse(self.order(contract_size=None).allowed)

    def test_real_and_unrelated_paths_unchanged(self):
        self.load()
        for t in ['ECN','STANDARD','RETAIL','CRYPTO','CHALLENGE','FUNDED',None]:
            self.assertIsNone(archive.for_order(t,'BTCUSD'))
        for s in ['EUR/USD','XAU/USD','XAG/USD','UNKNOWN']:
            self.assertIsNone(archive.for_order('DEMO',s))
        self.assertFalse(self.order(symbol='XAU/USD').allowed)
        real=make_account(account_type='ECN')
        make_position(real,symbol=GOLD,avg_price=2400)
        self.assertEqual(self.order(account_id=real.pk,account_type='ECN').reason_code,'RISK_PRICING_INCOMPLETE')
        self.assertTrue(self.order().allowed)
        self.assertEqual(self.order(account_type='FUNDED').reason_code,'RISK_PRICING_INCOMPLETE')

    def test_no_mixed_or_unknown_pricing(self):
        self.load()
        _clear_price('ETHUSD')
        self.assertFalse(self.order().allowed)
        _seed_fresh_price('ETHUSD',2299,2301)
        make_position(self.other,symbol='EUR/USD')
        self.assertFalse(self.order().allowed)

    def test_old_tampered_and_untrusted_rows(self):
        self.load()
        for attrs in [dict(source='sim'),dict(observed_at=FRI-timedelta(days=7)),
                      dict(observed_at=FRI+timedelta(seconds=61)),dict(bid=D('2399.74')),
                      dict(ask=D('2400.26')),dict(mid=D('2399.80'))]:
            self.row.save()
            LastKnownMarketPrice.objects.filter(pk=self.row.pk).update(**attrs)
            with self.subTest(attrs=attrs):self.assertFalse(self.order().allowed)
        self.row.delete()
        self.assertFalse(self.order().allowed)

    def test_invalid_archive_and_http_failure(self):
        for update in [{'participant_timestamp':0},
                       {'bid_price':2402},{'ask_price':'NaN'},{'ask_price':D('Infinity')},
                       {'participant_timestamp':int(self.end.timestamp())*10**9}]:
            with patch.dict(self.quote,update),patch.object(archive,'_get',return_value=self.q):
                asyncio.run(archive._refresh(self.end))
                self.assertIsNone(archive._proof)
        for change in [dict(ticker='C:XAGUSD'),dict(results=[]),dict(next_url='unexpected'),
                       dict(results=[dict(self.bar,t=self.bar['t']+60000)]),
                       dict(results=[dict(self.bar,c=D('2399.70'))])]:
            with patch.dict(self.b,change):self.assertIsNone(self.load())
        self.load()
        with patch.object(archive,'_get',side_effect=TimeoutError):
            asyncio.run(archive._refresh(self.end))
            self.assertFalse(self.order().allowed)

    def test_reopen_no_stale_carryover_or_weekday(self):
        self.load()
        for when in [FRI,self.end-timedelta(minutes=10),SUN+timedelta(days=7),
                     SUN.replace(hour=23),SUN+timedelta(days=1),SUN+timedelta(minutes=16)]:
            with self.subTest(when=when):
                self.now.return_value=when
                self.assertIsNone(archive.for_order('DEMO','BTCUSD'))
                self.assertFalse(self.order().allowed)
        self.now.return_value=SUN
        self.assertIsNone(archive._weekend_close(FRI-timedelta(days=1)+timedelta(hours=1)))
        self.assertEqual(archive._weekend_close(SUN),self.end)
        self.assertEqual(archive._weekend_close(datetime(2026,7,12,14,tzinfo=UTC)),
                         datetime(2026,7,10,21,tzinfo=UTC))

    def test_deduplicates_and_refreshes_outside_transaction(self):
        async def run():
            with patch.object(archive,'_get',side_effect=[self.q,self.b]) as calls:
                archive.schedule_refresh()
                first=archive._task
                archive.schedule_refresh()
                self.assertIs(first,archive._task)
                await first
                archive.schedule_refresh()
                self.assertEqual(calls.call_count,2)
                self.assertIs(first,archive._task)
        asyncio.run(run())
        self.assertTrue(self.order().allowed)

    def test_evidence_expires_while_the_market_is_still_closed(self):
        self.load()
        self.assertIsNotNone(archive.for_order('DEMO', 'BTCUSD'))
        self.now.return_value = SUN + timedelta(seconds=archive._MAX_AGE)
        self.assertIsNone(archive.for_order('DEMO', 'BTCUSD'))
        self.assertFalse(self.order().allowed)
