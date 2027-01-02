from datetime import timedelta
from decimal import Decimal as D
from threading import Thread, Barrier
from time import time
from unittest.mock import patch
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone
from simulator.copy_trading import engine as e, views as v
from simulator.copy_trading.models import CopyBook, CopySource, CopyRecord, CopyLink, CopyLeg, CopyControl
from simulator.models import TradingAccount, LotExecutionEvent, Trade, Position, OwnerRoot
from simulator.hedge_prices import Mark
from .factories import make_account, make_user
from .staff_session import staff_session
from .test_staff_access import employee


def prices(bid="1.1000",ask="1.1001",age=0):
    return {"EUR/USD":Mark(D(bid),D(ask),time()-age)}


class Setup:
    def setUp(self):
        self.user = make_user()
        self.manager = make_user()
        self.account = make_account(user=self.manager, account_type="DEMO")
        self.owner = make_user(is_staff=True,is_superuser=True)
        OwnerRoot.objects.create(user=self.owner,established_by="test")
        self.home = reverse("simulator:copy_home")
        self.admin = reverse("admin:simulator_copysource_changelist")
        self.ops = reverse("simulator:copy_ops")
        self.metrics = reverse("simulator:copy_metrics")
        self.start = dict(action="create",capital="10000",limit="15")
        self.apply = dict(action="apply",account=str(self.account.pk),alias="Prueba DEMO",style="Swing",fee="20",consent="yes")
        self.client.force_login(self.user)

    def start_copy(self, qty=".02"):
        v.investor(self.manager,self.apply)
        src = CopySource.objects.get()
        v.supervise(self.owner,dict(action="approve",source=str(src.pk),version=str(src.version)))
        src.refresh_from_db()
        self.src = src
        v.investor(self.user,self.start)
        self.book = CopyBook.objects.get()
        self.follow = {"action":"follow","source":str(src.pk),"version":str(src.version),
                       "accepted":"yes","fee":"20","EUR/USD":"0"+qty}
        v.investor(self.user,self.follow)
        self.link = CopyLink.objects.get()
        self.profile = reverse("simulator:copy_profile",args=[src.pk])

    def signal(self, ac=None, side="BUY",symbol="EUR/USD"):
        a = ac or self.account
        pos = Position.objects.create(account=a,symbol=symbol,side=side,qty=D(1),avg_price=D("1.1"))
        LotExecutionEvent.objects.create(account=a,position=pos,symbol=symbol,side=side,qty=D(1),
                                         execution_price=D("1.1"),entry_path="manual_ws",merged=False)
        return pos

    def cycle(self,*args):
        e.sync_one(self.book.pk,prices(*args))
        self.book.refresh_from_db()
        self.link.refresh_from_db()


