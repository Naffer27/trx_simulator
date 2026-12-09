from decimal import Decimal
from unittest import SkipTest
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import Client, TestCase, override_settings
from django.urls import reverse

if not apps.is_installed("pamm_wallet"):
    raise SkipTest("Solo para el portal aislado.")

from simulator.audit import EV_WITHDRAW_WEBHOOK_MANUAL_REVIEW
from simulator.models import AuditLog, BrokerLedger, Deposit, PayoutAttempt, PayoutWebhookEvent, WalletTransaction, WithdrawalRequest
from simulator.wallet_ledger import get_or_create_wallet, reconcile_wallet
from . import payments
from .models import Pool, TrialPayment
from .persistent import ROLES
from .rehearsal import seed
from .services import request_movement


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PortalFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pool, cls.people = seed(dict.fromkeys(ROLES, "clave-ficticia"))

    def browser(self, name):
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.get("/").status_code, 302)
        self.post(client, reverse("login"), username=name, password="clave-ficticia")
        return client

    def post(self, client, path, *, expected=302, **data):
        page = client.get(path)
        self.assertEqual(page.status_code, 200)
        data["csrfmiddlewaretoken"] = client.cookies[settings.CSRF_COOKIE_NAME].value
        response = client.post(path, data)
        self.assertEqual(response.status_code, expected, response.content[:250])
        return response

    def test_fund_card_confirms_one_wallet_contribution(self):
        client = self.browser("inversor-c")
        path = reverse("aporte", args=[self.pool.pk])
        wallet = self.people["inversor-c"].wallet
        for entry in ("/", reverse("explorar", args=[self.pool.pk])):
            self.assertContains(client.get(entry), f'href="{path}">Invertir desde mi billetera</a>')
        form = client.get(path)
        self.assertContains(form, "Comisión de éxito del aporte")
        self.assertContains(form, "Confirmar aporte")
        fields = dict(action="request", period=self.pool.next_period, key=form.context["key"],
                      fee_version=form.context["fee_version"])
        wallet.refresh_from_db()
        opening = wallet.available_balance
        self.post(client, path, expected=400, value=opening + 1, **fields)
        for _ in range(2):
            receipt = self.post(client, path, value="100", **fields)
            self.assertRedirects(receipt, reverse("inversion", args=[self.pool.pk]), fetch_redirect_response=False)
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance, opening - 100)
        self.assertEqual(self.pool.movements.filter(key=fields["key"], wallet=wallet, kind="aporte").count(), 1)
        self.assertTrue(reconcile_wallet(wallet.pk)["ok"])
        self.assertContains(client.get(receipt.url), "Solicitud registrada")

    def test_review_from_my_investment_only_reserves_on_confirmation(self):
        client = self.browser("inversor-c")
        wallet = self.people["inversor-c"].wallet
        wallet.refresh_from_db()
        opening = wallet.available_balance
        mine = reverse("inversion", args=[self.pool.pk])
        path = reverse("aporte", args=[self.pool.pk])
        page = client.get(mine)
        self.assertContains(page, "Revisar aporte")
        key = page.context["contribution_key"]
        fields = dict(action="review", key=key, value="100.00")
        review = self.post(client, path, expected=200, **fields)
        self.assertContains(review, "Confirmar aporte")
        self.assertEqual(review.context["remaining_balance"], opening - 100)
        self.assertEqual(review.context["key"], key)
        self.post(client, path, expected=400, **{**fields, "value": opening + 1})
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance, opening)
        self.assertFalse(self.pool.movements.filter(key=key).exists())
        for _ in range(2):
            self.post(client, path, action="request", source="investment", key=key, value="100.00",
                      period=self.pool.next_period, fee_version=review.context["fee_version"],
                      client_fee=review.context["client_fee"])
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance, opening - 100)
        self.assertEqual(self.pool.movements.filter(wallet=wallet, key=key, settled=False).count(), 1)
        self.assertContains(client.get(mine), "Pendiente de cierre")

    def test_portal_deposit_to_withdrawal_and_two_signatures(self):
        self.assertFalse(settings.PAMM_ENABLED)
        with patch("socket.socket.connect", side_effect=AssertionError("Pago fuera del ensayo")) as outbound:
            client = self.browser("inversor-c")
            maker = self.browser("operador")
            checker = self.browser("revisor")
            home = client.get("/home/")
            investment = reverse("inversion", args=[self.pool.pk])
            ops = reverse("ops", args=[self.pool.pk])
            venue = reverse("venue_rehearsal", args=[self.pool.pk])
            self.assertContains(home, investment)
            self.assertContains(home, reverse("deposit"))
            self.assertNotContains(home, "Ops PAMM")
            self.assertTemplateUsed(home, "simulator/base_app.html")
            wallet = self.people["inversor-c"].wallet

            def balance():
                wallet.refresh_from_db()
                self.assertTrue(reconcile_wallet(wallet.pk)["ok"])
                return wallet.available_balance

            opening = balance()
            deposit_key = client.get("/deposit/").context["key"]
            for _ in range(2):
                self.post(client, "/deposit/", key=deposit_key, amount="1000")
            self.assertEqual(balance(), opening + 1000)
            self.assertEqual(Deposit.objects.filter(user=wallet.user, credited=True).count(), 1)
            self.post(client, investment, action="request", period=2, key=uuid4(), kind="aporte", value=1000)
            self.assertEqual(balance(), opening)
            for number in (2, 3):
                if number == 3:
                    self.post(client, investment, action="request", period=3, key=uuid4(), kind="rescate", value=100)
                self.post(maker, venue, action="prepare", period=number, scenario="flat", revision=1)
                self.post(maker, ops, expected=403, action="approve", period=number, revision=1)
                self.assertEqual(balance(), opening)
                self.post(checker, ops, action="approve", period=number, revision=1)
            self.assertEqual(balance(), opening + 1000)
            self.pool.refresh_from_db()
            self.assertEqual(self.pool.equity, 16000)

            withdraw_key = client.get("/withdraw/").context["key"]
            for _ in range(2):
                self.post(client, "/withdraw/", key=withdraw_key, amount=1000)
            wr = WithdrawalRequest.objects.get(user=wallet.user)
            self.assertEqual(balance(), opening)
            self.assertEqual(wr.status, wr.STATUS_PENDING)
            self.post(checker, "/staff/ops/", expected=400, withdrawal=wr.pk, step="second")
            self.post(maker, "/staff/ops/", withdrawal=wr.pk, step="first")
            self.post(maker, "/staff/ops/", expected=403, withdrawal=wr.pk, step="second")
            self.assertContains(client.get("/withdraw/"), "Pendiente de segunda firma")
            for _ in range(2):
                self.post(checker, "/staff/ops/", withdrawal=wr.pk, step="second")
            wr.refresh_from_db()
            self.assertEqual(wr.status, wr.STATUS_COMPLETED)
            self.assertEqual(wr.first_approved_by_id, self.people["operador"].pk)
            self.assertEqual(wr.second_approved_by_id, self.people["revisor"].pk)
            self.assertEqual(wr.fee_amount, 15)
            self.assertEqual(wr.net_amount, 985)
            self.assertEqual(BrokerLedger.objects.filter(source_withdrawal=wr).count(), 1)
            self.assertEqual(PayoutAttempt.objects.get(withdrawal_request=wr).confirmed_amount, wr.net_amount)
            self.assertEqual(PayoutWebhookEvent.objects.filter(provider="pamm_trial").count(), 2)
            self.assertContains(client.get("/withdraw/"), "Completado")
            self.assertEqual(balance(), opening)
            self.assertEqual(wallet.transactions.filter(tx_type=WalletTransaction.TX_WITHDRAW).count(), 1)
            outbound.assert_not_called()

    def test_history_displays_the_gross_refund_for_a_signed_rejection(self):
        investor = self.people["inversor-a"]
        withdrawal = WithdrawalRequest.objects.create(
            user=investor, amount_usd=100, fee_amount=Decimal("1.50"), net_amount=Decimal("98.50"),
            status=WithdrawalRequest.STATUS_FAILED, np_payout_status="rejected",
            first_approved_by=self.people["operador"], second_approved_by=self.people["revisor"],
        )
        TrialPayment.objects.create(key=uuid4(), withdrawal=withdrawal)
        receipt = f"#{withdrawal.pk} · Rechazado · Reintegro a tu billetera de $100,00"
        response = self.browser("inversor-a").get(reverse("withdraw"))
        self.assertContains(response, receipt, count=1)
        self.assertNotContains(response, "Pendiente de segunda firma")
        self.assertNotContains(response, "Neto $98,50")
        self.assertNotContains(self.browser("inversor-b").get(reverse("withdraw")), receipt)

    def check_contradiction(self, first, later, *, historical=False):
        owner = self.people["inversor-c"]
        wr = payments.submit(owner, "withdraw", "100.00", uuid4()).withdrawal
        payments.sign_withdrawal(self.people["operador"], wr.pk, "first")
        # Send exactly the chosen provider outcome after the second signature.
        def settle(withdrawal, actor):
            from simulator.payout_state_machine import create_and_submit_payout_attempt
            attempt = create_and_submit_payout_attempt(
                withdrawal, provider="pamm_trial", requested_asset="USDT", requested_network="TRC20",
                destination_address=withdrawal.wallet_address, requested_amount_usd=withdrawal.net_amount, actor=actor)
            attempt.provider_reference = f"local-pamm-{attempt.pk}"
            attempt.save(update_fields=["provider_reference"])
            payments.deliver_notice(attempt, {"id": attempt.provider_reference, "status": "processing"})
            payments.deliver_notice(attempt, {"id": attempt.provider_reference, "status": first,
                                             "amount": "98.50"})
        with patch.object(payments, "complete_trial_payout", settle):
            payments.sign_withdrawal(self.people["revisor"], wr.pk, "second")
        attempt = PayoutAttempt.objects.get(withdrawal_request=wr)
        payload = {"id": attempt.provider_reference, "status": later, "amount": "98.50"}
        if historical:
            # The previous version treated a conflicting receipt as resolved.
            from simulator.payout_orchestrator import get_or_create_webhook_event
            from simulator.payout_providers import ProviderPayoutEvent
            from django.utils import timezone
            notice = ProviderPayoutEvent(provider=attempt.provider, provider_reference=attempt.provider_reference,
                                         provider_batch_id="", normalized_status="completed", raw_status=later,
                                         provider_amount=wr.net_amount, occurred_at=timezone.now(), raw_event_payload=payload)
            receipt, _ = get_or_create_webhook_event(notice)
            PayoutWebhookEvent.objects.filter(pk=receipt.pk).update(correlation_status="resolved",
                                                               correlated_attempt=attempt, resolved_at=timezone.now())
        wallet = owner.wallet
        def financial_state():
            wallet.refresh_from_db()
            wr.refresh_from_db()
            return wallet.available_balance, wallet.transactions.count(), BrokerLedger.objects.count(), wr.status
        before = financial_state()
        ops = self.browser("operador")
        self.assertNotContains(ops.get("/staff/ops/"), "Retiros en revisión manual")
        event_id = payments.deliver_notice(attempt, payload)
        self.assertEqual(payments.deliver_notice(attempt, payload), event_id)
        receipt = attempt.webhook_events.get(correlation_status="manual_review")
        self.assertIsNone(receipt.resolved_at)
        # A different notification for the same contradiction joins the same case.
        payments.deliver_notice(attempt, dict(payload, notification_id="segundo"))
        self.assertEqual(AuditLog.objects.filter(event_type=EV_WITHDRAW_WEBHOOK_MANUAL_REVIEW).count(), 1)
        for staff in (ops, self.browser("revisor")):
            panel = staff.get("/staff/ops/")
            self.assertContains(panel, f'data-review-withdrawal="{wr.pk}"', count=1)
            self.assertContains(panel, "Rechazo · #")
            self.assertContains(panel, "Confirmación de pago · #")
        client = self.browser("inversor-c")
        self.assertEqual(client.get("/staff/ops/").status_code, 403)
        self.assertNotContains(client.get("/withdraw/"), "Avisos contradictorios")
        self.assertEqual(financial_state(), before)

    def test_historical_confirmation_after_rejection_opens_one_case(self):
        self.check_contradiction("rejected", "completed", historical=True)

    def test_new_rejection_after_confirmation_opens_one_case(self):
        self.check_contradiction("completed", "rejected")

    def test_staff_navigation_and_fictitious_close_from_ops(self):
        maker = self.browser("operador")
        checker = self.browser("revisor")
        client = self.browser("inversor-c")
        hub = reverse("payments_ops")
        funds = reverse("pamm_funds")
        ops = reverse("ops", args=[self.pool.pk])
        venue = reverse("venue_rehearsal", args=[self.pool.pk])
        for staff in (maker, checker):
            self.assertContains(staff.get("/"), f'href="{hub}">Ops</a>')
            menu = staff.get(hub)
            self.assertContains(menu, f'href="{funds}"')
            self.assertLess(menu.content.index(b">Money Ops</a>"), menu.content.index(b">PAMM</a>"))
            self.assertContains(staff.get(funds), f'href="{ops}">Atlas FX</a>')
            self.assertContains(staff.get(ops), f'href="{venue}"')
        self.assertNotContains(client.get("/"), f'href="{hub}"')
        self.assertEqual(client.get(funds).status_code, 403)
        self.post(maker, venue, action="prepare", period=2, scenario="normal", revision=1)
        self.post(maker, ops, expected=403, action="approve", period=2, revision=1)
        self.post(checker, ops, action="approve", period=2, revision=1)
        self.assertContains(checker.get(ops), "<td>operador</td><td>revisor</td>", html=True)
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.equity, 17300)
        self.assertEqual(self.pool.master.available_balance, 300)

    def test_scoped_funds_wallets_and_internal_actions(self):
        c = self.browser("inversor-c")
        a = self.browser("inversor-a")
        other = Pool.objects.create(name="Segundo fondo", master=self.people["inversor-a"].wallet, execution_account="segundo")
        other_investment = reverse("inversion", args=[other.pk])
        self.assertContains(a.get("/"), other_investment)
        self.assertNotContains(c.get("/"), other.name)
        self.assertEqual(c.get(other_investment).status_code, 404)
        self.assertEqual(c.get(reverse("aporte", args=[other.pk])).status_code, 404)
        self.assertEqual(c.get(reverse("master", args=[other.pk])).status_code, 404)
        self.assertEqual(c.get("/staff/ops/").status_code, 403)
        self.assertEqual(c.get("/staff/ops/pamm/").status_code, 403)
        with self.assertRaises(PermissionDenied):
            request_movement(other.pk, self.people["inversor-c"], 1, "aporte", 1, uuid4())
        self.assertEqual(c.post("/deposit/", {"amount": 1, "key": uuid4()}).status_code, 403)
        key = uuid4()
        self.post(c, "/deposit/", amount=111, key=key, user=self.people["inversor-a"].pk)
        self.post(a, "/deposit/", expected=400, amount=111, key=key)
        self.post(c, "/deposit/", expected=400, amount=112, key=key)
        self.post(c, "/withdraw/", expected=400, amount=111, key=key)
        self.post(c, "/withdraw/", expected=400, amount=100000, key=uuid4())
        self.assertEqual(TrialPayment.objects.count(), 1)
        self.assertNotContains(a.get("/deposit/"), "Acreditado")
        self.assertFalse(WithdrawalRequest.objects.exists())
        for route in ("/", "/deposit/", "/withdraw/", "/staff/ops/pamm/"):
            with override_settings(PAMM_ENABLED=True):
                self.assertEqual(c.get(route).status_code, 403)

    def test_user_without_an_assigned_fund_has_only_their_wallet(self):
        person = get_user_model().objects.create_user("sin-fondo", password="clave-ficticia")
        browser = self.browser(person.username)
        self.assertContains(browser.get("/"), "Todavía no tienes un fondo asignado.")
        self.assertEqual(browser.get("/pamm/inversion/").status_code, 403)
        self.assertEqual(get_or_create_wallet(person)[0].available_balance, Decimal("0.00"))
