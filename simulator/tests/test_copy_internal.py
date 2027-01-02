"""All fixtures are synthetic. The observer never needs a live chart or cash account."""
import asyncio
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch, AsyncMock, MagicMock

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connection, connections
from django.test import TestCase, SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from threading import Thread, Barrier

from simulator.copy_trading import engine as e, quotes, settlement as fees, views as v, worker
from simulator.copy_trading.models import CopyBook, CopyLink, CopyLeg, CopySource, CopyRecord
from simulator.models import TradingAccount, Position, Trade
from .factories import make_user, make_account
from .staff_session import staff_session
from .test_copy_demo import Setup, prices


class Observer(SimpleTestCase):
    def test_read_only_balanced_subscriptions(self):
        async def run():
            feed = AsyncMock()
            held = set()
            for wanted in [{"BTCUSD","invalid"}, {"BTCUSD"}, set(), set()]:
                await quotes.reconcile(feed, None, held, wanted)
            self.assertFalse(held)
            for func in (feed.subscribe,feed.unsubscribe):
                func.assert_awaited_once_with("BTCUSD", None, "copy.prices", receive_events=False)
        asyncio.run(run())

    def test_no_double_release_after_guard_failure(self):
        async def run():
            held = {"BTCUSD"}
            feed = AsyncMock()
            feed.unsubscribe.side_effect = OSError()
            with self.assertRaises(OSError):
                await quotes.reconcile(feed,None,held,set())
            await quotes.reconcile(feed,None,held,set())
            self.assertEqual(feed.unsubscribe.await_count,1)
        asyncio.run(run())

    def test_separate_scopes_and_restricted_symbols(self):
        self.assertNotEqual(quotes.DEMAND,quotes.PROBE)
        self.assertEqual(quotes.requested([None,b"EUR/USD,INVALID,BTCUSD",b"x"*130]),{"EUR/USD","BTCUSD"})
        self.assertFalse(quotes.renew({"FAKE"}))

    def test_shared_watchlist_no_chart(self):
        from market_data.feeds import FeedManager
        async def run():
            feed = FeedManager()
            held = set()
            with patch.object(feed,"_ensure_running"), patch.object(feed,"_stop") as stop:
                await feed.subscribe("EUR/USD",None,"chart",receive_events=False)
                await quotes.reconcile(feed,None,held,{"EUR/USD"})
                self.assertEqual(feed._counts["EUR/USD"],2)
                await quotes.reconcile(feed,None,held,set())
                self.assertEqual(feed._counts["EUR/USD"],1)
                stop.assert_not_called()
        asyncio.run(run())

    def test_no_replacement_on_bad_cache(self):
        with patch.object(quotes.redis,"from_url",side_effect=OSError):
            self.assertFalse(quotes.renew({"EUR/USD"}))
            self.assertFalse(e.marks(["EUR/USD"]))

    def test_quote_lease_over_private_redis(self):
        if not settings.REDIS_URL.startswith("unix:///private/tmp/mb51test_"):
            self.skipTest("Requires an isolated Redis socket")
        with quotes.redis.from_url(settings.REDIS_URL) as client:
            self.assertTrue(quotes.renew(["BTCUSD","bogus"]))
            self.assertTrue(quotes.renew(["ETHUSD"],probe=True))
            self.assertTrue(0 < client.ttl(quotes.PROBE) <= quotes.LEASE)
            self.assertEqual(client.get(quotes.DEMAND),b"BTCUSD")
            feed = AsyncMock()
            async def run():
                with patch("market_data.feeds.get_feed_manager",return_value=feed), patch.object(quotes,"get_channel_layer"), \
                        patch.object(quotes.asyncio,"sleep",side_effect=asyncio.CancelledError):
                    with self.assertRaises(asyncio.CancelledError):
                        await quotes.watch()
            asyncio.run(run())
            self.assertEqual([c.args[0] for c in feed.subscribe.await_args_list],["BTCUSD","ETHUSD"])
            client.delete(quotes.PROBE,quotes.DEMAND)


