"""Isolated checks using fictitious profiles and ledger rows."""
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from simulator import aml, luma_views
from simulator.aml_models import ComplianceAlert as Alert, ComplianceEntry, ComplianceRun, CountryRule, DueDiligence
from simulator.models import KYCProfile, TradingAccount, TOTPDevice, WalletTransaction as Tx
from simulator.tests.factories import make_user, make_wallet
from simulator.tests.test_residence import document
from simulator.tests.test_kyc_no_gate_accounts import _make_demo_product, _make_real_product


def declaration(**params):
    fields = dict(previous=0, birth="1990-02-28", expires=timezone.localdate()+timedelta(days=90),
                  source="salary", purpose="personal", pep="no")
    return {**fields, **params}


def staff_login(client, actor, verified=True, perms=True):
    if perms:
        actor.user_permissions.add(*Permission.objects.filter(content_type__app_label="simulator",
            content_type__model__in=["kycprofile", "duediligence", "compliancealert"]))
    TOTPDevice.objects.get_or_create(user=actor, defaults={"confirmed":True, "secret":"test"})
    client.force_login(actor)
    session = client.session
    session["2fa_verified"] = verified
    session.save()


@override_settings(APP_ENV="development", RESIDENCE_TEST_KEY=Fernet.generate_key())
class ComplianceChecks(TestCase):
    def setUp(self):
        self.client_user = make_user()
        self.staff = make_user(is_staff=True)
        self.profile = KYCProfile.objects.create(user=self.client_user, country="Colombia", status="approved", legal_name="Persona de ensayo")
        self.client.force_login(self.client_user)
        self.url = reverse("simulator:kyc")
        self.endpoint = self.url+"?paso=cumplimiento"
        self.today = timezone.localdate()

    def send(self, **params):
        return self.client.post(self.endpoint, declaration(**params))

    def submit(self, **params):
        self.assertEqual(self.send(**params).status_code, 302)
        self.obj = self.profile.declarations.first()
        self.view = reverse("admin:simulator_duediligence_change", args=[self.obj.pk])
        self.decision = dict(sanctions_source="Sanciones de ensayo", sanctions_checked=self.today, reason="Ensayo de cumplimiento", risk="medium", revision=0, pep="negative",
                             sanctions="negative", source="Referencia ficticia", checked=self.today,
                             next_check=self.today+timedelta(days=90), state="done")
        return self.obj

    def scan(self, apply=True, **params):
        buf = StringIO()
        call_command("scan_compliance", apply=apply, stdout=buf, **params)
        return buf.getvalue()

    def test_english_form_and_country_catalog(self):
        self.client.cookies["django_language"] = "en"
        res = self.client.get(self.url)
        self.assertContains(res, "Compliance information")
        self.assertContains(res, "Employment")
        self.assertEqual(len(aml.COUNTRIES), 249)
        self.assertEqual(aml.country_code("co"), "CO")
        self.assertEqual(aml.country_code("Spain"), "ES")
        self.assertFalse(aml.country_code("Not a country"))

    def test_encrypted_not_autocleared(self):
        row = self.submit(pep="yes")
        self.assertNotIn(b"1990-02-28", bytes(row.data))
        self.assertEqual(aml.details(row)[0]["pep"], "yes")
        self.assertEqual((row.state,row.sanctions,row.pep,row.risk), ("new","pending","pending",""))
        self.assertEqual(Alert.objects.get().rule, "pep")
        self.assertNotContains(self.client.get(self.url), "1990-02-28")
        with self.assertRaises(Http404):
            aml.decrypt("other", row.data)

    def test_legacy_identity_status_retained(self):
        self.assertFalse(CountryRule.objects.exists())
        self.submit(pep="unsure")
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.status,"approved")
        self.assertFalse(aml.entry_restricted(self.client_user))

    def test_pending_identity_and_no_profile(self):
        self.profile.status = "pending"
        self.profile.save()
        self.submit()
        staff_login(self.client, self.staff)
        self.assertEqual(self.client.post(self.view,self.decision).status_code,400)
        self.client.force_login(make_user())
        self.assertEqual(self.send().status_code,404)

    def test_session_and_csrf(self):
        c = Client(enforce_csrf_checks=True)
        c.force_login(self.client_user)
        self.assertEqual(c.post(self.endpoint, declaration()).status_code,403)
        self.client.logout()
        self.assertEqual(self.send().status_code,302)
        self.assertFalse(DueDiligence.objects.exists())

    def test_invalid_and_stale_input(self):
        for kw in [dict(birth=self.today),dict(expires=""),dict(indefinite="on"),
                   dict(expires=self.today-timedelta(days=1)),dict(pep="bad"),dict(source="")]:
            self.assertEqual(self.send(**kw).status_code,400)
        self.send(previous=88)
        self.assertFalse(DueDiligence.objects.exists())
        self.submit(indefinite="on",expires="")
        self.send()
        self.assertIsNone(DueDiligence.objects.get().expires)

    def test_no_plaintext_fallback(self):
        with self.settings(RESIDENCE_TEST_KEY=b""):
            self.assertNotContains(self.client.get(self.url),"aml-title")
            self.assertEqual(self.send().status_code,404)
            self.assertFalse(DueDiligence.objects.exists())

    def test_staff_permissions_and_2fa(self):
        self.submit()
        for verified, grant in [(True,False),(False,True)]:
            staff_login(self.client,self.staff,verified,grant)
            self.assertIn(self.client.get(self.view).status_code,(302,403,404))
            self.assertIn(self.client.post(self.view,self.decision).status_code,(302,403,404))
        self.assertFalse(ComplianceEntry.objects.exists())

    def test_no_self_review(self):
        self.submit()
        self.client_user.is_staff = True
        self.client_user.save()
        staff_login(self.client,self.client_user)
        self.assertIn(self.client.post(self.view,self.decision).status_code,(403,404))
        self.assertFalse(ComplianceEntry.objects.exists())

    def test_manual_decision_requirements(self):
        from .test_aml_center import sources
        from simulator.aml_screening import inspect, catalog
        self.submit()
        sources()
        self.decision["screening"] = inspect(self.obj, self.profile, catalog()).pk
        staff_login(self.client,self.staff)
        self.assertContains(self.client.get(self.view),"1990-02-28")
        for kw in [dict(source=""),dict(checked=""),dict(checked=self.today+timedelta(days=1)),
                   dict(next_check=self.today),dict(pep="pending"),dict(sanctions="possible"),
                   dict(sanctions="match"),dict(checked=self.today-timedelta(days=2)),dict(risk="")]:
            self.assertEqual(self.client.post(self.view,{**self.decision,**kw}).status_code,400)
        self.assertEqual(self.client.post(self.view,self.decision).status_code,302)
        self.assertEqual(self.client.post(self.view,self.decision).status_code,409)
        self.assertNotIn(b"Ensayo",bytes(ComplianceEntry.objects.get().record))
        self.assertFalse(LogEntry.objects.filter(change_message__contains="Ensayo").exists())
        self.assertContains(self.client.get(self.view),"Ensayo de cumplimiento")
        self.client.force_login(self.client_user)
        self.assertNotContains(self.client.get(self.url),"Ensayo de cumplimiento")

    def test_match_and_resolution(self):
        self.submit()
        staff_login(self.client,self.staff)
        res = self.client.post(self.view,{**self.decision,"state":"review","sanctions":"possible"})
        self.assertEqual(res.status_code,302)
        alert = Alert.objects.get(rule="match")
        url = reverse("admin:simulator_compliancealert_change",args=[alert.pk])
        self.assertContains(self.client.get(url),"Referencia")
        for rev,state,status in [(0,"closed",400),(0,"check",302),(0,"closed",409),
                                 (1,"escalate",302),(2,"closed",400),(3,"check",409)]:
            res = self.client.post(url,dict(revision=rev,state=state,reason="Investigación ficticia"))
            self.assertEqual(res.status_code,status)
        self.assertEqual(alert.entries.count(),2)
        alert.refresh_from_db()
        self.assertEqual(alert.state,"escalate")

    def test_forced_renewal_and_permissions(self):
        row = self.submit()
        row.expires = self.today-timedelta(days=1)
        row.save()
        self.scan()
        self.assertTrue(Alert.objects.filter(rule="expired").exists())
        self.assertEqual(self.send(previous=row.pk).status_code,400)
        bad = SimpleUploadedFile("bad.png",b"bad")
        self.assertEqual(self.send(previous=row.pk,image=bad).status_code,400)
        self.assertEqual(self.send(previous=row.pk,image=document()).status_code,302)
        newest = self.profile.declarations.first()
        self.assertNotEqual(newest.pk,row.pk)
        url = reverse("admin:simulator_aml_image",args=[newest.pk])
        self.assertIn(self.client.get(url).status_code,(302,403,404))
        staff_login(self.client,self.staff)
        self.assertEqual(self.client.post(self.view,self.decision).status_code,409)
        image = self.client.get(url)
        self.assertEqual(image["Content-Type"],"image/jpeg")
        self.assertIn("no-store", image["Cache-Control"])

    def test_country_rules_manual_only(self):
        rule = CountryRule.objects.create(code="CO",min_age=21,reference="fixture")
        self.submit(birth=self.today-timedelta(days=19*365))
        self.assertEqual(Alert.objects.get().rule,"age")
        self.assertFalse(aml.entry_restricted(self.client_user))
        rule.enforce = True
        rule.save()
        self.assertTrue(aml.entry_restricted(self.client_user))
        self.assertFalse(aml.entry_restricted(make_user()))

    def test_no_unconfirmed_rule(self):
        url = reverse("admin:simulator_countryrule_add")
        staff_login(self.client,self.staff)
        self.assertEqual(self.client.get(url).status_code,403)
        self.staff.is_superuser = True
        self.staff.save()
        staff_login(self.client,self.staff)
        fields = dict(code="CO", min_age=19, reference="fixture", enforce="on")
        # The legacy editor cannot activate restrictions, even with a confirmation.
        self.assertEqual(self.client.post(url,fields).status_code,403)
        self.assertEqual(self.client.post(url,{**fields,"confirm":"on"}).status_code,403)
        self.assertFalse(CountryRule.objects.exists())
        rule = CountryRule.objects.create(code="CO",min_age=19,reference="fixture")
        edit = reverse("admin:simulator_countryrule_change",args=[rule.pk])
        self.assertEqual(self.client.post(edit,dict(min_age=20,reference="updated")).status_code,403)
        rule.refresh_from_db()
        self.assertEqual((rule.code,rule.min_age,rule.enforce),("CO",19,False))

    @patch("simulator.tasks.send_email_async")
    def test_restricted_country_preserves_demo(self, email):
        CountryRule.objects.create(code="CO",restricted=True,enforce=True,reference="fixture")
        make_wallet(self.client_user)
        self.client.post("/accounts/create/",{"product_id":_make_demo_product().pk})
        self.assertEqual(TradingAccount.objects.filter(user=self.client_user).count(),1)
        self.client.post("/accounts/create/",{"product_id":_make_real_product().pk,"amount":"100"})
        self.assertEqual(TradingAccount.objects.filter(user=self.client_user).count(),1)

    @patch("simulator.luma_pilot.deposit_allowed",return_value=True)
    @patch("simulator.luma_views.enabled",return_value=True)
    def test_both_deposit_routes(self, enabled, allowed):
        req = RequestFactory().post("/deposit/")
        req.user = self.client_user
        self.assertFalse(aml.entry_restricted(req.user))
        CountryRule.objects.create(code="CO",restricted=True,enforce=True,reference="fixture")
        self.assertEqual(luma_views.checkout(req).status_code,403)
        self.assertContains(self.client.post("/deposit/"),"política",status_code=403)

    def tx(self,wallet,kind,ago=0):
        row = Tx.objects.create(wallet=wallet,tx_type=kind,amount=-1 if kind=="WITHDRAW" else 1,balance_after=10)
        if ago:
            Tx.objects.filter(pk=row.pk).update(created_at=timezone.now()-timedelta(minutes=ago))

    def test_repeated_run_readonly_and_exclusions(self):
        self.submit()
        wallet = make_wallet(self.client_user)
        for kind in ["TRANSFER_IN","TRANSFER_OUT","FUNDED_PAYOUT","BONUS","CORRECTION","COMMISSION"]:
            self.tx(wallet,kind)
        self.scan()
        self.assertFalse(Alert.objects.exists())
        for kind in ["DEPOSIT"]*4+["WITHDRAW"]:
            self.tx(wallet,kind)
        initial = list(Tx.objects.values())
        self.assertIn("Simulación", self.scan(False))
        self.assertFalse(Alert.objects.exists())
        self.scan()
        self.scan()
        self.assertCountEqual(Alert.objects.values_list("rule",flat=True),["repeated","flow"])
        self.assertEqual(list(Tx.objects.values()),initial)
        self.assertEqual(ComplianceRun.objects.count(),1)

    def test_time_and_wallet_boundaries(self):
        w = make_wallet(self.client_user)
        self.tx(w, "DEPOSIT",61)
        self.tx(make_wallet(make_user()),"DEPOSIT")
        self.tx(w, "WITHDRAW")
        self.scan(False)
        self.assertFalse(ComplianceRun.objects.exists())
        self.scan()
        self.assertEqual(Alert.objects.get().rule,"missing")
        with self.assertRaises(CommandError):
            self.scan(minutes=0)

    def test_monitor_rechecks_new_policies(self):
        row = self.submit(expires=self.today+timedelta(days=15))
        row.next_check = self.today
        row.save()
        CountryRule.objects.create(code="CO",restricted=True,reference="fixture")
        self.scan()
        self.scan()
        self.assertCountEqual(Alert.objects.values_list("rule",flat=True),["expiring","review","country"])

    def test_replaced_identity_needs_current_declaration(self):
        old = self.submit()
        self.profile.submitted_at = timezone.now()
        self.profile.save()
        self.assertContains(self.client.get(self.url),"aml_birth")
        self.assertEqual(self.send(previous=old.pk).status_code,302)
        self.assertEqual(self.profile.declarations.count(),2)

    def test_form_country_is_canonical_and_not_free_text(self):
        from simulator.forms import KYCProfileForm
        for value in ("CO","Colombia","co"):
            form = KYCProfileForm({"country": value})
            form.is_valid()
            self.assertEqual(form.cleaned_data["country"],"Colombia")
        self.assertIn("country", KYCProfileForm({"country":"Invalid Country"}).errors)

    def test_no_active_rules_does_not_gate_deposit(self):
        self.profile.delete()
        with patch("simulator.luma_pilot.deposit_allowed",return_value=True), \
                patch("simulator.luma_views.enabled",return_value=True), \
                patch("simulator.views._is_email_verified",return_value=False):
            req = RequestFactory().post("/deposit/")
            req.user = self.client_user
            result = luma_views.checkout(req)
            self.assertContains(result,"correo",status_code=403)
        self.assertFalse(KYCProfile.objects.filter(user=self.client_user).exists())

    def test_overdue_monitor_recovers_backlog(self):
        self.submit()
        wallet = make_wallet(self.client_user)
        ComplianceRun.objects.create(pk=1,last_success=timezone.now()-timedelta(days=3))
        self.tx(wallet,"DEPOSIT",3000)
        self.tx(wallet,"WITHDRAW",2990)
        self.scan()
        self.assertEqual(Alert.objects.get().rule,"flow")
