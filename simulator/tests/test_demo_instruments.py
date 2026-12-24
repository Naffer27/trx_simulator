"""Synthetic accounts only. Exercises publication and both order paths."""
from datetime import datetime, timezone
from decimal import Decimal as D
from unittest.mock import patch
from types import SimpleNamespace
from threading import Barrier
from concurrent.futures import ThreadPoolExecutor

from django.db import connection, connections
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, TransactionTestCase, RequestFactory
from django.urls import reverse
from django.contrib import admin
from market_data.symbol_specs import get_spec
from simulator import demo_instruments as di, demo_terms, crypto_runtime
from simulator.consumers import TradingConsumer, _trigger_pending_order_core
from simulator.models import Position, Instrument, Trade, PendingOrder
from simulator.gold_demo_policy import gold_demo_allowed
from simulator.demo_instrument_admin import admin_view, defaults
from .factories import make_account, make_user
from .test_ledger_rounding_reconciliation01 import _make_consumer
from .test_order_management_v2b_partial_close import _pos_mem

SYM = "ETHUSD"


def rule(**values):
    return dict({"contract":"0.5","minimum":"0.02","maximum":"1","step":"0.02","leverage":10,
                 "mode":"trade","days":list("0123456"),"start":0,"end":1440}, **values)


class Instruments(TestCase):
    def setUp(self):
        self.user = make_user(is_superuser=True,is_staff=True)
        self.account = make_account(self.user, account_type="DEMO")
        self.c = _make_consumer(self.account)
        self.c.account.update(account_type="DEMO", currency="USD",leverage=50)
        self.url = reverse("admin:simulator_instrument_demo")+f"?account={self.account.pk}&symbol={SYM}"

    def configure(self, changes=None, prior=0):
        row=di.publish(self.user,self.account.pk,SYM,changes or rule(),"Prueba",prior)
        self.c.account["demo_rules"]=di.read_rules(self.account)
        return row

    def open(self, qty=.1):
        return TradingConsumer._db_open_position_atomic.__wrapped__(
            self.c,SYM,"buy",qty,1800,None,None,0,10000)

    def pending(self, qty=.1):
        return TradingConsumer._db_create_pending_order.__wrapped__(
            self.c,SYM,"BUY","LIMIT",qty,1780,None,None,None)

    def test_no_permissions_or_real(self):
        employee=make_user(is_staff=True)
        with self.assertRaises(PermissionDenied):
            di.publish(employee,self.account.pk,SYM,rule(),"rechazar",0)
        for kind in ["ECN","CRYPTO","STANDARD","RETAIL","FUNDED","CHALLENGE"]:
            other=make_account(account_type=kind)
            with self.assertRaises(ValidationError):
                di.publish(self.user,other.pk,SYM,rule(),"rechazar",0)
            with self.assertNumQueries(0):
                self.assertEqual({},di.read_rules(other))
                self.assertIsNone(di.check(other,SYM,.1))
        self.assertFalse(di.Revision.objects.exists())

    def test_validation(self):
        for edit in [dict(contract="2"),dict(minimum="0"),dict(step="0.03"),
                     dict(maximum="0.01"),dict(days=[]),dict(end=0),
                     dict(start=-1),dict(leverage=500),dict(mode="otra")]:
            with self.subTest(edit=edit),self.assertRaises(ValidationError):
                self.configure(rule(**edit))
        with self.assertRaises(ValidationError):
            di.publish(self.user,self.account.pk,"ZZZUSD",rule(),"desconocido",0)
        self.assertFalse(di.Revision.objects.exists())

    def test_day_and_time_boundaries(self):
        r=rule(start=600,end=630,days=["0"])
        for day,h,m,ok in [(21,10,0,True),(21,10,29,True),(21,10,30,False),(22,10,0,False)]:
            self.assertEqual(di.session_open(r,datetime(2026,12,day,h,m,tzinfo=timezone.utc)),ok)

    def test_no_calendar_override(self):
        self.configure()
        with patch("market_data.sessions.service.evaluate_market_session_for_symbol",
                   return_value=SimpleNamespace(order_policy="MARKET_CLOSED")):
            self.assertFalse(self.open()["ok"])
        with patch.object(di,"session_open",return_value=False):
            self.assertEqual(self.open()["error_code"],"demo_closed")
        self.assertFalse(Position.objects.exists())

    def test_base_and_revision_history(self):
        first=self.configure()
        with self.assertRaises(ValidationError):
            self.configure(rule(step="0.01"),0)
        second=self.configure(rule(mode="hide"),first.pk)
        self.assertNotIn(SYM,di.visible_symbols(di_bound(self.account),{SYM,"EUR/USD"}))
        third=di.publish(self.user,self.account.pk,SYM,first.rules,"volver",second.pk,first.pk)
        self.assertEqual(di.read_rules(self.account)[SYM]["revision"],third.pk)
        di.publish(self.user,self.account.pk,SYM,None,"origen",third.pk)
        self.assertEqual(crypto_runtime.order_spec(di_bound(self.account),SYM),get_spec(SYM))
        self.assertEqual(di.Revision.objects.count(),4)
        self.assertEqual(di.read_rules(make_account(account_type="DEMO")),{})

    def test_restricted_selector_and_no_permission_grant(self):
        self.account.allowed_symbols_snapshot=["EUR/USD"]
        self.account.save(update_fields=["allowed_symbols_snapshot"])
        with self.assertRaises(ValidationError):
            self.configure()
        self.client.force_login(self.user)
        response=self.client.get(reverse("simulator:dashboard_account",args=[self.account.pk]))
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.context["dashboard_symbol_names"],["EUR/USD"])
        self.assertNotIn(SYM,response.context["mobile_allowed_symbols_json"])

    def test_gold_version_and_incomplete_snapshots(self):
        old=sorted(demo_terms.DEMO_SYMBOLS)
        with patch.dict("os.environ",MASSIVE_GOLD_DATA_ENABLED="1",GOLD_DEMO_ACCOUNT_IDS=""), \
                patch.object(demo_terms,"DEMO_SYMBOLS",demo_terms.DEMO_SYMBOLS|{"ZZZUSD"}):
            self.assertTrue(gold_demo_allowed(1,"DEMO","USD",old))
            self.assertFalse(gold_demo_allowed(1,"DEMO","USD",old[:-1]))
            self.assertFalse(gold_demo_allowed(1,"DEMO","USD",old+[old[0]]))
            self.assertFalse(gold_demo_allowed(1,"ECN","USD",old))

    def test_locked_rejects_stale_window(self):
        one=self.configure()
        self.assertTrue(di.stale(self.c.account,SYM,{}))
        self.assertFalse(di.stale(self.c.account,SYM,{"demo_revision":one.pk}))
        di.publish(self.user,self.account.pk,SYM,rule(mode="hide"),"otro",one.pk)
        self.assertEqual(self.open()["error_code"],"demo_refresh")
        self.assertIn("denial",self.pending())

    def test_only_schedule_and_volume_preserve_base_position(self):
        p = self.open()
        self.assertTrue(p["ok"], p)
        same = defaults(self.account, get_spec(SYM))
        same.update(maximum="1", minimum="0.02", step="0.02")
        self.configure(same)
        self.assertIsNone(di.frozen(di_bound(self.account),SYM))
        self.assertTrue(crypto_runtime.compatible(Position.objects.get(),di.frozen(self.account,SYM)))

    def test_bounds_and_render(self):
        row=self.configure()
        for qty in [.01,.03,1.02]:
            self.assertEqual(self.open(qty)["error_code"],"demo_volume")
        self.assertFalse(Position.objects.exists())
        self.client.force_login(self.user)
        response=self.client.get(reverse("simulator:dashboard_account",args=[self.account.pk]))
        import json
        values=json.loads(response.context["crypto_order_specs_json"])[SYM]
        self.assertEqual((values["min"],values["step"],values["max"],values["revision"]),(.02,.02,1,row.pk))
        self.assertEqual(json.loads(response.context["contract_size_json"])[SYM],.5)

    def test_position_preserves_contract_and_close(self):
        one=self.configure()
        opened=self.open()
        self.assertTrue(opened["ok"], opened)
        p=Position.objects.get(pk=opened["position_id"])
        self.assertEqual(crypto_runtime.contract(p),.5)
        self.assertEqual(crypto_runtime.position_leverage(p,50),10)
        with self.assertRaises(ValidationError):
            self.configure(rule(contract="1"),one.pk)
        with self.assertRaises(ValidationError):
            self.configure(rule(mode="hide"),one.pk)
        self.configure(rule(mode="close"),one.pk)
        self.assertEqual(self.open()["error_code"],"demo_close_only")
        result=TradingConsumer._db_close_position_atomic.__wrapped__(
            self.c,_pos_mem(p),1900,"manual",0,0,0,close_qty=None)
        self.assertTrue(result["ok"],result)
        self.assertEqual(Trade.objects.get(account=self.account).profit_loss,D("5"))

    def test_pending_creation_update_trigger(self):
        old=self.configure()
        self.assertIn("denial",self.pending(.03))
        order=self.pending()
        with self.assertRaises(ValidationError):
            self.configure(rule(mode="close"),old.pk)
        self.assertFalse(TradingConsumer._db_update_pending_order.__wrapped__(
            self.c,order["id"],None,.03,None,None)["ok"])
        with patch.object(di,"session_open",return_value=False):
            self.assertEqual(_trigger_pending_order_core(order["id"],1780)["code"],"demo_closed")
        self.assertEqual(PendingOrder.objects.get(pk=order["id"]).status,PendingOrder.PENDING)
        result=_trigger_pending_order_core(order["id"],1780)
        self.assertTrue(result["ok"],result)
        self.assertEqual(crypto_runtime.contract(Position.objects.get()),.5)

    def test_admin_permission_and_link(self):
        ma=admin.site._registry[Instrument]
        req=RequestFactory().get(self.url)
        req.user=make_user(is_staff=True)
        with self.assertRaises(PermissionDenied):
            admin_view(ma,req)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("admin:simulator_instrument_changelist")),"Configurar DEMO")
        self.assertContains(self.client.get(self.url),"Configurar ETHUSD")

    def test_admin_signed_preview_publish_and_revert(self):
        self.client.force_login(self.user)
        form=rule(action="preview",previous=0,start="00:00",end="24:00",reason="Menor riesgo")
        response=self.client.post(self.url,form)
        self.assertContains(response,"Revisar antes de publicar")
        ticket=response.context["ticket"]
        self.client.post(self.url,{"action":"confirm","ticket":ticket+"X"})
        self.assertFalse(di.Revision.objects.exists())
        self.assertEqual(self.client.post(self.url,{"action":"confirm","ticket":ticket}).status_code,302)
        self.client.post(self.url,{"action":"confirm","ticket":ticket})
        row=di.Revision.objects.get()
        self.assertEqual(row.actor_id,self.user.pk)
        preview=self.client.post(self.url,dict(action="restore",previous=row.pk,reason="Prueba",restore=0))
        self.client.post(self.url,dict(action="confirm",ticket=preview.context["ticket"]))
        self.assertIsNone(di.Revision.objects.latest("pk").rules)


def di_bound(account):
    di.bind(account)
    return account


class ParallelPublication(TransactionTestCase):
    def test_only_one_revision(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL row locks")
        owner=make_user(is_superuser=True,is_staff=True)
        a=make_account(account_type="DEMO")
        start=Barrier(2,timeout=12)
        def attempt(mode):
            try:
                start.wait()
                di.publish(owner,a.pk,SYM,rule(mode=mode),"Prueba concurrente",0)
                return True
            except ValidationError:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(attempt,["trade","close"])),[False,True])
        self.assertEqual(di.Revision.objects.count(),1)