class Core(Setup,TestCase):
    def test_sidebar_between_pamm_and_create_fund(self):
        make_account(user=self.user, account_type="DEMO")
        response = self.client.get(reverse("simulator:home"), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "simulator/copy_trading/sidebar.html")
        html = response.content.decode()
        menu = html.split('<nav class="sb-nav"', 1)[1].split('</nav>', 1)[0]
        self.assertEqual(html.count('id="nav-copy-trading"'), 1)
        self.assertEqual(html.count(f'href="{self.home}"'), 1)
        section = menu.split(reverse("simulator:pamm_adelanto"), 1)[1]
        siblings = section.split(reverse("simulator:pamm_fondo_crear"), 1)[0]
        self.assertIn(f'href="{self.home}"', siblings)
        self.assertIn('>Copy Trading</span>', siblings)
        self.assertIn('>DEMO</span>', siblings)
        self.assertNotIn('sb-children', siblings)
        self.assertFalse(CopyBook.objects.exists())

    def test_sidebar_for_new_user_and_selected_profile(self):
        response = self.client.get(reverse("simulator:home"), secure=True, follow=True)
        self.assertRedirects(response, reverse("simulator:accounts"))
        self.assertContains(response, f'href="{self.home}"', count=1)
        for suffix in ("", "?example=atlas"):
            page = self.client.get(self.home + suffix, secure=True)
            self.assertTemplateUsed(page, "simulator/copy_trading/home.html")
            self.assertContains(page, 'id="nav-copy-trading"', count=1)
            link = page.content.decode().split('id="nav-copy-trading"', 1)[1].split('>', 1)[0]
            self.assertIn('aria-current="page"', link)
        self.assertFalse(CopyBook.objects.exists())

    def test_initial(self):
        self.assertContains(self.client.get(self.home),"Atlas Capital")
        self.assertContains(self.client.get(self.home+"?example=atlas"),"Solo ilustración")
        self.assertEqual(self.client.get(self.home+"?example=missing").status_code,404)
        self.assertFalse(CopyBook.objects.exists())
        self.assertEqual(Client().get(self.home).status_code,302)

    def test_cannot_use_other_or_real(self):
        other = make_account(account_type="STANDARD",user=self.manager)
        for who,num in ((self.user,self.account.pk),(self.manager,other.pk)):
            c = Client()
            c.force_login(who)
            self.assertEqual(c.post(self.home,dict(self.apply,account=num)).status_code,404)
        self.assertFalse(CopySource.objects.exists())

    def test_activation(self):
        self.start_copy()
        self.assertContains(self.client.get(self.home),self.src.alias)
        self.assertContains(self.client.get(self.profile),"Confirmar copia DEMO")
        self.assertContains(self.client.get(self.home),"Mis copias")
        self.client.post(self.home,self.start)
        self.assertEqual(CopyBook.objects.count(),1)
        self.assertEqual(self.book.balance,D("10000"))

    def test_terms(self):
        self.start_copy()
        for key,bad in [("version","3"),("fee","21"),("accepted",""),("EUR/USD","0.002"),
                        ("EUR/USD","1e1"),("EUR/USD","NaN"),("EUR/USD","0"),("EUR/USD","-1"),("EUR/USD","")]:
            with self.assertRaises(ValueError):
                v.investor(self.user,{**self.follow,key:bad})

    def test_only_new(self):
        self.signal()
        self.start_copy()
        self.cycle()
        self.assertFalse(CopyLeg.objects.exists())

    def test_once_with_partial_and_performance_fee(self):
        self.start_copy()
        p = self.signal()
        self.cycle()
        self.cycle()
        self.assertEqual(CopyLeg.objects.get().remaining,D(".02"))
        p.qty = D(".5")
        p.save()
        self.cycle("1.1011","1.1012")
        self.assertEqual(CopyLeg.objects.get().remaining,D(".01"))
        self.assertEqual(self.link.fees,0)
        p.delete()
        self.cycle("1.1011","1.1012")
        self.cycle("1.1011","1.1012")
        self.assertEqual(self.link.fees,D(".4"))
        self.assertEqual(self.book.balance,D("10001.60"))
        self.assertEqual(CopyRecord.objects.filter(action="Crédito virtual del trader").count(),1)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance,10000)
        self.assertFalse(Trade.objects.exists())

    def test_high_water(self):
        self.start_copy()
        for price,fees in [("1.0991","0"),("1.1011","0"),("1.1011",".40")]:
            p = self.signal()
            self.cycle()
            p.delete()
            self.cycle(price,str(D(price)+D(".0001")))
            self.assertEqual(self.link.fees,D(fees))

    def test_selective_close(self):
        self.start_copy()
        a = make_account(account_type="DEMO")
        second = CopySource.objects.create(owner=a.user_id,account=a.pk,alias="Beta",fee=0,state="active")
        e.terms(second,self.book,e.control(),{"EUR/USD":"0.05"},1,0)
        p = self.signal()
        self.signal(a)
        self.cycle()
        self.assertEqual(CopyLeg.objects.count(),2)
        p.delete()
        self.cycle()
        self.assertEqual(CopyLeg.objects.get(state="open").remaining,D(".05"))
        staff_session(self.client,self.owner)
        r=self.client.get(self.metrics)
        self.assertEqual(r.context["count"],1)
        self.assertEqual(r.context["lots"],D(".07"))

    def test_cap(self):
        self.start_copy()
        CopyControl.objects.filter(pk=1).update(lot_cap=D(".03"))
        self.signal()
        self.signal()
        self.cycle()
        self.assertEqual(CopyLeg.objects.get(state="open").remaining,D(".02"))
        self.assertEqual(CopyLeg.objects.filter(state="skipped").count(),1)

    def test_margin(self):
        self.start_copy()
        CopyBook.objects.update(leverage=1,initial=1000,balance=1000)
        self.signal()
        self.cycle()
        self.assertEqual(CopyLeg.objects.get().state,"skipped")

    def test_stale_open_not_replayed(self):
        self.start_copy()
        self.signal()
        self.cycle("1.1","1.1001",60)
        self.cycle()
        self.assertEqual(CopyLeg.objects.get().state,"skipped")

    def test_disconnect(self):
        self.start_copy()
        p = self.signal()
        self.cycle()
        p.delete()
        e.sync_one(self.book.pk,{})
        self.assertTrue(CopyLeg.objects.get().closing)
        self.cycle()
        self.assertEqual(CopyLeg.objects.get().state,"closed")

    def test_change_sl(self):
        self.start_copy()
        p=self.signal()
        self.cycle()
        p.sl=D("1.099")
        p.save()
        self.cycle("1.098","1.0981")
        self.assertEqual(CopyLeg.objects.get().reason,"Stop loss")

    def test_short(self):
        self.start_copy()
        p=self.signal(side="SELL")
        self.cycle()
        p.tp=D("1.099")
        p.save()
        self.cycle("1.0989","1.0990")
        self.assertEqual(CopyLeg.objects.get().reason,"Take profit")
        self.assertEqual(self.book.balance,D("10001.60"))

    def test_pause(self):
        self.start_copy()
        p=self.signal()
        self.cycle()
        v.investor(self.user,dict(action="pause",link=str(self.link.pk)))
        p.delete()
        self.signal()
        self.cycle()
        self.assertEqual(CopyLeg.objects.get().state,"closed")
        v.investor(self.user,self.follow)
        self.cycle()
        self.assertEqual(CopyLeg.objects.count(),1)

    def test_detach(self):
        self.start_copy()
        p=self.signal()
        self.cycle()
        v.investor(self.user,dict(action="detach",link=str(self.link.pk)))
        p.delete()
        self.cycle()
        leg=CopyLeg.objects.get()
        self.assertEqual(leg.state,"open")
        v.investor(self.user,dict(action="exit",leg=str(leg.pk)))
        self.cycle()
        self.assertEqual(CopyLeg.objects.get().state,"closed")

    def test_not_mine(self):
        self.start_copy()
        stranger = make_user()
        v.investor(stranger,self.start)
        c=Client()
        c.force_login(stranger)
        self.assertEqual(c.post(self.home,dict(action="liquidate",link=self.link.pk)).status_code,404)

    def test_overdraw(self):
        self.start_copy()
        self.signal()
        self.cycle()
        self.cycle("0.300","0.3001")
        self.assertTrue(self.book.halted)
        self.assertFalse(self.link.active)
        self.assertEqual(CopyLeg.objects.get().state,"closed")

    def test_deactivated_account(self):
        self.start_copy()
        TradingAccount.objects.filter(pk=self.account.pk).update(account_type="RETAIL")
        self.signal()
        self.cycle()
        self.assertFalse(CopyLeg.objects.exists())
        self.assertFalse(self.link.active)

    def test_nonconsent(self):
        self.start_copy()
        v.investor(self.manager,dict(action="offer",fee="30",source=str(self.src.pk)))
        self.link.refresh_from_db()
        self.assertFalse(self.link.active)
        self.assertEqual(self.link.rate,20)
        self.assertEqual(self.client.get(self.profile).status_code,404)

    def test_aggregate_partial_rounding(self):
        self.start_copy(".05")
        p=self.signal()
        self.cycle()
        for qty,target in [(".5",".03"),(".2",".01")]:
            p.qty=D(qty)
            p.save()
            self.cycle()
            self.assertEqual(CopyLeg.objects.get().remaining,D(target))

    def test_recover_tick(self):
        self.start_copy()
        self.signal()
        with patch.object(e,"marks",return_value=prices()):
            self.assertEqual(e.tick(),0)
            self.assertTrue(v.pulse(e.control()))
            self.assertEqual(e.tick(),0)
        self.assertEqual(CopyLeg.objects.count(),1)

    def test_summary(self):
        self.start_copy()
        for i in range(11):
            Trade.objects.create(account=self.account,profit_loss=10 if i else -1,closed_at=timezone.now(),
                                 trade_type="BUY",lot_size=D(".1"),entry_price=1,exit_price=2)
        r=self.client.get(self.profile)
        self.assertEqual(r.context["selected"]["risk"],1)
        self.assertEqual(r.context["picks"][0]["pk"],self.src.pk)


