"""Manual identity review with fictional documents, staff and in-memory email."""
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib import admin
from django.contrib.messages.storage.cookie import CookieStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from simulator.identity import Decision
from simulator.models import (BrokerAuditEvent, CustomerNotice, KYCProfile, KYCRequirement,
                              KYCReview, TOTPDevice)
from .factories import make_account, make_user, make_wallet
from .test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified


def signed_login(client, actor):
    if actor.is_staff and not TOTPDevice.objects.filter(user=actor).exists():
        _make_totp_device(actor)
    client.force_login(actor)
    if actor.is_staff:
        _set_2fa_verified(client)


def answer(profile, reviewer, outcome="approved", reason=""):
    form = Decision(profile, reviewer)
    values = dict(ticket=form.initial["ticket"], outcome=outcome, reason=reason)
    if outcome == "approved":
        values.update(dict.fromkeys(form.checks, "on"))
    return {form.add_prefix(k): v for k, v in values.items()}


def confirm(qs, reviewer, outcome, reason=None):
    if not TOTPDevice.objects.filter(user=reviewer).exists():
        _make_totp_device(reviewer)
    rows = list(qs.filter(status="pending").exclude(user=reviewer))
    data = {"confirm_kyc": "1", "_selected_action": [p.pk for p in rows]}
    for row in rows:
        note = reason if reason is not None else row.rejection_reason or "Vuelve a adjuntar el frente."
        data.update(answer(row, reviewer, outcome, note if outcome == "rejected" else ""))
    request = RequestFactory().post("/admin/", data)
    request.user = reviewer
    request.session = {"2fa_verified": True}
    request._messages = CookieStorage(request)
    ma = admin.site._registry[KYCProfile]
    with TestCase.captureOnCommitCallbacks(execute=True):
        return (ma.approve_kyc if outcome == "approved" else ma.reject_kyc)(request, qs)


