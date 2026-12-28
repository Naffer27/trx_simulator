"""Synthetic events only. No payment provider, broker account or market connection."""
from datetime import timedelta
from decimal import Decimal as D
from io import StringIO
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from simulator import aml, geography as geo, geography_watch as watch
from simulator.aml_models import (CountryRule, DueDiligence, GeoDeclaration, GeoCycle,
                                  GeoObservation as Event, GeoPolicy as Policy, GeoReview)
from simulator.luma_models import LumaQuote
from simulator.models import (OwnerRoot, KYCProfile, TradingAccount, PendingOrder, LotExecutionEvent,
                              WithdrawalRequest, ChallengeEnrollment)
from simulator.tests.factories import (make_user, make_wallet, make_account, make_deposit,
                                       make_challenge_product)
from simulator.tests.test_aml import staff_login
from simulator.tests.test_register_clean import _VALID_REGISTER
from simulator.tests.test_kyc_no_gate_accounts import _make_real_product, _make_demo_product


@override_settings(APP_ENV="development", RESIDENCE_TEST_KEY=Fernet.generate_key())
class GeographyTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.a = make_user(is_superuser=True,is_staff=True)
        self.b = make_user(is_superuser=True,is_staff=True)
        self.today = timezone.localdate()
        self.admin = reverse("admin:simulator_countryrule_changelist")
        self.declare = reverse("simulator:geo_declaration")
        self.actions = {k:"flag" for k in geo.CHANNELS}
        self.actions["withdraw"] = "review"
        self.policy = dict(action="simulate",code="CO",reference="Ensayo ficticio",minimum="21",**self.actions)
        self.client.force_login(self.user)
        mock = patch("simulator.tasks.send_email_async.delay")
        mock.start()
        self.addCleanup(mock.stop)

    def active(self, **values):
        stamp = timezone.now()
        opts = dict(code="CO",channels=self.actions,author=self.a.pk,reviewer=self.b.pk,
                    decided=stamp,published=stamp,reference="Ensayo ficticio")
        return Policy.objects.create(**{**opts,**values})

    def profile(self,country="Colombia",status="approved"):
        return KYCProfile.objects.create(user=self.user,country=country,status=status,legal_name="Prueba")

    def record(self,profile,code="CO",birth="1990-02-15",**kw):
        obj = DueDiligence.objects.create(profile=profile,country=code,data=b"ilegible",**kw)
        if birth:
            obj.data = aml.encrypt(f"aml:{profile.pk}:{obj.pk}",{"birth":birth})
            obj.save()
        return obj

    def action(self, **data):
        return self.client.post(self.admin,dict(confirm="yes",note="Prueba interna",**data))

    def propose(self, **custom):
        staff_login(self.client,self.a)
        step = self.client.post(self.admin,{**self.policy,**custom})
        self.assertContains(step,"Enviar a segunda firma")
        self.assertEqual(self.action(action="propose",token=step.context["token"]).status_code,302)
        return Policy.objects.latest("pk")

    def test_admin_requires_totp_and_superuser(self):
        for actor,confirmed in [(make_user(is_staff=True),True),(self.a,False)]:
            staff_login(self.client,actor,verified=confirmed)
            self.assertIn(self.client.get(self.admin).status_code,[302,403])
            self.assertIn(self.client.post(self.admin,self.policy).status_code,[302,403])
        self.assertFalse(Policy.objects.exists())

    def test_admin_csrf(self):
        csrf = Client(enforce_csrf_checks=True)
        staff_login(csrf,self.a)
        self.assertEqual(csrf.post(self.admin,self.policy).status_code,403)

    def test_simulation_only(self):
        staff_login(self.client,self.a)
        self.assertContains(self.client.get(self.admin),"Centro de Restricciones Geográficas")
        page = self.client.post(self.admin,self.policy)
        self.assertContains(page,"Por debajo del mínimo")
        self.assertEqual(len(page.context["rows"]),len(geo.CHANNELS))
        self.assertFalse(Policy.objects.exists() or GeoCycle.objects.exists() or CountryRule.objects.exists())

    def test_invalid_settings_and_country(self):
        staff_login(self.client,self.a)
        for change in [dict(code="XX"),dict(minimum=0),dict(until="2000-01-01"),
                       dict(trading="block"),dict(withdraw="flag"),dict(reference="")]:
            page=self.client.post(self.admin,{**self.policy,**change})
            self.assertTrue(page.context["form"].errors)
            self.assertNotIn("token",page.context)

    def test_preview_bound_to_actor_and_time(self):
        staff_login(self.client,self.a)
        token = self.client.post(self.admin,self.policy).context["token"]
        self.assertEqual(self.action(action="propose",token="bad").status_code,409)
        with patch("django.core.signing.time.time",return_value=timezone.now().timestamp()+950):
            self.assertEqual(self.action(action="propose",token=token).status_code,409)
        staff_login(self.client,self.b)
        self.assertEqual(self.action(action="propose",token=token).status_code,403)
        self.assertFalse(Policy.objects.exists())

    def test_dual_control_and_replay(self):
        rule=self.propose()
        self.assertFalse(geo.active())
        self.assertEqual(self.action(action="approve",key=rule.pk).status_code,403)
        staff_login(self.client,self.b)
        self.assertContains(self.client.get(self.admin),"Aprobar en observación")
        self.assertEqual(self.action(action="approve",key=rule.pk).status_code,302)
        self.assertEqual(self.action(action="approve",key=rule.pk).status_code,409)
        self.assertEqual(geo.latest("CO").reviewer,self.b.pk)
        self.assertFalse(CountryRule.objects.exists())

    def test_conflicting_publications(self):
        one=self.propose()
        two=self.propose(minimum="20")
        staff_login(self.client,self.b)
        self.assertEqual(self.action(action="approve",key=one.pk).status_code,302)
        self.assertEqual(self.action(action="approve",key=two.pk).status_code,409)
        self.assertEqual(self.action(action="decline",key=two.pk).status_code,302)
        self.assertEqual(geo.latest("CO").pk,one.pk)
        with self.assertRaises(IntegrityError),transaction.atomic():
            self.active()
        with self.assertRaises(IntegrityError),transaction.atomic():
            self.active(code="ES",reviewer=self.a.pk)

    def test_retirement_and_rollback(self):
        first=self.active()
        for kind in ("retire","restore"):
            obj=self.propose(action=kind,key=first.pk)
            self.assertEqual(obj.restored,first.pk)
            staff_login(self.client,self.b)
            self.assertEqual(self.action(action="approve",key=obj.pk).status_code,302)
            self.assertEqual(geo.active(),kind=="restore")
        self.assertEqual(geo.latest("CO").channels,first.channels)
        self.assertEqual(Policy.objects.count(),3)

    def test_idle_no_reads_of_business_events(self):
        with patch.object(watch,"events") as flow:
            watch.periodic()
            flow.assert_not_called()
        self.assertFalse(GeoCycle.objects.exists())
        self.assertFalse(geo.prompt(self.user))
        self.assertEqual(self.client.get(self.declare).status_code,404)

    def test_missing_and_age_boundary(self):
        rule=self.active(minimum=21)
        def check(person):
            return geo.classify(person,"account",rule,self.today)
        self.assertEqual(check(geo.Facts()),("review","unknown"))
        self.assertEqual(check(geo.Facts("CO")),("review","age_missing"))
        self.assertEqual(check(geo.Facts("CO",age=20)),("flag","age"))
        self.assertEqual(check(geo.Facts("CO",age=21)),("flag","policy"))
        self.assertEqual(check(geo.Facts("ES",age=21)),("review","missing"))
        self.assertEqual(geo.classify(geo.Facts("CO",age=18),"withdraw",rule,self.today),("review","age"))

    def test_no_control_of_exits(self):
        rule=self.active()
        for key in geo.FREE | geo.EXIT:
            self.assertEqual(geo.classify(geo.Facts(),key,rule,self.today)[0],"allow")

    def test_expired_rules(self):
        rule=self.active(until=self.today-timedelta(days=1))
        self.assertEqual(geo.classify(geo.Facts("CO"),"account",rule,self.today),("review","expired"))
        self.assertEqual(watch.summary()["expired"],1)
        self.assertFalse(geo.prompt(self.user))

    def test_optional_declaration(self):
        self.active(minimum=21)
        self.assertTrue(geo.prompt(self.user))
        self.assertContains(self.client.get(self.declare),"País de residencia")
        self.assertEqual(self.client.post(self.declare,{"country":"CO"}).status_code,302)
        self.assertEqual(geo.prompt(self.user),"optional")
        self.assertFalse(KYCProfile.objects.exists())
        self.assertIsNone(geo.facts(self.user.pk,self.today).age)

    def test_encrypted_dob_and_data_minimization(self):
        self.active(minimum=18)
        for data in [dict(country="ES",birth="1997-02-15"),dict(country="XX"),dict(country="CO",birth="2200-01-01")]:
            self.assertEqual(self.client.post(self.declare,data).status_code,200)
        self.assertFalse(GeoDeclaration.objects.exists())
        self.assertEqual(self.client.post(self.declare,dict(country="CO",birth="1997-02-15")).status_code,302)
        self.assertNotIn(b"1997-02-15",bytes(GeoDeclaration.objects.get().encrypted))
        self.assertGreater(geo.facts(self.user.pk,self.today).age,18)
        self.record(self.profile())
        self.assertEqual(geo.facts(self.user.pk,self.today).issue,"age_conflict")

    def test_profile_status_and_unknown(self):
        obj=self.profile("x")
        for country,state,reason in [("x","approved","invalid"),("ES","rejected","unverified"),
                                     ("ES","pending","pending"),("","not_started","unknown")]:
            obj.country=country
            obj.status=state
            obj.save()
            self.assertEqual(geo.facts(self.user.pk,self.today).issue,reason)

    def test_inconsistent_sources(self):
        self.active()
        self.record(self.profile(),code="ES")
        watch.periodic()
        self.assertTrue(Event.objects.filter(reason="conflict",state="open").exists())
        self.assertGreater(watch.summary()["discrepancies"],0)

    def test_expired_declaration(self):
        self.record(self.profile(),expires=self.today-timedelta(days=2))
        self.assertEqual(geo.facts(self.user.pk,self.today).issue,"stale")

    def test_corrupted_record_not_a_404(self):
        self.record(self.profile(),birth=None)
        self.assertEqual(geo.facts(self.user.pk,self.today).issue,"invalid")
        self.assertFalse(aml.entry_restricted(self.user))
        CountryRule.objects.create(code="CO",enforce=True,min_age=18,reference="Ejemplo anterior")
        self.assertTrue(aml.entry_restricted(self.user))
        self.assertNotEqual(self.client.post("/deposit/").status_code,404)

    def test_observer_nonretroactive_and_idempotent(self):
        make_account(self.user,account_type="ECN")
        self.active()
        make_account(self.user,account_type="DEMO")
        watch.periodic()
        self.assertEqual(GeoCycle.objects.latest("pk").result,"ok")
        self.assertFalse(Event.objects.exists())
        acc=make_account(self.user,account_type="ECN")
        before=TradingAccount.objects.filter(pk=acc.pk).values().get()
        watch.periodic()
        watch.periodic()
        self.assertEqual(Event.objects.get().reason,"unknown")
        self.assertEqual(TradingAccount.objects.filter(pk=acc.pk).values().get(),before)

    def test_synthetic_open_pending_merge_trigger(self):
        self.active()
        self.profile()
        acc=make_account(self.user,account_type="ECN")
        order=PendingOrder.objects.create(account=acc,symbol="XAUUSD",side="BUY",qty=1,trigger_price=10,order_type="LIMIT")
        for merge,kind in [(True,"market"),(False,"pending_trigger")]:
            LotExecutionEvent.objects.create(account=acc,symbol="XAUUSD",side="BUY",qty=1,execution_price=10,
                                            merged=merge,entry_path=kind)
        watch.periodic()
        self.assertEqual(Event.objects.filter(channel="trading",result="flag").count(),3)
        order.refresh_from_db()
        self.assertEqual(order.status,"PENDING")

    def test_psp_luma_and_withdrawal_observed_only(self):
        self.active()
        self.profile()
        make_deposit(self.user)
        LumaQuote.objects.create(user=self.user,gross_usdt=30,fee_usdt=3,net_usdt=27,usd_per_usdt=1,
                                 credit_usd=27,project_slug="test",customer_ref="demo")
        w=WithdrawalRequest.objects.create(user=self.user,amount_usd=12,crypto_currency="btc",wallet_address="fixture")
        watch.periodic()
        for k in ["deposit","luma","withdraw"]:
            self.assertEqual(Event.objects.get(channel=k).result,self.actions[k])
        w.refresh_from_db()
        self.assertEqual(w.status,"pending")

    def test_wallet_and_external_challenges(self):
        self.active()
        self.profile()
        wallet=make_wallet(self.user,initial_balance=D(500))
        p=make_challenge_product(price_usd=D(150))
        self.client.post(reverse("simulator:challenge_wallet_purchase",args=[p.pk]))
        self.assertTrue(ChallengeEnrollment.objects.filter(user=self.user).exists())
        dep=make_deposit(self.user)
        dep.challenge_product=p
        dep.save()
        watch.periodic()
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance,D(350))
        self.assertEqual(Event.objects.filter(channel="challenge",result="flag").count(),2)

    def test_wallet_transfer_and_exit(self):
        self.active()
        self.profile()
        wallet=make_wallet(self.user,initial_balance=D(500))
        acc=make_account(self.user,account_type="ECN",balance=D(50))
        for source,target in [("wallet",f"acc:{acc.pk}"),(f"acc:{acc.pk}","wallet")]:
            self.client.post("/accounts/transfer/",{"from":source,"to":target,"amount":"15"})
        watch.periodic()
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance,D(500))
        self.assertEqual(Event.objects.filter(channel="fund",result="flag").count(),1)

    def test_free_account_and_demo(self):
        self.active()
        self.profile()
        make_wallet(self.user,initial_balance=D(500))
        for product in [_make_demo_product(),_make_real_product()]:
            self.client.post("/accounts/create/",{"product_id":product.pk,"amount":"100"})
        self.assertEqual(TradingAccount.objects.filter(user=self.user).count(),2)
        self.assertFalse(aml.entry_restricted(self.user))

    @patch("simulator.ratelimit.rate_check",return_value=(True,0))
    def test_signup(self,limit):
        self.active()
        self.client.logout()
        self.client.post("/register/",dict(_VALID_REGISTER))
        self.assertTrue(get_user_model().objects.filter(username=_VALID_REGISTER["username"]).exists())

    def test_review_history_and_version(self):
        self.active()
        make_deposit(self.user)
        watch.periodic()
        event=Event.objects.get()
        staff_login(self.client,self.a)
        data=dict(action="review",key=event.pk,revision="0",step="assigned")
        self.assertEqual(self.action(**data).status_code,302)
        self.assertEqual(self.action(**data).status_code,409)
        data.update(revision=1,step="escalated")
        self.assertEqual(self.action(**data).status_code,302)
        staff_login(self.client,self.b)
        self.assertContains(self.client.get(self.admin),"Prueba interna")
        for rev,step in [(2,"assigned"),(3,"resolved")]:
            data.update(revision=rev,step=step)
            self.assertEqual(self.action(**data).status_code,302)
        self.assertEqual(GeoReview.objects.count(),4)
        self.assertEqual(watch.summary()["pending"],0)
        watch.periodic()
        self.assertEqual(Event.objects.get().state,"resolved")

    def test_monitor_applies_after_commit_only(self):
        self.active()
        make_deposit(self.user)
        with self.captureOnCommitCallbacks(execute=True):
            call_command("scan_compliance",apply=True,stdout=StringIO())
            self.assertFalse(Event.objects.exists())
        self.assertTrue(Event.objects.filter(channel="deposit").exists())

    def test_monitor_failure_isolated_and_retry(self):
        self.active()
        with self.assertLogs("simulator.geography_watch",level="ERROR"),patch.object(watch,"events",side_effect=RuntimeError):
            watch.periodic()
        self.assertEqual(GeoCycle.objects.get().result,"error")
        watch.periodic()
        self.assertEqual(GeoCycle.objects.latest("pk").result,"ok")

    def test_summaries_no_identifiers(self):
        self.active()
        make_deposit(self.user)
        watch.periodic()
        staff_login(self.client,self.a)
        OwnerRoot.objects.create(user=self.a,established_by="internal-test")
        for name in ["simulator:ops_panel","simulator:crm_metrics"]:
            self.assertContains(self.client.get(reverse(name)),"Centro de Restricciones Geográficas")
        self.assertNotIn("subject",watch.summary())


    def test_updated_residence_new_evaluation_preserves_original(self):
        self.active()
        make_deposit(self.user)
        watch.periodic()
        prior=Event.objects.get()
        self.profile()
        watch.periodic()
        watch.periodic()
        prior.refresh_from_db()
        self.assertEqual(prior.reason,"unknown")
        self.assertEqual(Event.objects.filter(channel="deposit",result="flag").count(),1)

    def test_no_catchup_from_retired_interval(self):
        first=self.active()
        make_deposit(self.user,payment_id="first")
        off=self.active(base=first.pk,channels={})
        make_deposit(self.user,payment_id="paused")
        watch.periodic()
        self.assertFalse(GeoCycle.objects.exists())
        new=self.active(base=off.pk,channels={k:"review" for k in geo.CHANNELS})
        make_deposit(self.user,payment_id="new")
        self.profile()
        watch.periodic()
        self.assertEqual(set(Event.objects.filter(channel="deposit",origin="psp").values_list("version",flat=True)),
                         {first.pk,new.pk})
        self.assertEqual(Event.objects.filter(origin="psp").count(),2)

    def test_inconsistency_advice(self):
        self.active()
        self.record(self.profile(),code="ES")
        self.assertEqual(geo.prompt(self.user),"review")
        _make_real_product()
        self.assertContains(self.client.get(reverse("simulator:account_open")),"Consultar mi verificación")
        with patch("simulator.luma_payments.enabled",return_value=False),patch("simulator.psp.source",return_value="nowpayments"),patch("simulator.psp.guard"):
            self.assertContains(self.client.get("/deposit/"),"Consultar mi verificación")
