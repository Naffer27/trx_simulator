"""Point 13: synthetic books only. Exercise both transactional order paths."""
from decimal import Decimal as D
from threading import Barrier, Thread
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from simulator.broker_exposure import broker_exposure_snapshot
from simulator.broker_risk import validate_new_order
from simulator.consumers import _trigger_pending_order_core
from simulator.exposure_limits import Limit, current_rules, publish, usage
from simulator.ib_network import link_sub_ib
from simulator.models import AuditLog, PendingOrder, Position, Referral, ReferralAttribution, RiskRule
from simulator.risk_engine import get_or_create_risk_rule
from .factories import make_account, make_position, make_user
from .test_broker_risk_limits_engine import (_CleanFeedMixin, _seed_price, _consumer, _db_open_sync,
                                             _open_normal_session, _open_in_thread, _clear_price)


class Setup(_CleanFeedMixin):
    def setUp(self):
        super().setUp()
        self.staff = make_user(is_staff=True, is_superuser=True)
        self.owner = make_user()
        self.a = self.account(self.owner)
        self.b = self.account(self.owner)
        self.c = self.account()
        _seed_price("EUR/USD", 1.1)
        _seed_price("GBP/USD", 1.2)
        session = _open_normal_session()
        session.start()
        self.addCleanup(session.stop)

    def account(self, user=None, kind="DEMO"):
        return make_account(user=user, account_type=kind, balance=D("1000000"))

    def cap(self, scope="client", target="*", qty="1", usd=None, mode="block", prev=0, old=None):
        return publish(self.staff, Limit(scope=scope, target=str(target), mode=mode,
                       lots=D(qty) if qty else None, usd=D(usd) if usd else None, reason="Prueba"),
                       prev, old)

    def market(self, account, qty=.4):
        return _db_open_sync(_consumer(account.pk), "EUR/USD", "buy", qty, 1.1,
                             None, None, commission=0.0, new_balance=1000000.0)

    def pending(self, account, mode, qty=".4"):
        return PendingOrder.objects.create(account=account, symbol="EUR/USD", side="BUY",
             order_type=mode, qty=D(qty), trigger_price=D("1.1"))

    def decision(self, account, qty=".4", symbol="EUR/USD", side="BUY", rate="1.1"):
        return validate_new_order(account_id=account.pk, account_type=account.account_type,
                   symbol=symbol, side=side, qty=D(qty), price=D(rate), contract_size=D("100000"))

    def group(self):
        direct = Referral.objects.create(user=make_user(), code="D13")
        parent = Referral.objects.create(user=make_user(), code="P13")
        link_sub_ib(direct, parent, reason="Red de ensayo")
        for owner, ref in ((self.owner, direct), (self.c.user, parent)):
            ReferralAttribution.objects.create(referred_user=owner, referral=ref, source="session")
        return direct, parent