@override_settings(STAFF_ACCESS_ENFORCED=True,TOTP_STAFF_REQUIRED=True)
class Access(Setup,TestCase):
    def test_admin(self):
        staff_session(self.client,self.owner)
        self.assertContains(self.client.get(reverse("admin:index")),self.admin)
        self.assertContains(self.client.get(self.admin),"Centro de Copy Trading")
        self.assertContains(self.client.get(self.ops),"Órdenes y copias")
        self.assertContains(self.client.get(self.metrics),"DEMO")
        self.client.post(self.admin,{"action":"settings","lots":"0.75","fee":"18","leverage":"100"})
        self.assertFalse(e.control().enabled)
        self.assertEqual(e.control().lot_cap,D(".75"))

    def test_read_only(self):
        staff_session(self.client,employee("can_view_ops"))
        self.assertContains(self.client.get(self.ops),"Órdenes y copias")
        self.assertEqual(self.client.post(self.ops,{}).status_code,405)
        self.assertEqual(self.client.get(self.admin).status_code,403)
        self.assertEqual(self.client.get(self.metrics).status_code,403)

    def test_otp(self):
        staff_session(self.client,self.owner,verified=False)
        for url in [self.admin,self.metrics,self.ops]:
            self.assertNotEqual(self.client.get(url).status_code,200)


