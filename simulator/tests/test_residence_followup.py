from datetime import timedelta
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.db import transaction
from django.test import TestCase, override_settings, RequestFactory
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from simulator.models import ResidenceFollowUp, ResidenceProof
from simulator.residence_notices import dispatch_due, schedule_decision
from simulator.residence_status import annotate_status
from simulator.templatetags.residence_tags import residence_summary
from simulator.tests import test_residence as fixtures


@override_settings(APP_ENV="development", RESIDENCE_TEST_KEY=Fernet.generate_key())
class FollowUpTests(TestCase):
    setUp = fixtures.ResidenceReviewTests.setUp
    send = fixtures.ResidenceReviewTests.send
    uploaded = fixtures.ResidenceReviewTests.uploaded
    review = fixtures.ResidenceReviewTests.review

    def decide(self, approved=True):
        self.review()
        data = dict(decision="approved", checked="yes") if approved else dict(decision="rejected", reason="date")
        self.assertEqual(self.client.post(self.change, data).status_code, 302)
        self.client.force_login(self.user)

    def test_changed_after_approval(self):
        first = self.uploaded()
        self.decide()
        self.profile.country = "Otro"
        self.profile.save()
        page = self.client.get(self.panel)
        self.assertNotContains(page, "Domicilio verificado")
        self.assertContains(page, "país actual")
        self.assertEqual(annotate_status(ResidenceProof.objects.all()).get().validity_code, "changed")
        self.send(previous=first.pk)
        self.assertEqual(ResidenceProof.objects.count(), 2)
        self.assertEqual(ResidenceProof.objects.get(pk=first.pk).state, "approved")

    def test_pending_changed_country_can_replace_once(self):
        first = self.uploaded()
        self.profile.country = "Otro"
        self.profile.save()
        self.send(previous=first.pk)
        self.send(previous=first.pk)
        self.assertEqual(ResidenceProof.objects.count(), 2)
        self.review()
        self.assertEqual(self.client.post(self.change, dict(decision="approved", checked="yes")).status_code, 409)
        self.assertContains(self.client.get(self.change), "Históricos")

    def test_legacy_owner_only(self):
        self.uploaded()
        self.decide()
        ResidenceFollowUp.objects.all().delete()
        self.assertContains(self.client.get(self.panel), "Domicilio verificado")
        self.profile.country = "Otro"
        self.profile.save()
        self.assertNotContains(self.client.get(self.panel), "Domicilio verificado")
        self.review()
        with patch("simulator.residence.read_proof", side_effect=AssertionError):
            self.assertContains(self.client.get(reverse("admin:simulator_residenceproof_changelist")),
                                "Contrastar país en detalle")
        self.assertContains(self.client.get(self.change), "País distinto")
        self.assertFalse(ResidenceFollowUp.objects.exists())

    def test_invalid_upload_keeps_both_forms(self):
        page = self.send(self.today + timedelta(days=1))
        for name in ("residence-title", "aml-title", "Revisa los datos"):
            self.assertContains(page, name, status_code=400)

    def test_renewal_window_and_rejected_renewal(self):
        proof = self.uploaded()
        self.decide()
        with patch("simulator.residence.timezone.localdate", return_value=proof.valid_until-timedelta(days=16)):
            self.assertNotContains(self.client.get(self.panel), "Enviar comprobante")
            self.send(previous=proof.pk)
            self.assertEqual(ResidenceProof.objects.count(), 1)
        day = proof.valid_until-timedelta(days=15)
        with patch("simulator.residence.timezone.localdate", return_value=day):
            self.assertContains(self.client.get(self.panel), "Puedes renovar ahora")
            self.assertContains(self.send(previous=proof.pk), "más reciente", status_code=400)
            self.send(day, previous=proof.pk)
            self.send(day, previous=proof.pk)
            self.assertEqual(ResidenceProof.objects.count(), 2)
            page = self.client.get(self.panel)
            self.assertContains(page, "Domicilio verificado")
            self.assertContains(page, "En revisión")
            self.assertNotContains(page, "Enviar comprobante")
            self.change = reverse("admin:simulator_residenceproof_change", args=[ResidenceProof.objects.first().pk])
            self.decide(False)
            self.assertContains(self.client.get(self.panel), "Domicilio verificado")
        with patch("simulator.residence.timezone.localdate", return_value=proof.valid_until):
            self.assertContains(self.client.get(self.panel), "Domicilio verificado")
        with patch("simulator.residence.timezone.localdate", return_value=proof.valid_until+timedelta(days=1)):
            self.assertNotContains(self.client.get(self.panel), "Domicilio verificado")

    def test_renewal_replaces_not_overwrites(self):
        proof = self.uploaded()
        self.decide()
        with patch("simulator.residence.timezone.localdate", return_value=proof.valid_until):
            self.send(proof.valid_until, previous=proof.pk)
            self.change = reverse("admin:simulator_residenceproof_change", args=[ResidenceProof.objects.first().pk])
            self.decide()
            rows = annotate_status(ResidenceProof.objects.all())
            self.assertEqual(list(rows.values_list("validity_code", flat=True)), ["current", "history"])
            self.assertEqual(list(rows.values_list("state", flat=True)), ["approved", "approved"])

    def test_validity_boundaries_in_admin(self):
        proof = self.uploaded()
        self.decide()
        self.review()
        for days, code in [(16, "current"), (15, "soon"), (0, "soon"), (-1, "expired")]:
            with self.subTest(days=days), patch("simulator.residence.timezone.localdate",
                                                return_value=proof.valid_until-timedelta(days=days)):
                page = self.client.get(reverse("admin:simulator_residenceproof_changelist"),
                                       dict(ultimo="1", vigencia=code, ambito="unassigned"))
                self.assertEqual(page.context["cl"].result_count, 1)
                self.assertNotContains(page, "Dirección ficticia")

    def summary(self, mode="ops", scope="unassigned", verified=True):
        name = "ops_panel" if mode == "ops" else "crm_metrics"
        req = RequestFactory().get(reverse("simulator:"+name))
        req.user = self.staff
        req.session = {"2fa_verified": verified}
        return {"request": req, "mode": mode, "account_scope": scope}

    def test_staff_controls_and_filtered_links(self):
        self.uploaded()
        self.review()
        for mode in ("ops", "metrics"):
            context = self.summary(mode)
            info = residence_summary(context, mode)
            self.assertIn("residence-overview", render_to_string("simulator/residence_summary.html", context))
            self.assertEqual(sum(count for _, count, _ in info["rows"]), 1)
            for _, count, link in info["rows"]:
                page = self.client.get(link)
                self.assertEqual(page.context["cl"].result_count, count)
            for scope in ("real", "demo"):
                info = residence_summary(self.summary(mode, scope), mode)
                self.assertFalse(sum(count for _, count, _ in info["rows"]))
            self.assertIsNone(residence_summary(self.summary(mode, verified=False), mode))

    def test_staff_without_permission_no_summary(self):
        self.uploaded()
        self.review(grant=False)
        self.assertIsNone(residence_summary(self.summary(), "ops"))

    def set_email(self, local="client"):
        self.user.email = local + "@example.invalid"
        self.user.save(update_fields=["email"])

    @patch("simulator.tasks.send_email_async.delay")
    def test_approval_and_reminder_once(self, send):
        self.set_email()
        proof = self.uploaded()
        with self.captureOnCommitCallbacks(execute=True):
            self.decide()
            send.assert_not_called()
        send.assert_called_once()
        self.assertNotIn("ficticia", send.call_args.kwargs["message"])
        due = ResidenceFollowUp.objects.get().due_at
        self.assertEqual(timezone.localdate(due), proof.valid_until-timedelta(days=15))
        with patch("simulator.residence_notices.timezone.now", return_value=due):
            dispatch_due()
            dispatch_due()
        self.assertEqual(send.call_count, 2)
        self.assertIn("renovarlo", send.call_args.kwargs["message"])

    @patch("simulator.tasks.send_email_async.delay")
    def test_rejected_retry_once(self, send):
        self.set_email()
        self.uploaded()
        send.side_effect = RuntimeError
        with self.captureOnCommitCallbacks(execute=True):
            self.decide(False)
        row = ResidenceFollowUp.objects.get()
        self.assertEqual(row.attempts, 1)
        send.side_effect = None
        with patch("simulator.residence_notices.timezone.now", return_value=row.due_at):
            dispatch_due()
            dispatch_due()
        self.assertEqual(send.call_count, 2)
        self.assertIn("motivo", send.call_args.kwargs["message"])
        self.assertIsNone(ResidenceFollowUp.objects.get().due_at)

    @patch("simulator.tasks.send_email_async.delay")
    def test_rollback_no_notice(self, send):
        self.set_email()
        proof = self.uploaded()
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            schedule_decision(proof, "approved", self.profile, self.profile.country)
            transaction.set_rollback(True)
        dispatch_due()
        send.assert_not_called()

    @patch("simulator.tasks.send_email_async.delay")
    def test_new_recipient_never_receives_old_decision(self, send):
        self.set_email()
        self.uploaded()
        self.decide()
        self.set_email("other")
        dispatch_due()
        send.assert_not_called()

    @patch("simulator.tasks.send_email_async.delay")
    def test_pending_renewal_suppresses_reminder(self, send):
        self.set_email()
        proof = self.uploaded()
        self.decide()
        dispatch_due()
        due = ResidenceFollowUp.objects.get().due_at
        with patch("simulator.residence.timezone.localdate", return_value=timezone.localdate(due)):
            self.send(timezone.localdate(), previous=proof.pk)
            self.assertEqual(ResidenceProof.objects.count(), 2)
        with patch("simulator.residence_notices.timezone.now", return_value=due):
            dispatch_due()
        send.assert_called_once()

    @patch("simulator.tasks.send_email_async.delay")
    def test_no_unverified_email(self, send):
        from simulator.models import EmailVerification
        self.set_email()
        self.uploaded()
        self.decide()
        EmailVerification.objects.filter(user=self.user).update(verified=False)
        dispatch_due()
        send.assert_not_called()

    @patch("simulator.tasks.send_email_async.delay")
    def test_short_lived_approval_merged_reminder(self, send):
        self.set_email()
        self.send(self.today-timedelta(days=80))
        self.change = reverse("admin:simulator_residenceproof_change", args=[ResidenceProof.objects.get().pk])
        self.decide()
        dispatch_due()
        self.assertIn("renovarlo", send.call_args.kwargs["message"])
        self.assertIsNone(ResidenceFollowUp.objects.get().due_at)
        send.assert_called_once()

    @patch("simulator.residence_notices.dispatch_due")
    def test_monitor_is_read_only_unless_applied(self, dispatch):
        from django.core.management import call_command
        call_command("scan_compliance")
        dispatch.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("scan_compliance", apply=True)
        dispatch.assert_called_once()

    def test_summary_does_not_expose_staff_own_proof(self):
        self.uploaded()
        self.user.is_staff = True
        self.user.save()
        self.review(self.user)
        context = self.summary()
        context["request"].user = type(self.user).objects.get(pk=self.user.pk)
        self.assertFalse(sum(count for _, count, _ in residence_summary(context, "ops")["rows"]))