class Limits(Setup, TestCase):
    def test_nine_base_checks_legacy_amount_dormant(self):
        RiskRule.objects.create(account=self.a, max_exposure_usd=1)
        decision = self.decision(self.a)
        self.assertTrue(decision.allowed)
        self.assertEqual(len(decision.risk_checks),9)

    def test_explicit_account_dollars(self):
        r = get_or_create_risk_rule(self.a)
        self.cap("account",self.a.pk,None,"1",old=r.max_exposure_usd)
        r.refresh_from_db()
        self.assertEqual(r.max_exposure_usd,D("1"))
        self.assertEqual(self.market(self.a,.01)["error_code"],"DEMO_ACCOUNT_USD")
        self.assertFalse(Position.objects.exists())
        self.assertTrue(self.decision(self.b).allowed)

    def test_unexpected_rule_change_blocks(self):
        self.cap("account",self.a.pk,None,"10000")
        RiskRule.objects.filter(account=self.a).update(max_exposure_usd=1)
        self.assertEqual(self.decision(self.a).reason_code,"DEMO_LIMIT_UNAVAILABLE")

    def test_rollback_original_reference(self):
        RiskRule.objects.create(account=self.a,max_exposure_usd=583)
        one = self.cap("account",self.a.pk,None,"1050",old=D(583))
        two = self.cap("account",self.a.pk,None,"1200",prev=one.pk,old=D(1050))
        self.cap("account",self.a.pk,None,None,"off",two.pk,D(1200))
        self.assertEqual(RiskRule.objects.get(account=self.a).max_exposure_usd,D(583))
        self.assertFalse(current_rules())
        self.assertEqual(Limit.objects.count(),3)

    def test_owner_aggregate(self):
        make_position(self.a,qty=D(".7"))
        self.cap()
        self.assertTrue(self.decision(self.b,".30").allowed)
        self.assertEqual(self.market(self.b)["error_code"],"DEMO_CLIENT_LOTS")
        self.assertTrue(self.market(self.c)["ok"])

    def test_cross_symbol_customer_notional(self):
        make_position(self.a,qty=D(".7"))
        self.cap("client",self.owner.pk,None,"100000")
        self.assertEqual(self.decision(self.b,".2","GBP/USD",rate="1.2").reason_code,"DEMO_CLIENT_USD")
        self.assertTrue(self.decision(self.c).allowed)

    def test_no_netting_away_gross_limit(self):
        make_position(self.a,qty=D(".7"))
        self.cap("symbol","EUR/USD")
        self.assertEqual(self.decision(self.c,side="SELL").reason_code,"DEMO_SYMBOL_LOTS")
        self.assertTrue(self.decision(self.c,symbol="GBP/USD").allowed)

    def test_both_caps_and_warning(self):
        self.cap("symbol","EUR/USD","2","110000")
        self.assertEqual(self.decision(self.a,"1.1").reason_code,"DEMO_SYMBOL_USD")
        self.assertTrue(self.decision(self.a,"1").allowed)
        self.assertTrue(self.market(self.a,.8)["ok"])
        self.assertEqual(AuditLog.objects.get(event_type="demo.exposure.limit").detail["checks"][0]["status"],"WARNING")

    def test_pending_rechecks_on_activation(self):
        for mode in ("LIMIT","STOP"):
            p = self.pending(self.a,mode,".01")
            if mode=="LIMIT":
                self.cap("account",self.a.pk,None,"1")
            self.assertEqual(_trigger_pending_order_core(p.pk,1.1)["code"],"DEMO_ACCOUNT_USD")
            p.refresh_from_db()
            self.assertEqual(p.status,PendingOrder.REJECTED)
        self.assertFalse(Position.objects.exists())

    def test_pending_rechecks_customer(self):
        p = self.pending(self.b,"STOP")
        self.cap()
        make_position(self.a,qty=D(".7"))
        self.assertEqual(_trigger_pending_order_core(p.pk,1.1)["code"],"DEMO_CLIENT_LOTS")

    def test_ib_ancestors_no_double_count(self):
        direct, parent = self.group()
        make_position(self.a,qty=D(".70"))
        self.cap("ib")
        results = usage(broker_exposure_snapshot(risk_scope="demo"),current_rules())
        self.assertEqual({r.key:r.lots for r in results},{str(direct.pk):D(".7"),str(parent.pk):D(".7")})
        self.assertEqual(self.market(self.c)["error_code"],"DEMO_IB_LOTS")
        self.assertTrue(self.decision(self.account()).allowed)

    def test_specific_ib_usd(self):
        direct, parent = self.group()
        self.cap("ib",direct.pk,None,"1000")
        self.assertTrue(self.decision(self.c).allowed)
        self.assertEqual(self.decision(self.b).reason_code,"DEMO_IB_USD")

    def test_specific_does_not_relax_group(self):
        self.cap()
        self.cap("client",self.owner.pk,"2")
        self.assertEqual(self.decision(self.b,"1.2").reason_code,"DEMO_CLIENT_LOTS")

    def test_observe_only(self):
        rule = self.cap(qty=".1",mode="observe")
        self.assertTrue(self.market(self.a)["ok"])
        info=AuditLog.objects.get(event_type="demo.exposure.limit").detail
        self.assertEqual(info["checks"][0]["revision"],rule.pk)
        self.assertTrue(info["passed_risk"])

    def test_retail_does_not_run_new_code(self):
        self.cap(qty=".01")
        with patch("simulator.exposure_limits.evaluate",side_effect=AssertionError):
            for kind in ("ECN","RETAIL","STANDARD","CRYPTO","CHALLENGE","FUNDED"):
                account = self.account(self.owner,kind)
                self.assertTrue(self.decision(account).allowed)
        self.assertFalse(AuditLog.objects.filter(event_type="demo.exposure.limit").exists())

    def test_demo_ignores_other_product(self):
        self.cap()
        for kind in ("ECN","CHALLENGE","FUNDED"):
            make_position(self.account(self.owner,kind),qty=D(".7"))
        self.assertTrue(self.decision(self.a).allowed)

    def test_missing_price_original_protection(self):
        self.cap()
        make_position(self.a,qty=D(".7"))
        _clear_price("EUR/USD")
        self.assertEqual(self.decision(self.b,symbol="GBP/USD").reason_code,"RISK_PRICING_INCOMPLETE")

    def test_no_real_target(self):
        a = self.account(kind="ECN")
        with self.assertRaises(ValidationError):
            self.cap("account",a.pk,None,"1")
        self.assertFalse(RiskRule.objects.filter(account=a).exists())
        self.assertFalse(Limit.objects.exists())

    def test_invalid_limits(self):
        for value in ("-1","0",None):
            with self.assertRaises(ValidationError):
                self.cap(qty=value)
        with self.assertRaises(ValidationError):
            self.cap("symbol","XYZ")
        self.assertFalse(Limit.objects.exists())

    def test_stale_publication(self):
        self.cap()
        with self.assertRaises(ValidationError):
            self.cap(qty="2")
        self.assertEqual(len(current_rules()),1)

    def test_respects_existing_global(self):
        self.cap(qty="100")
        with patch("simulator.broker_risk.MAX_ACCOUNT_EXPOSURE_LOTS",D(".2")):
            self.assertEqual(self.decision(self.a).reason_code,"MAX_ACCOUNT_EXPOSURE")


