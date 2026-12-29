"""Defensive checks with synthetic clients, ephemeral test keys and isolated media."""
import io
import shutil
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from django.test import RequestFactory

from cryptography.fernet import Fernet
from django.contrib.sessions.models import Session
from django.core.management import call_command, CommandError
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone

from simulator import privacy_vault as vault, privacy
from simulator.models import KYCProfile, KYCRequirement, LoginSessionLease
from simulator.privacy_models import PrivacyAccess, PrivacyCase, PrivacyRule, PrivacyVersion
from simulator.tests import test_identity as ident
from simulator.tests.test_residence import document
from simulator.tests.test_staff_access import employee

OLD, NEW = Fernet.generate_key(), Fernet.generate_key()


@override_settings(APP_ENV="development", PRIVACY_TEST_KEYS=[OLD], STAFF_ACCESS_ENFORCED=True)
class PrivacyTests(TestCase):
    setUp = ident.ManualReview.setUp
    submit = ident.ManualReview.submit
    payload = ident.ManualReview.payload
    review = ident.ManualReview.review
    detail = ident.ManualReview.detail

    def actor(self, *permissions):
        c = Client()
        ident.signed_login(c,employee(*permissions))
        return c

    def center(self):
        return reverse("admin:simulator_privacy_center")

    def post(self, op, status=302, who=None, **kwargs):
        response = (who or self.staff_client).post(self.center(),{"op":op,"kind":"identity",**kwargs})
        self.assertEqual(response.status_code,status)
        return response

    def sign(self, op, **kwargs):
        return self.post(op,who=self.actor("view_privacy_center","approve_privacy"),**kwargs)

    def rule(self):
        self.post("propose",days=1,reference="PD-200")
        self.sign("accept",version=1)

    def case(self, action, ref=1, subject=1, **kwargs):
        self.post("open",action=action,subject=subject,reference=f"PD-{ref}",**kwargs)

    def aged(self):
        p = self.submit()
        old = timezone.now()-timedelta(days=5)
        KYCProfile.objects.filter(pk=p.pk).update(status="rejected",reviewed_at=old,updated_at=old,submitted_at=old)
        self.rule()
        return p

    def file(self,p):
        return reverse("simulator:secure_kyc_media",args=[p.pk,"document_front"])

    def test_center_and_access(self):
        self.assertContains(self.staff_client.get(reverse("admin:index")),self.center())
        self.assertNotEqual(self.client.get(self.center()).status_code,200)
        self.assertEqual(self.actor().get(self.center()).status_code,403)
        c = self.actor("view_privacy_center")
        r = c.get(self.center())
        self.assertContains(r,"Inventario y conservación")
        self.assertNotContains(r,"Registrar</button>")
        self.assertNotContains(r,"Descargar totales")
        self.assertIn("no-store",r["Cache-Control"])

    def test_no_second_factor(self):
        c = Client()
        c.force_login(employee("view_privacy_center","view_kycprofile","view_kyc_original"))
        self.assertNotEqual(c.get(self.center()).status_code,200)
        self.assertNotEqual(c.get(self.file(self.submit())).status_code,200)

    def test_csrf(self):
        c = Client(enforce_csrf_checks=True)
        ident.signed_login(c,self.staff)
        self.post("export",who=c,status=403)

    def test_reader_cannot_propose(self):
        self.post("propose",who=self.actor("view_privacy_center"),reference="PD-444",days=30,status=403)
        self.assertFalse(PrivacyRule.objects.exists())

    def test_rule_needs_other_signer_and_exact_version(self):
        self.post("propose",days=5,reference="PD-17")
        self.post("accept",version=1,status=403)
        self.sign("accept",version=2,status=400)
        self.assertIsNone(PrivacyRule.objects.get().days)
        self.sign("accept",version=1)
        self.assertEqual(PrivacyRule.objects.get().days,5)
        self.sign("accept",version=1,status=400)

    def test_bad_reference_and_invalid_expiry(self):
        self.post("propose",days=1,reference="test@example.invalid",status=400)
        self.post("propose",days=0,reference="PD-24",status=400)
        self.assertFalse(PrivacyRule.objects.exists())

    def test_access_and_rectification_are_requests_only(self):
        p = self.submit()
        for i,action in enumerate(["access","rectify"]):
            self.case(action,i,p.pk)
            self.sign("sign",case=PrivacyCase.objects.latest("pk").pk)
        p.refresh_from_db()
        self.assertTrue(p.is_pending)
        self.assertEqual(PrivacyCase.objects.filter(state="reviewed").count(),2)

    def test_hold_requires_other_signer_to_release(self):
        self.case("hold")
        self.case("release",2)
        case = PrivacyCase.objects.get(action="release")
        self.post("sign",case=case.pk,status=403)
        self.assertEqual(privacy.summary()["holds"],1)
        self.sign("sign",case=case.pk)
        self.assertEqual(privacy.summary()["holds"],0)
        self.sign("sign",case=case.pk,status=400)

    def test_no_policy_or_pending_profile_never_eligible(self):
        p = self.submit()
        self.case("erase",subject=p.pk,status=400)
        self.rule()
        self.case("mask",subject=p.pk,status=400)
        self.case("erase",kind="treasury",status=400)

    def test_hold_after_proposal_stops_signature(self):
        p = self.aged()
        self.case("erase",subject=p.pk)
        self.case("hold",2,p.pk)
        self.sign("sign",case=PrivacyCase.objects.get(action="erase").pk,status=400)
        self.assertTrue(Path(p.document_front.path).exists())

    def test_new_version_stops_signature(self):
        p = self.aged()
        self.case("mask",subject=p.pk)
        self.submit()
        self.sign("sign",case=PrivacyCase.objects.get().pk,status=400)

    def test_simulation_keeps_evidence(self):
        p = self.aged()
        data = Path(p.document_front.path).read_bytes()
        self.case("erase",subject=p.pk)
        self.sign("sign",case=PrivacyCase.objects.get().pk)
        p.refresh_from_db()
        self.assertEqual(PrivacyCase.objects.get().state,"simulated")
        self.assertEqual(Path(p.document_front.path).read_bytes(),data)
        self.assertEqual(PrivacyVersion.objects.count(),1)

    def test_duplicate_reference(self):
        self.case("access")
        self.case("access",status=400)
        self.assertEqual(PrivacyCase.objects.count(),1)

    def test_number_and_upload_encrypted_but_owner_reads(self):
        f = document()
        data = f.read()
        f.seek(0)
        p = self.submit(document_number="FICTICIO-37",document_front=f)
        self.assertTrue(vault.protected(p))
        self.assertNotIn(data,Path(p.document_front.path).read_bytes())
        self.assertNotIn(b"FICTICIO-37",bytes(PrivacyVersion.objects.get().sealed))
        self.assertEqual(vault.number(p),"FICTICIO-37")
        r = self.client.get(self.file(p))
        self.assertEqual(b"".join(r.streaming_content),data)
        self.assertIn("no-store",r["Cache-Control"])

    def test_mask_and_reveal_separation(self):
        p = self.submit(document_number="FICTICIO-37")
        c = self.actor("view_kycprofile")
        r = c.get(self.detail(p))
        self.assertNotContains(r,"FICTICIO-37")
        self.assertNotContains(r,p.document_number)
        self.assertNotContains(r,self.file(p))
        self.assertEqual(c.get(self.file(p)).status_code,404)
        url = reverse("admin:simulator_privacy_reveal")
        self.assertEqual(c.post(url,{"profile":p.pk}).status_code,403)
        c = self.actor("view_kycprofile","reveal_kyc_number")
        self.assertEqual(c.get(url).status_code,405)
        r = c.post(url,{"profile":p.pk})
        self.assertContains(r,"FICTICIO-37")
        self.assertIn("no-store",r["Cache-Control"])
        self.assertTrue(PrivacyAccess.objects.filter(action="número",outcome="ok").exists())
        self.assertFalse(PrivacyAccess.objects.filter(action__contains="FICTICIO").exists())
        self.assertEqual(c.get(self.file(p)).status_code,404)

    def test_rejection_preserves_three_originals(self):
        p = self.submit(document_back=document(),selfie=document())
        self.assertEqual(self.review(p,outcome="rejected",reason="Repetir imagen de prueba").status_code,302)
        new = self.submit()
        self.assertFalse(new.selfie or new.document_back)
        self.assertEqual(PrivacyVersion.objects.count(),2)
        self.assertEqual(vault.version(p).originals,3)
        self.assertEqual(vault.version(new).originals,1)
        self.assertNotEqual(p.document_number,new.document_number)

    def test_legacy_source_preserved(self):
        with self.settings(PRIVACY_TEST_KEYS=[]):
            p = self.submit(document_number="ANTERIOR-37")
            self.assertFalse(vault.protected(p))
            self.assertEqual(self.review(p,outcome="rejected",reason="Repetir imagen de prueba").status_code,302)
        path = Path(p.document_front.path)
        data = path.read_bytes()
        self.submit()
        v = PrivacyVersion.objects.get(encrypted_files=False)
        self.assertEqual(vault.metadata(v,vault.ring())["number"],"ANTERIOR-37")
        self.assertEqual(path.read_bytes(),data)

    def test_invalid_key_never_falls_back_to_plaintext(self):
        with self.settings(PRIVACY_TEST_KEYS=[b"incorrect"]):
            r = self.client.post(self.url,self.payload(document_number="TEST-1"))
            self.assertContains(r,"almacenamiento protegido")
        self.assertFalse(PrivacyVersion.objects.exists())
        self.assertFalse(KYCProfile.objects.filter(status="pending").exists())

    def test_authentication_error_is_audited(self):
        p = self.submit()
        with self.settings(PRIVACY_TEST_KEYS=[NEW]):
            self.assertEqual(self.client.get(self.file(p)).status_code,404)
            self.assertTrue(PrivacyAccess.objects.filter(outcome="error").exists())
            self.assertEqual(self.staff_client.post(reverse("admin:simulator_privacy_reveal"),
                             {"profile":p.pk}).status_code,503)

    def test_corrupt_front_never_streamed(self):
        p = self.submit(selfie=document())
        Path(p.document_front.path).write_bytes(Path(p.selfie.path).read_bytes())
        self.assertEqual(self.client.get(self.file(p)).status_code,404)
        with self.assertRaises(CommandError):
            call_command("privacy_check","--files",stdout=io.StringIO())

    def test_rotation_and_restored_media_inventory(self):
        from django.conf import settings
        p = self.submit(document_number="TEST-1")
        self.case("hold",subject=p.pk)
        with TemporaryDirectory() as tmp:
            restored = shutil.copytree(settings.MEDIA_ROOT,Path(tmp)/"restored")
            (restored/"kyc"/"unlinked-test-private.png").write_bytes(b"synthetic")
            with self.settings(PRIVACY_TEST_KEYS=[NEW,OLD],MEDIA_ROOT=str(restored)):
                self.assertEqual(vault.number(p),"TEST-1")
                r = self.client.get(self.file(p))
                self.assertTrue(b"".join(r.streaming_content))
                out = io.StringIO()
                call_command("privacy_check","--files",stdout=out)
                self.assertIn("sin referencia 1",out.getvalue())
                self.assertNotIn("unlinked",out.getvalue())
                self.assertEqual(privacy.summary()["holds"],1)

    def test_csv_only_counts(self):
        self.submit(document_number="TEST-SECRET")
        self.post("export",who=self.actor("view_privacy_center"),status=403)
        r = self.post("export",status=200)
        self.assertIn(b"denegado",r.content)
        self.assertNotIn(b"TEST-SECRET",r.content)
        self.assertNotIn(b"@",r.content)
        self.assertTrue(PrivacyAccess.objects.filter(action="resumen CSV",outcome="ok").exists())

    def test_expiry_preview_keeps_rows(self):
        old = timezone.now()-timedelta(hours=1)
        lease = LoginSessionLease.objects.create(user=self.client_user,session_digest="1"*64,expires_at=old,absolute_expires_at=old)
        Session.objects.create(session_key="x"*32,expire_date=old,session_data="synthetic")
        for _ in range(2):
            call_command("privacy_check",stdout=io.StringIO())
        self.assertTrue(LoginSessionLease.objects.filter(pk=lease.pk).exists())
        self.assertGreaterEqual(privacy.technical()["sessions"],1)

    def test_email_task_redacts_content_and_result(self):
        from simulator.tasks import send_email_async
        with self.assertLogs("simulator.tasks",level="INFO") as logs:
            result = send_email_async.run("PRIVADO-37","texto",["test@example.invalid"])
        self.assertEqual(result["recipient_count"],1)
        self.assertNotIn("@",str(logs.output)+str(result))
        self.assertNotIn("PRIVADO-37",str(logs.output))

    @override_settings(RESIDENCE_TEST_KEY=OLD)
    def test_aml_matches_number_after_encryption(self):
        from .test_aml import declaration
        from .test_aml_center import sources
        from simulator import aml_screening
        p = self.submit(document_number="ABC123")
        self.assertEqual(self.review(p).status_code,302)
        p.refresh_from_db()
        self.assertEqual(self.client.post(self.url+"?paso=cumplimiento",declaration()).status_code,302)
        sources()
        check = aml_screening.inspect(p.declarations.get(),p,aml_screening.catalog())
        self.assertTrue(check.candidate)

    def test_decryption_required_for_approval(self):
        KYCRequirement.objects.create(document_type="national_id",number=True)
        p = self.submit(document_number="TEST-1")
        with self.settings(PRIVACY_TEST_KEYS=[NEW]):
            self.assertEqual(self.review(p).status_code,200)
        p.refresh_from_db()
        self.assertTrue(p.is_pending)

    def test_ops_and_metrics_show_only_aggregates(self):
        from simulator.templatetags.retention_tags import privacy_summary
        self.case("hold",subject=591761)
        for url in ("simulator:ops_panel","simulator:crm_metrics"):
            request = RequestFactory().get(reverse(url))
            request.user = self.staff
            request.session = self.staff_client.session
            data = privacy_summary({"request":request})
            self.assertEqual(data,dict(holds=1,rules=0,pending=0,failures=0))
            request.user = self.client_user
            self.assertIsNone(privacy_summary({"request":request}))

    def test_changed_policy_invalidates_request(self):
        p = self.aged()
        self.case("mask",subject=p.pk)
        self.post("propose",days=2,reference="PD-400")
        self.sign("accept",version=2)
        self.sign("sign",case=PrivacyCase.objects.get().pk,status=400)
        self.assertEqual(PrivacyCase.objects.get().state,"pending")

    def test_resubmission_with_unreadable_history_does_not_replace_it(self):
        p = self.submit()
        self.assertEqual(self.review(p,outcome="rejected",reason="Repetir imagen de prueba").status_code,302)
        with self.settings(PRIVACY_TEST_KEYS=[NEW]):
            self.assertContains(self.client.post(self.url,self.payload()),"almacenamiento protegido")
        self.assertEqual(PrivacyVersion.objects.count(),1)
        self.assertEqual(KYCProfile.objects.get(pk=p.pk).document_number,p.document_number)