class Scenarios(Setup,TestCase):
    def test_trader_exit_gap(self):
        self.start_copy()
        p = self.signal()
        self.cycle()
        p.delete()
        for _ in range(3):
            e.sync_one(self.book.pk,{})
        self.assertTrue(CopyLeg.objects.get().closing)
        self.assertEqual(CopyRecord.objects.filter(action="Cierre pendiente").count(),1)
        self.cycle()
        self.assertEqual(CopyRecord.objects.get(action="Cierre").detail,"Cierre del trader")
        self.assertEqual(CopyLeg.objects.get().reason,"Cierre del trader")

    def test_investor_exit_gap(self):
        self.start_copy()
        self.signal()
        self.cycle()
        v.investor(self.user,{"action":"exit","leg":str(CopyLeg.objects.get().pk)})
        e.sync_one(self.book.pk,{})
        self.cycle()
        self.assertEqual(CopyLeg.objects.get().reason,"Salida solicitada")

    def test_partial_risk_then_recovery(self):
        self.start_copy(".1")
        self.link.sizes={"EUR/USD":"0.1","GBP/USD":"0.1"}
        self.link.save()
        self.signal()
        self.signal(symbol="GBP/USD")
        q=prices()
        q["GBP/USD"]=q["EUR/USD"]
        e.sync_one(self.book.pk,q)
        self.assertEqual(CopyLeg.objects.filter(state="open").count(),2)
        self.cycle("0.85","0.8501")
        self.assertTrue(self.book.halted)
        self.assertFalse(self.link.active)
        pending=CopyLeg.objects.get(state="open")
        self.assertTrue(pending.closing)
        self.assertIn("GBP/USD",CopyRecord.objects.get(action="Freno de riesgo").detail)
        self.assertEqual(CopyLeg.objects.get(state="closed").reason,"Límite de cuenta")
        e.sync_one(self.book.pk,{"GBP/USD":prices()["EUR/USD"]})
        self.assertEqual(CopyLeg.objects.filter(state="closed",reason="Límite de cuenta").count(),2)
        self.assertEqual(CopyRecord.objects.filter(action="Freno de riesgo").count(),1)

    def test_gap_blocks_new_exposure_until_recovery(self):
        self.start_copy()
        self.signal()
        self.cycle()
        self.link.sizes={"EUR/USD":"0.02","GBP/USD":"0.02"}
        self.link.save()
        self.signal(symbol="GBP/USD")
        e.sync_one(self.book.pk,{"GBP/USD":prices()["EUR/USD"]})
        self.assertEqual(CopyLeg.objects.get(state="skipped").symbol,"GBP/USD")
        self.assertContains(self.client.get(self.home),"Falta precio de EUR/USD")
        self.cycle()
        self.assertFalse(self.book.halted)
        self.assertEqual(CopyLeg.objects.get(state="open").reason,"")

    def test_no_late_fill(self):
        self.start_copy()
        self.signal().delete()
        self.cycle()
        self.cycle()
        leg=CopyLeg.objects.get()
        self.assertEqual(leg.state,"skipped")
        self.assertIn("Cerrada antes",leg.reason)
        self.assertEqual(self.book.balance,self.book.initial)

    def test_active_then_paused_still_needs_open_quotes(self):
        self.start_copy()
        self.signal()
        self.cycle()
        v.investor(self.user,{"action":"pause","link":str(self.link.pk)})
        accounts,ids,wanted=worker.demand()
        self.assertEqual((dict(accounts),ids,wanted),({},{self.book.pk},{"EUR/USD"}))

    def test_fast_event_scan_filters_non_demo(self):
        self.start_copy()
        fake=make_account(user=self.manager,account_type="STANDARD")
        since=timezone.now()
        self.signal(fake)
        self.signal()
        self.assertEqual([account for _,account in worker.signals([fake.pk,self.account.pk],since)],
                         [self.account.pk])
        self.assertFalse(worker.signals([self.account.pk],timezone.now()+timedelta(seconds=1)))

    def test_fast_loop_opens_on_next_poll(self):
        self.start_copy()
        class Stop(Exception): pass
        waits=[]
        def advance(delay):
            waits.append(delay)
            if len(waits)==1:
                self.signal()
            else:
                raise Stop
        with patch.object(worker,"close_old_connections"),patch.object(worker,"sleep",side_effect=advance), \
                patch.object(quotes,"renew",return_value=True), patch.object(e,"marks",side_effect=lambda _:prices()):
            with self.assertRaises(Stop):
                worker.run()
        self.assertLessEqual(waits[0],.25)
        self.assertEqual(CopyLeg.objects.get().state,"open")

    def test_stale_or_unaccepted_policy(self):
        v.supervise(self.owner,dict(action="share",current="0",money_pct="30"))
        with self.assertRaises(ValueError):
            v.investor(self.manager,self.apply)
        with self.assertRaises(ValueError):
            v.supervise(self.owner,dict(action="share",current="0",money_pct="0"))
        for bad in ["-1","101","40.5","abc"]:
            with self.assertRaises(ValueError):
                v.supervise(self.owner,dict(action="share",current="30",money_pct=bad))
        self.assertFalse(CopySource.objects.exists())
        with self.assertRaises(PermissionDenied):
            v.supervise(self.manager,dict(action="share",current="30",money_pct="0"))

    def test_legacy_no_reprice(self):
        self.start_copy()
        CopyRecord.objects.filter(action=fees.POLICY,source=self.src.pk).delete()
        v.supervise(self.owner,dict(action="share",current="0",money_pct="35"))
        p=self.signal()
        self.cycle()
        p.delete()
        self.cycle("1.1011","1.1012")
        self.assertEqual(fees.totals(),(D(".40"),0))

    def test_half_cent_and_limits(self):
        for n in range(101):
            for raw in ("0.01","2.71","230.11"):
                amount=D(raw)
                parts=fees.split(amount,n)
                self.assertEqual(sum(parts),amount)
                self.assertGreaterEqual(min(parts),0)
        self.assertEqual(fees.split(D(".01"),50),(D("0"),D(".01")))

    def test_split_cents_only_at_final_exit(self):
        v.supervise(self.owner,dict(action="share",current="0",money_pct="25"))
        self.apply["money_pct"]="25"
        self.start_copy()
        p=self.signal()
        self.cycle()
        v.supervise(self.owner,dict(action="share",current="25",money_pct="55"))
        p.qty=D(".5")
        p.save()
        self.cycle("1.1011","1.1012")
        self.assertEqual(fees.totals(),(0,0))
        p.delete()
        for _ in range(3):
            self.cycle("1.1011","1.1012")
        self.assertEqual(fees.totals(),(D(".30"),D(".10")))
        self.assertEqual(self.book.balance,D("10001.60"))
        self.assertEqual(self.link.fees,D(".40"))
        self.assertContains(self.client.get(self.profile),"recibe el 25 %")

    @override_settings(STAFF_ACCESS_ENFORCED=True,TOTP_STAFF_REQUIRED=True)
    def test_owner_control_and_readonly_metrics(self):
        staff_session(self.client,self.owner)
        self.client.post(self.admin,{"action":"share","money_pct":"23","current":"0"})
        self.assertEqual(fees.policy(),23)
        self.assertContains(self.client.get(self.admin),'name="money_pct"')
        for url in (self.ops,self.metrics):
            response=self.client.get(url)
            self.assertContains(response,"Precios de Copy")
            self.assertNotContains(response,'name="money_pct"')
            self.assertNotContains(response,'value="prices"')
            self.assertEqual(self.client.post(url,{"action":"prices"}).status_code,405)
        with patch.object(quotes,"renew",return_value=True) as probe:
            self.client.post(self.admin,{"action":"prices"})
            probe.assert_called_once_with(e.SYMBOLS,probe=True)