@override_settings(TOTP_STAFF_REQUIRED=False)
class LimitAdmin(Setup,TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)
        self.url = reverse("admin:simulator_exposure_demo")
        self.data = dict(scope="account",target=str(self.a.pk),mode="block",usd="1",
                         reason="Prueba de administración",warning_pct="80",action="preview")

    def test_confirm_and_replay(self):
        page = self.client.post(self.url,self.data)
        self.assertContains(page,"Confirmar solo en DEMO")
        self.assertFalse(Limit.objects.exists())
        self.data.update(action="publish",preview=page.context["preview"])
        self.assertEqual(self.client.post(self.url,self.data).status_code,302)
        self.assertEqual(self.market(self.a,.01)["error_code"],"DEMO_ACCOUNT_USD")
        self.assertContains(self.client.post(self.url,self.data),"Vuelve a simular")
        self.assertEqual(Limit.objects.count(),1)
        self.assertContains(self.client.get(self.url),"DEMO_ACCOUNT_USD")

    def test_preview_tamper_and_invalid(self):
        token = self.client.post(self.url,self.data).context["preview"]
        self.data.update(action="publish",preview=token,usd="2")
        self.assertContains(self.client.post(self.url,self.data),"Vuelve a simular")
        self.data.update(preview="x")
        self.assertContains(self.client.post(self.url,self.data),"no es válida")
        self.assertFalse(Limit.objects.exists())

    def test_guest_and_no_rights(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code,302)
        actor = make_user(is_staff=True)
        self.client.force_login(actor)
        self.assertEqual(self.client.get(self.url).status_code,403)
        self.assertEqual(self.client.post(self.url,self.data).status_code,403)
        with self.assertRaises(PermissionDenied):
            publish(actor,Limit(),0)

    def test_list_and_change(self):
        r = get_or_create_risk_rule(self.a)
        self.assertContains(self.client.get(reverse("admin:simulator_riskrule_changelist")),self.url)
        self.assertContains(self.client.get(reverse("admin:simulator_riskrule_change",args=[r.pk])),
                            self.url+"?account="+str(self.a.pk))
        self.assertContains(self.client.get(reverse("admin:brokerrevsnap_control")+"?account_scope=demo"),self.url)
        self.assertNotContains(self.client.get(reverse("admin:brokerrevsnap_control")+"?account_scope=real"),self.url)

    def test_explicit_invalid(self):
        self.data.update(usd="-1")
        self.assertNotContains(self.client.post(self.url,self.data),"Confirmar solo en DEMO")
        self.assertFalse(Limit.objects.exists())