class ManualReview(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(self.settings(MEDIA_ROOT=temp.name))
        self.client_user = make_user(email="cliente@example.invalid")
        self.staff = make_user(is_staff=True, is_superuser=True)
        self.staff_client = Client()
        signed_login(self.staff_client, self.staff)
        self.client.force_login(self.client_user)
        self.url = reverse("simulator:kyc")
        self.listing = reverse("admin:simulator_kycprofile_changelist")
        self.rule_url = reverse("admin:simulator_kycrequirement_changelist")
        self.mail = self.enterContext(patch("simulator.tasks.send_email_async.delay"))

    def payload(self, **data):
        from .test_residence import document
        return {"legal_name": "Persona de prueba", "document_type": "national_id",
                "country": "Colombia", "document_front": document(), **data}

    def submit(self, **data):
        self.assertEqual(self.client.post(self.url, self.payload(**data)).status_code, 302)
        return KYCProfile.objects.get(user=self.client_user)

    def detail(self, profile):
        return reverse("admin:simulator_kycprofile_change", args=[profile.pk])

    def review(self, profile, **kw):
        data = answer(profile, self.staff)
        data.update({f"{profile.pk}-{k}": v for k, v in kw.items()})
        with self.captureOnCommitCallbacks(execute=True):
            return self.staff_client.post(self.detail(profile), dict(confirm_kyc="1", **data))

    def test_policy_default_matches_original(self):
        profile = self.submit()
        self.assertTrue(profile.is_pending)
        self.assertEqual(KYCReview.objects.get().required, [])
        self.assertFalse(KYCRequirement.objects.exists())
        self.assertFalse(self.mail.called)

    def test_requirements_per_type_and_frozen_at_submission(self):
        from .test_residence import document
        KYCRequirement.objects.create(document_type="national_id", number=True, back=True, selfie=True)
        r = self.client.post(self.url, self.payload())
        self.assertSetEqual(set(r.context["form"].errors), {"document_number", "document_back", "selfie"})
        self.assertFalse(KYCReview.objects.exists())
        profile = self.submit(document_number="TEST-1", document_back=document(), selfie=document())
        KYCRequirement.objects.update(number=False, back=False, selfie=False)
        self.assertEqual(KYCReview.objects.get().required, ["document_number", "document_back", "selfie"])
        self.assertEqual(self.review(profile, photo="").status_code, 200)
        self.assertEqual(self.review(profile).status_code, 302)
        self.assertIn("photo", KYCReview.objects.get().checks)

    def test_other_type_and_prior_application_unchanged(self):
        KYCRequirement.objects.create(document_type="national_id", number=True)
        p = self.submit(document_type="passport")
        KYCRequirement.objects.create(document_type="passport", selfie=True)
        self.assertEqual(self.review(p).status_code, 302)
        p.refresh_from_db()
        self.assertTrue(p.is_approved)

    def test_policy_admin_requires_verified_superuser(self):
        self.assertEqual(self.staff_client.get(self.rule_url).status_code, 200)
        other = make_user(is_staff=True)
        signed_login(self.staff_client, other)
        self.assertEqual(self.staff_client.get(self.rule_url).status_code, 403)
        self.staff_client = Client()
        self.staff_client.force_login(self.staff)
        self.assertIn(self.staff_client.get(self.rule_url).status_code, [302, 403])

    def test_admin_rule_creation_only_affects_future_submissions(self):
        result = self.staff_client.post(reverse("admin:simulator_kycrequirement_add"),
                                        dict(document_type="drivers_license", back="on", _save="Save"))
        self.assertEqual(result.status_code, 302)
        self.assertTrue(KYCRequirement.objects.get().back)
        self.assertEqual(KYCProfile.objects.count(), 0)
        self.assertContains(self.client.get(self.url), 'id="kyc-rules"')

    def test_rejected_formats_and_file_limit(self):
        for field, name, data in (("selfie", "photo.pdf", b"%PDF-1.4\n%%EOF"),
                                  ("document_front", "id.pdf", b"truncated"),
                                  ("document_back", "document.jpg", b"not a photo"),
                                  ("document_front", "id.png", b"0" * (5 * 1024 * 1024 + 1))):
            with self.subTest(name=name):
                r = self.client.post(self.url, self.payload(**{field: SimpleUploadedFile(name, data)}))
                self.assertIn(field, r.context["form"].errors)
        self.assertFalse(KYCReview.objects.exists())

    def test_pdf_document(self):
        from io import BytesIO
        from reportlab.pdfgen import canvas
        doc = BytesIO()
        page = canvas.Canvas(doc)
        page.drawString(30, 40, "Ficticio")
        page.save()
        self.assertTrue(self.submit(document_front=SimpleUploadedFile("prueba.pdf", doc.getvalue())).is_pending)

    def test_review_link_and_manual_approval_exactly_once(self):
        p = self.submit()
        r = self.staff_client.get(self.detail(p))
        self.assertContains(r, reverse("simulator:secure_kyc_media", args=[p.pk, "document_front"]))
        self.assertNotContains(r, "/media/kyc/")
        self.assertNotContains(r, 'name="status"')
        self.assertEqual(self.review(p).status_code, 302)
        self.assertEqual(self.review(p).status_code, 403)
        p.refresh_from_db()
        self.assertTrue(p.is_approved)
        self.assertEqual(p.reviewed_by, self.staff)
        record = KYCReview.objects.get()
        self.assertEqual(record.decided_at, p.reviewed_at)
        self.assertEqual(record.notice, "queued")
        self.assertEqual(BrokerAuditEvent.objects.filter(event_type="compliance.kyc_approved").count(), 1)
        self.mail.assert_called_once()

    def test_decision_does_not_accept_simple_status_edit(self):
        p = self.submit()
        self.assertEqual(self.staff_client.post(self.detail(p), {"status": "approved"}).status_code, 403)
        p.refresh_from_db()
        self.assertTrue(p.is_pending)
        self.mail.assert_not_called()

    def test_individual_review_requires_manual_confirmation(self):
        p = self.submit()
        for key in ["visual", "identity", "validity", "ticket"]:
            self.assertEqual(self.review(p, **{key: ""}).status_code, 200)
        self.mail.assert_not_called()
        p.refresh_from_db()
        self.assertTrue(p.is_pending)

    def test_reject_requires_reason_and_resubmission_needs_new_evidence(self):
        from .test_residence import document
        p = self.submit(selfie=document(), document_back=document())
        self.assertEqual(self.review(p, outcome="rejected", reason=" ").status_code, 200)
        self.mail.assert_not_called()
        self.assertEqual(self.review(p, outcome="rejected", reason="  Corregir imagen  ").status_code, 302)
        self.assertContains(self.client.get(self.url), "Corregir imagen")
        self.assertEqual(self.client.post(self.url, self.payload(document_front="")).status_code, 200)
        again = self.submit()
        self.assertFalse(again.selfie or again.document_back)
        self.assertNotEqual(again.document_front.name, p.document_front.name)
        self.assertEqual(KYCReview.objects.count(), 2)
        self.assertEqual(KYCReview.objects.get(decision="rejected").reason, "Corregir imagen")
        self.assertEqual(self.review(p).status_code, 200)
        again.refresh_from_db()
        self.assertTrue(again.is_pending)
        self.mail.assert_called_once()

    def test_batch_first_step_only_previews_and_requires_each_check(self):
        p = self.submit()
        self.client_user = make_user()
        self.client.force_login(self.client_user)
        q = self.submit()
        common = {"_selected_action": [p.pk, q.pk], "action": "approve_kyc"}
        result = self.staff_client.post(self.listing, common)
        self.assertContains(result, "Confirmar decisiones")
        self.assertFalse(KYCReview.objects.exclude(decision="").exists())
        params = {**common, "confirm_kyc": "1", **answer(p, self.staff), **answer(q, self.staff)}
        self.assertEqual(self.staff_client.post(self.listing, {**params, f"{q.pk}-visual": ""}).status_code, 200)
        self.assertFalse(KYCReview.objects.exclude(decision="").exists())
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.staff_client.post(self.listing, params).status_code, 302)
        self.assertEqual(KYCReview.objects.filter(decision="approved").count(), 2)
        self.assertEqual(self.mail.call_count, 2)

    def test_batch_rejection_with_individual_reason(self):
        p = self.submit()
        common = {"_selected_action": [p.pk], "action": "reject_kyc", "confirm_kyc": "1"}
        bad = {**common, **answer(p, self.staff, "rejected", " ")}
        self.assertContains(self.staff_client.post(self.listing, bad), "Explica al cliente")
        self.assertTrue(KYCProfile.objects.get().is_pending)
        with self.captureOnCommitCallbacks(execute=True):
            self.staff_client.post(self.listing, {**common, **answer(p, self.staff, "rejected", "Falta nitidez")})
        self.assertEqual(KYCReview.objects.get().reason, "Falta nitidez")
        self.mail.assert_called_once()

    def test_no_self_review_or_unverified_decision(self):
        p = self.submit()
        self.staff_client = Client()
        self.staff_client.force_login(self.staff)
        self.assertEqual(self.review(p).status_code, 403)
        p.user = self.staff
        p.save()
        signed_login(self.staff_client, self.staff)
        self.assertEqual(self.review(p).status_code, 403)
        self.assertTrue(KYCProfile.objects.get().is_pending)

    def test_preexisting_pending_without_snapshot(self):
        p = KYCProfile.objects.create(user=self.client_user, legal_name="Prueba", country="Colombia",
            document_type="passport", submitted_at=timezone.now() - timedelta(days=1),
            status="pending", document_front="kyc/documents/test.jpg")
        KYCRequirement.objects.create(document_type="passport", number=True)
        self.assertEqual(self.review(p).status_code, 302)
        self.assertEqual(KYCReview.objects.get().required, [])

    def test_rollback_never_enqueues(self):
        from django.db import transaction
        p = self.submit()
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            self.staff_client.post(self.detail(p), dict(confirm_kyc="1", **answer(p, self.staff)))
            transaction.set_rollback(True)
        self.assertTrue(KYCProfile.objects.get().is_pending)
        self.assertEqual(KYCReview.objects.get().decision, "")
        self.mail.assert_not_called()

    def test_failed_dispatch_visible_without_duplicate_decision(self):
        p = self.submit()
        self.mail.side_effect = RuntimeError("test")
        self.assertEqual(self.review(p).status_code, 302)
        self.assertEqual(KYCReview.objects.get().notice, "failed")
        self.assertContains(self.staff_client.get(self.detail(p)), "Aviso sin enviar")
        self.assertTrue(KYCProfile.objects.get().is_approved)

    def test_reviewer_missing_file_cannot_approve_empty_front(self):
        p = self.submit()
        p.document_front = None
        p.save()
        self.assertContains(self.review(p), "Falta documentación")
        self.assertTrue(KYCProfile.objects.get().is_pending)

    def test_reviewer_cannot_apply_other_reviewers_confirmation(self):
        p = self.submit()
        signed_login(self.staff_client, make_user(is_staff=True, is_superuser=True))
        self.assertContains(self.review(p), "expediente cambió")
        self.assertTrue(KYCProfile.objects.get().is_pending)

    def test_resend_from_home_and_withdrawal_with_csrf(self):
        client = Client(enforce_csrf_checks=True)
        person = make_user(email_verified=False, email="registro@example.invalid")
        make_wallet(person)
        make_account(user=person)
        client.force_login(person)
        url = reverse("simulator:resend_verification")
        for page in ("/home/", "/withdraw/"):
            r = client.get(page)
            self.assertContains(r, f'method="post" action="{url}"')
            self.assertNotContains(r, f'href="{url}"')
            self.assertEqual(client.post(url).status_code, 403)
            with patch("simulator.onboarding.handoff") as queue:
                self.assertEqual(client.post(url, {"csrfmiddlewaretoken": client.cookies["csrftoken"].value}).status_code, 302)
                queue.assert_called_once()
            self.assertEqual(CustomerNotice.objects.filter(user_id=person.pk, state="pending", kind="verify").count(), 1)