class ConcurrentBooks(Setup,TransactionTestCase):
    def test_concurrent_followers_exact_totals_and_no_duplicate_credit(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL")
        v.supervise(self.owner,dict(action="share",current="0",money_pct="25"))
        self.apply["money_pct"]="25"
        self.start_copy()
        other=make_account(user=make_user(),account_type="DEMO")
        v.investor(other.user,dict(self.apply,alias="Segunda",account=str(other.pk)))
        source=CopySource.objects.get(account=other.pk)
        v.supervise(self.owner,dict(action="approve",source=str(source.pk),version=str(source.version)))
        source.refresh_from_db()
        followers=[self.user,make_user(),make_user(),make_user()]
        for person in followers:
            if person != self.user:
                v.investor(person,self.start)
                v.investor(person,self.follow)
            v.investor(person,dict(self.follow,source=str(source.pk),version=str(source.version)))
        books=list(CopyBook.objects.values_list("pk",flat=True))
        before=list(TradingAccount.objects.order_by("pk").values_list("pk","balance"))
        a,b=self.signal(),self.signal(other)
        def concurrent(marks):
            start=Barrier(len(books)*2)
            errors=[]
            def sync(pk):
                try:
                    start.wait(timeout=8)
                    e.sync_one(pk,marks)
                except Exception as exc:
                    errors.append(repr(exc))
                finally:
                    connections.close_all()
            threads=[Thread(target=sync,args=(book,)) for book in books*2]
            for thread in threads: thread.start()
            for thread in threads: thread.join(timeout=15)
            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertFalse(errors)
        concurrent(prices())
        self.assertEqual(CopyLeg.objects.filter(state="open").count(),8)
        a.delete()
        b.delete()
        concurrent(prices("1.1011","1.1012"))
        self.assertEqual(CopyLeg.objects.filter(state="closed").count(),8)
        self.assertEqual(CopyRecord.objects.filter(action="Cierre").count(),8)
        self.assertEqual(fees.totals(),(D("2.40"),D(".80")))
        self.assertEqual(fees.totals(self.src.pk),(D("1.20"),D(".40")))
        self.assertEqual(CopyBook.objects.filter(balance=D("10003.20")).count(),4)
        self.assertEqual(sum(CopyBook.objects.values_list("balance",flat=True))+sum(fees.totals()),D("40016"))
        self.assertEqual(before,list(TradingAccount.objects.order_by("pk").values_list("pk","balance")))
        self.assertFalse(Position.objects.exists())
        self.assertFalse(Trade.objects.exists())