class Simultaneous(Setup,TransactionTestCase):
    def test_one_slot_two_accounts(self):
        self.cap(qty=".6")
        gate = Barrier(2)
        results = [None,None]
        threads = [Thread(target=_open_in_thread,args=(a.pk,"EUR/USD",.4,1.1,gate,results,i))
                   for i,a in enumerate((self.a,self.b))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=12)
        self.assertTrue(all(results),results)
        self.assertEqual(sum(bool(r["ok"]) for r in results),1,results)
        self.assertEqual([r["error_code"] for r in results if not r["ok"]],["DEMO_CLIENT_LOTS"])
        self.assertEqual(Position.objects.count(),1)

    def test_only_one_commit_when_two_clients_share_ib(self):
        self.group()
        self.cap("ib",qty=".6")
        gate = Barrier(2)
        results = [None,None]
        threads = [Thread(target=_open_in_thread,args=(a.pk,"EUR/USD",.4,1.1,gate,results,i))
                   for i,a in enumerate((self.a,self.c))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=12)
        self.assertTrue(all(results),results)
        self.assertEqual(sum(bool(r["ok"]) for r in results),1,results)
        self.assertEqual([r["error_code"] for r in results if not r["ok"]],["DEMO_IB_LOTS"])


class Reductions(Setup,TestCase):
    def test_close_even_over_limit(self):
        from .test_book05e3a_liquidity_audit_consumer_close import _FakeConsumer, _db_close_sync, _pos_mem
        p=make_position(self.a,qty=D(".7"))
        self.cap(qty=".1")
        self.assertFalse(self.decision(self.b).allowed)
        for qty in (.20,None):
            result = _db_close_sync(_FakeConsumer(self.a.pk),_pos_mem(p),1.1,"manual",0.0,
                                    1000000.0,1000000.0,close_qty=qty)
            self.assertTrue(result["ok"],result)
            if qty:
                p.refresh_from_db()
                self.assertEqual(p.qty,D(".5"))
        self.assertFalse(Position.objects.filter(account=self.a).exists())
        self.assertTrue(self.decision(self.b,".10").allowed)

    def test_merged_positions_still_consume_lots(self):
        self.a.netting_mode=True
        self.a.save(update_fields=["netting_mode"])
        make_position(self.a,qty=D(".8"))
        self.cap()
        self.assertEqual(self.market(self.a)["error_code"],"DEMO_CLIENT_LOTS")

    def test_base_currency_usd(self):
        self.cap("client","*",None,"1100")
        self.assertTrue(self.decision(self.a,".01","USD/JPY",rate="151").allowed)
        self.assertEqual(self.decision(self.a,".02","USD/JPY",rate="151").reason_code,"DEMO_CLIENT_USD")
