from datetime import timedelta
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch
from pathlib import Path
from threading import Barrier, Thread

from cryptography.fernet import Fernet
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from simulator.models import KYCProfile, ResidenceProof, TOTPDevice
from simulator.residence import LIMIT
from simulator.tests.factories import make_user


def document():
    buf = BytesIO()
    Image.new("RGB", (80, 50), "teal").save(buf, "PNG")
    return SimpleUploadedFile("ensayo.png", buf.getvalue(), content_type="image/png")


@override_settings(APP_ENV="development", RESIDENCE_TEST_KEY=Fernet.generate_key())
class ResidenceReviewTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.profile = KYCProfile.objects.create(user=self.user, status="approved", country="País de prueba")
        self.staff = make_user(is_staff=True)
        self.client.force_login(self.user)
        self.today = timezone.localdate()
        self.url = reverse("simulator:kyc") + "?paso=domicilio"
        self.panel = reverse("simulator:kyc")

    def send(self, date=None, previous=0, image=None):
        return self.client.post(self.url, dict(previous=previous, issued=date or self.today,
            address="Dirección ficticia 123", image=document() if image is None else image))

    def uploaded(self):
        self.assertRedirects(self.send(), self.panel, fetch_redirect_response=False)
        proof = ResidenceProof.objects.get()
        self.change = reverse("admin:simulator_residenceproof_change", args=(proof.pk,))
        self.image = reverse("admin:simulator_residenceproof_image", args=(proof.pk,))
        return proof

    def review(self, user=None, verified=True, grant=True):
        actor = user or self.staff
        if grant:
            actor.user_permissions.add(*Permission.objects.filter(content_type__app_label="simulator",
                codename__in=["view_kycprofile", "change_kycprofile", "view_residenceproof",
                              "change_residenceproof"]))
        TOTPDevice.objects.get_or_create(user=actor, defaults={"confirmed": True, "secret": "fixture"})
        self.client.force_login(actor)
        session = self.client.session
        session["2fa_verified"] = verified
        session.save()

    def test_requires_identity_and_user_session(self):
        self.profile.status = "pending"
        self.profile.save()
        self.assertNotContains(self.client.get(self.panel), "Enviar comprobante")
        self.assertEqual(self.send().status_code, 404)
        self.client.logout()
        self.assertEqual(self.send().status_code, 302)
        self.assertFalse(ResidenceProof.objects.exists())

    @patch("simulator.residence.KEY_FILE", Path("/dev/null/no-key"))
    def test_disabled_without_dedicated_key(self):
        for toggle in [dict(RESIDENCE_TEST_KEY=b"invalid"), dict(RESIDENCE_TEST_KEY=None),
                       dict(APP_ENV="production"), dict(APP_ENV="staging")]:
            with self.settings(**toggle):
                self.assertEqual(self.send().status_code, 404)
                self.assertNotContains(self.client.get(self.panel), "Enviar comprobante")
        self.assertFalse(ResidenceProof.objects.exists())

    def test_validity_and_file_content(self):
        for days in (1, -90):
            self.assertEqual(self.send(self.today+timedelta(days=days)).status_code, 400)
        for value in [b"imagen no valida", b"x"*(LIMIT+1)]:
            self.assertEqual(self.send(image=SimpleUploadedFile("prueba.png", value)).status_code, 400)
        self.assertFalse(ResidenceProof.objects.exists())
        self.assertEqual(self.send(self.today-timedelta(days=89)).status_code, 302)
        self.assertEqual(ResidenceProof.objects.get().valid_until, self.today)

    def test_customer_display_and_duplicate(self):
        response = self.client.get(self.panel)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertContains(response, "Enviar comprobante")
        self.client.cookies["django_language"] = "en"
        self.assertContains(self.client.get(self.panel), "Submit proof of address")
        proof = self.uploaded()
        self.assertNotIn("Dirección ficticia".encode(), bytes(proof.evidence))
        self.assertNotIn(b"ensayo.png", bytes(proof.evidence))
        self.assertEqual(self.send().status_code, 302)
        self.assertNotContains(self.client.get(self.panel), "Submit proof of address")
        self.assertEqual(ResidenceProof.objects.count(), 1)

    def test_admin_requires_permissions_and_two_factor_even_for_image(self):
        self.uploaded()
        for verified, grant in [(True, False), (False, True)]:
            self.review(verified=verified, grant=grant)
            for url in [self.change, self.image]:
                self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.client.post(self.change, dict(decision="approved", checked="yes")).status_code, 403)
        self.assertIsNone(ResidenceProof.objects.get().reviewer_id)

    def test_cannot_review_own_proof(self):
        self.uploaded()
        self.user.is_staff=True
        self.user.save()
        self.review(self.user)
        self.assertEqual(self.client.get(self.image).status_code, 404)
        self.assertEqual(self.client.post(self.change, dict(decision="approved", checked="yes")).status_code, 404)

    def test_approval_logged_once_and_does_not_change_identity(self):
        proof = self.uploaded()
        self.review()
        self.assertContains(self.client.get(reverse("admin:simulator_residenceproof_changelist")), str(proof.pk))
        self.assertContains(self.client.get(self.change), "Dirección ficticia 123")
        response = self.client.get(self.image)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(Image.open(BytesIO(response.content)).format, "JPEG")
        self.assertEqual(self.client.post(self.change, dict(decision="approved")).status_code, 400)
        self.assertEqual(self.client.post(self.change, dict(decision="approved", checked="yes")).status_code, 302)
        self.assertEqual(self.client.post(self.change, dict(decision="rejected", reason="date")).status_code, 409)
        proof.refresh_from_db()
        self.assertEqual((proof.state, proof.reviewer_id), ("approved", self.staff.pk))
        log = LogEntry.objects.get(object_id=str(proof.pk), content_type__model="residenceproof")
        self.assertNotIn("ficticia", log.change_message)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.panel), "Domicilio verificado")
        self.profile.refresh_from_db()
        self.assertIsNone(self.profile.reviewed_at)

    def test_reject_requires_known_reason_and_fresh_submission(self):
        old = self.uploaded()
        self.review()
        self.assertEqual(self.client.post(self.change, dict(decision="rejected", reason="otra")).status_code, 400)
        self.assertEqual(self.client.post(self.change, dict(decision="rejected", reason="unclear")).status_code, 302)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.panel), "El comprobante no se lee bien.")
        self.send()
        self.assertEqual(ResidenceProof.objects.count(), 1)
        self.send(previous=old.pk)
        self.assertEqual(list(ResidenceProof.objects.values_list("state", flat=True)), ["pending", "rejected"])

    def test_expired_pending_cannot_be_approved_and_can_be_replaced(self):
        proof = self.uploaded()
        with patch("simulator.residence.timezone.localdate", return_value=self.today+timedelta(days=90)):
            self.review()
            self.assertEqual(self.client.post(self.change, dict(decision="approved", checked="yes")).status_code, 409)
            self.client.force_login(self.user)
            self.assertContains(self.client.get(self.panel), "El comprobante venció")
            self.assertEqual(self.send(self.today+timedelta(days=90), previous=proof.pk).status_code, 302)
            self.assertEqual(ResidenceProof.objects.count(), 2)

    def test_invalid_key_and_country_change_fail_closed(self):
        self.uploaded()
        self.review()
        with self.settings(RESIDENCE_TEST_KEY=Fernet.generate_key()):
            self.assertEqual(self.client.get(self.image).status_code, 404)
        self.profile.country = "Cambio"
        self.profile.save()
        self.assertEqual(self.client.post(self.change, dict(decision="approved", checked="yes")).status_code, 400)

    def test_read_only_staff_and_unconfirmed_device(self):
        proof = self.uploaded()
        self.staff.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="simulator", codename__in=["view_kycprofile","view_residenceproof"]))
        self.review(grant=False)
        self.assertEqual(self.client.get(self.image).status_code, 200)
        self.assertEqual(self.client.post(self.change, dict(decision="approved", checked="yes")).status_code, 403)
        TOTPDevice.objects.filter(user=self.staff).update(confirmed=False)
        self.assertEqual(self.client.get(self.image).status_code, 403)
        proof.refresh_from_db()
        self.assertEqual(proof.state, "pending")

    def test_approved_residence_renewal_keeps_previous_decision(self):
        proof = self.uploaded()
        self.review()
        self.assertEqual(self.client.post(self.change, dict(decision="approved", checked="yes")).status_code, 302)
        self.client.force_login(self.user)
        self.assertNotContains(self.client.get(self.panel), "Enviar comprobante")
        after = self.today + timedelta(days=90)
        with patch("simulator.residence.timezone.localdate", return_value=after):
            page = self.client.get(self.panel)
            self.assertContains(page, "El comprobante venció")
            self.assertNotContains(page, "Domicilio verificado")
            self.assertEqual(self.send(after, previous=proof.pk).status_code, 302)
        self.assertEqual(list(ResidenceProof.objects.values_list("state", flat=True)), ["pending", "approved"])

    def test_csrf_required_on_both_forms(self):
        self.uploaded()
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.user)
        self.assertEqual(self.send().status_code, 403)
        self.review()
        self.assertEqual(self.client.post(self.change, dict(decision="approved", checked="yes")).status_code, 403)

    def test_original_kyc_media_restricted_and_not_cached(self):
        with TemporaryDirectory() as directory, self.settings(MEDIA_ROOT=directory):
            self.profile.document_front = document()
            self.profile.save()
            url=reverse("simulator:secure_kyc_media", args=(self.profile.pk, "document_front"))
            response=self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(response["Content-Security-Policy"], "sandbox")
            self.assertTrue(b"".join(response.streaming_content).startswith(b"\x89PNG"))
            self.assertTrue(response.closed)
            self.client.force_login(make_user())
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_identity_staff_cannot_decide_own_case_or_act_with_view_only(self):
        control = admin.site._registry[KYCProfile]
        req = RequestFactory().get("/admin/")
        req.user = self.staff
        self.staff.user_permissions.add(Permission.objects.get(
            content_type__app_label="simulator", codename="view_kycprofile"))
        self.assertNotIn("approve_kyc", control.get_actions(req))
        self.assertNotIn("reject_kyc", control.get_actions(req))
        self.staff.is_superuser = True
        case = KYCProfile.objects.create(user=self.staff, status="pending")
        self.assertFalse(control.has_change_permission(req, case))
        with patch.object(control, "message_user"):
            control.approve_kyc(req, KYCProfile.objects.filter(pk=case.pk))
            control.reject_kyc(req, KYCProfile.objects.filter(pk=case.pk))
        case.refresh_from_db()
        self.assertEqual(case.status, "pending")

    @patch("simulator.tasks.send_email_async.delay")
    def test_registration_then_identity_then_optional_address(self, send):
        client = Client(enforce_csrf_checks=True)
        register = client.get("/register/")
        self.assertEqual(register.status_code, 200)
        response = client.post("/register/", {
            "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
            "username": "demo_ficticio", "email": "ficticio@example.org",
            "password1": "Registro!49127sample", "password2": "Registro!49127sample",
        })
        self.assertRedirects(response, reverse("simulator:accounts"), fetch_redirect_response=False)
        user = get_user_model().objects.get(username="demo_ficticio")
        self.assertEqual(int(client.session["_auth_user_id"]), user.pk)
        self.assertEqual(client.get(response.url).status_code, 200)
        self.assertFalse(ResidenceProof.objects.exists())
        page = client.get(self.panel)
        self.assertContains(page, 'name="document_front"')
        self.assertNotContains(page, "Enviar comprobante")
        self.assertIn("no-store", page["Cache-Control"])
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            result = client.post(self.panel, {
                "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
                "country": "Colombia", "legal_name": "Persona ficticia",
                "document_type": "national_id", "document_front": document()})
            self.assertRedirects(result, self.panel, fetch_redirect_response=False)
            profile = KYCProfile.objects.get(user=user)
            self.assertEqual(profile.status, "pending")
            self.assertNotContains(client.get(self.panel), "Enviar comprobante")
            from simulator.tests.test_audit03_compliance_trail import _run_approve
            self.staff.is_superuser = True
            _run_approve(KYCProfile.objects.filter(pk=profile.pk), self.staff)
            page = client.get(self.panel)
            self.assertContains(page, "Este paso es opcional")
            self.assertContains(page, self.url)
            self.assertFalse(ResidenceProof.objects.exists())
            self.assertEqual(client.get(reverse("simulator:accounts")).status_code, 200)
            result = client.post(self.url, {
                "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
                "previous": "0", "issued": self.today, "address": "Calle de prueba 1",
                "image": document()})
            self.assertRedirects(result, self.panel, fetch_redirect_response=False)
            self.assertEqual(ResidenceProof.objects.get(profile=profile).state, "pending")
            profile.refresh_from_db()
            self.assertTrue(profile.is_approved)

    def test_trusted_key_file_only(self):
        from simulator import residence
        from types import SimpleNamespace
        with self.settings(APP_ENV="production"), patch.object(residence, "KEY_FILE") as path:
            path.read_bytes.return_value = Fernet.generate_key()
            for uid, mode, ok in [(0, 0o100640, True), (0, 0o100644, False), (1, 0o100640, False)]:
                path.lstat.return_value = SimpleNamespace(st_uid=uid, st_mode=mode, st_nlink=1)
                self.assertEqual(residence.enabled(), ok)
            path.lstat.side_effect = PermissionError
            self.assertFalse(residence.enabled())


@override_settings(APP_ENV="development", RESIDENCE_TEST_KEY=Fernet.generate_key())
class ResidenceRaceTests(TransactionTestCase):
    def test_simultaneous_uploads(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL row locks")
        owner = make_user()
        profile = KYCProfile.objects.create(user=owner, status="approved", country="Test")
        clients = [Client(), Client()]
        for client in clients:
            client.force_login(owner)
        url = reverse("simulator:kyc") + "?paso=domicilio"
        barrier = Barrier(2)
        outcomes = []

        def upload(client):
            try:
                barrier.wait(timeout=10)
                response = client.post(url, dict(previous=0, issued=timezone.localdate(),
                                                  address="Test address", image=document()))
                outcomes.append(response.status_code)
            except Exception as exc:
                outcomes.append(type(exc).__name__)
            finally:
                connection.close()

        threads = [Thread(target=upload, args=(client,)) for client in clients]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(outcomes, [302, 302])
        self.assertEqual(ResidenceProof.objects.filter(profile=profile).count(), 1)