class Race(Setup,TransactionTestCase):
    def test_parallel(self):
        if connection.vendor!="postgresql":
            self.skipTest("PostgreSQL")
        self.start_copy()
        self.signal()
        wait=Barrier(2)
        failed=[]
        def run():
            try:
                wait.wait(timeout=10)
                e.sync_one(self.book.pk,prices())
            except Exception as exc:
                failed.append(str(exc))
            finally:
                connections.close_all()
        threads=[Thread(target=run) for _ in range(2)]
        for t in threads:t.start()
        for t in threads:t.join(timeout=15)
        self.assertFalse(failed)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(CopyLeg.objects.count(),1)
        self.assertEqual(CopyRecord.objects.filter(action="Apertura").count(),1)


class Pipeline(Setup, TestCase):
    def test_snapshot_without_crosses(self):
        import json
        from market_data import feeds
        captured = {}
        class Pipe:
            def pipeline(self, **kw):
                return self
            def setex(self, key, ttl, value):
                captured[key] = value
            def execute(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self,*args):
                pass
            def mget(self, keys):
                return [captured.get(k) for k in keys]

        key = "trx:copy_demo:EUR/USD"
        with patch("redis.from_url", return_value=Pipe()), patch.object(feeds,"ACTIVE_FX_CROSSES",set()):
            feeds._write_price_cache_sync("EUR/USD", 1.1, 1.1001, "finnhub")
            self.assertIn(key,captured)
            self.assertNotIn("trx:conversion:EUR/USD", captured)
            self.assertEqual(e.marks(["EUR/USD"])["EUR/USD"].bid, D("1.1"))
            fresh = json.loads(captured[key])
            for bad in ({"time":time()-20},{"time":time()+20},{"source":"sim"},{"bid":1.3}):
                captured[key] = json.dumps({**fresh, **bad})
                self.assertEqual(e.marks(["EUR/USD"]),{})

    def test_trading_engine_to_book(self):
        from .test_broker_risk_limits_engine import _seed_price, _clear_price, _open_normal_session
        from .test_ib_per_lot_execution_event_01 import _consumer, _db_open_sync
        from .test_order_management_v2b_partial_close import _close_async
        _seed_price("EUR/USD",1.1)
        self.addCleanup(_clear_price,"EUR/USD")
        session = _open_normal_session()
        session.start()
        self.addCleanup(session.stop)
        self.start_copy(".04")
        result = _db_open_sync(_consumer(self.account.pk,netting_mode=False), "EUR/USD","buy",
                               .10,1.1,None,None,commission=0.0,new_balance=float(self.account.balance))
        self.assertTrue(result["ok"])
        source = Position.objects.get(pk=result["position_id"])
        self.cycle()
        self.assertEqual(CopyLeg.objects.get().remaining,D(".04"))
        self.assertTrue(_close_async(source,1.101,close_qty=D(".05"))["ok"])
        source.refresh_from_db()
        self.cycle("1.101","1.1011")
        self.assertEqual(CopyLeg.objects.get().remaining,D(".02"))
        self.assertTrue(_close_async(source,1.101)["ok"])
        self.cycle("1.101","1.1011")
        self.assertEqual(CopyLeg.objects.get().state,"closed")
        self.assertEqual(self.link.fees,D(".72"))
        self.assertEqual(self.book.balance,D("10002.88"))
        self.assertEqual(Trade.objects.count(),2)
        self.assertEqual(LotExecutionEvent.objects.count(),1)

    def test_redis_price_to_simulator(self):
        from market_data import feeds
        from .isolated_redis import isolated_redis
        self.start_copy()
        self.signal()
        with isolated_redis():
            self.assertFalse(e.marks(["EUR/USD"]))
            feeds._write_price_cache_sync("EUR/USD", 1.1, 1.1001, "finnhub")
            self.assertEqual(e.tick(), 0)
            self.assertEqual(CopyLeg.objects.get().state, "open")
            feeds._write_price_cache_sync("EUR/USD", 1.1100, 1.1101, "sim")
            self.assertFalse(e.marks(["EUR/USD"]))
