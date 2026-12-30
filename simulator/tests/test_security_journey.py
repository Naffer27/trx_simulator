"""Release rehearsal with synthetic identities, fills and provider responses only."""
from decimal import Decimal as D

from django.contrib.auth.models import Group
from django.test import TestCase, override_settings

from simulator import ib_commission, ib_treasury_settlement as settlement, treasury_requests
from simulator.models import (
    AuditLog, BrokerAuditEvent, IBCommissionRule, LotExecutionEvent,
    Trade, WalletTransaction, WithdrawalRequest,
)
from simulator.wallet_ledger import reconcile_wallet, transfer_to_account
from . import test_ib_commission_triggers_02a as lots
from . import test_ib_treasury_credit_03 as roles
from .factories import (
    make_account, make_kyc_approved, make_position, make_totp_device,
    make_user, make_verified_withdrawal_wallet, make_wallet,
)
from .staff_session import staff_session
from .test_balance_negative_guard import _close
from .test_o4b2_treasury_hardened_user_admin import (
    _base_change_payload, _treasury_permission, _user_change_url,
)
from .test_withdrawal_auto_authorization import _luma_trial
from .withdrawal_flow_helpers import PATCH_EMAIL, PATCH_RATELIMIT, PATCH_TOTP, full_withdraw_flow


@override_settings(STAFF_ACCESS_ENFORCED=True, INTERACTIVE_SESSION_ENABLED=False,
                   IB_SETTLEMENT_FROM="2020-01-01T00:00:00+00:00")
class SecurityJourney(TestCase):
    def test_one_customer_from_deposit_to_statement_ib_and_withdrawal(self):
        self.user = make_user(email="client45@example.invalid")
        make_totp_device(self.user)
        make_kyc_approved(self.user)
        dest = make_verified_withdrawal_wallet(self.user)
        _luma_trial(self)
        ib = make_user()
        ref = lots._make_referral(ib)
        lots._make_attribution(self.user, ref)
        lots._make_rule(IBCommissionRule.RULE_PER_LOT, referral=ref, fixed_amount=D("5"))
        client_wallet = make_wallet(self.user, D("300"))
        partner_wallet = make_wallet(ib)
        account = make_account(self.user, account_type="STANDARD", balance=D("0"))
        transfer_to_account(client_wallet.pk, account.pk, D("100"))
        account.refresh_from_db()
        self.assertEqual(account.balance, 100)
        position = make_position(account, qty=D("0.50"))
        event = LotExecutionEvent.objects.create(
            account=account, position=position, symbol=position.symbol, side=position.side,
            qty=position.qty, execution_price=position.avg_price, merged=False,
            entry_path=LotExecutionEvent.ENTRY_MANUAL_WS,
        )
        _close(account, position, 5, 1.1001)
        self.assertEqual(Trade.objects.filter(account=account).count(), 1)
        account.refresh_from_db()
        self.assertEqual(account.balance, D("105"))
        obligation = ib_commission.generate_per_lot_obligation(event)
        self.assertEqual(obligation.calculated_amount, D("2.50"))
        submit, approve, execute = [roles._request_for(fn()) for fn in
                                    (roles._make_submitter, roles._make_reviewer, roles._make_executor)]
        obligation = settlement.approve_obligation(obligation, request=approve)
        ticket = settlement.link_treasury_request(obligation, request=submit)
        treasury_requests.approve_treasury_request(ticket, request=approve)
        treasury_requests.execute_treasury_request(ticket, request=execute)
        settlement.sync_obligation_from_treasury(obligation)
        self.assertEqual(reconcile_wallet(partner_wallet.pk)["stored"], D("2.50"))
        self.client.force_login(self.user)
        options = {"format": "csv", "period": "7d", "account": account.pk}
        statement = self.client.get("/history/statement/", options)
        self.assertEqual(statement.status_code, 200)
        self.assertEqual(statement.content.count(b"Cierre,"), 1)
        with PATCH_TOTP, PATCH_EMAIL, PATCH_RATELIMIT:
            full_withdraw_flow(self.client, self.user, verified_wallet=dest, amount_usd=D("20"))
        withdrawal = WithdrawalRequest.objects.get(user=self.user)
        self.assertEqual(withdrawal.debit_tx.wallet_id, client_wallet.pk)
        self.assertEqual(withdrawal.debit_tx.amount, D("-20"))
        self.assertEqual(WalletTransaction.objects.filter(
            wallet=client_wallet, tx_type=WalletTransaction.TX_WITHDRAW).count(), 1)
        self.assertEqual(reconcile_wallet(client_wallet.pk)["stored"], D("180"))
        for wallet in (client_wallet, partner_wallet):
            self.assertTrue(reconcile_wallet(wallet.pk)["ok"])
        self.client.force_login(ib)
        self.assertEqual(self.client.get("/history/statement/", options).status_code, 404)

    def test_rejected_combination_preserves_profile_and_both_audit_records(self):
        actor = make_user(is_staff=True, is_superuser=True)
        person = make_user(is_staff=True)
        group = Group.objects.create(name="Firma de prueba")
        role = _treasury_permission("can_submit_treasury_request")
        group.permissions.add(role)
        person.groups.add(group)
        second = _treasury_permission("can_review_treasury_request")
        previous = person.first_name
        staff_session(self.client, actor)
        payload = _base_change_payload(person, actor=actor, first_name="Sin guardar",
                                       user_permission_pks=[second.pk], groups=[str(group.pk)])
        resp = self.client.post(_user_change_url(person), payload)
        self.assertContains(resp, "Solo se permite una función financiera")
        person.refresh_from_db()
        self.assertEqual(previous, person.first_name)
        self.assertFalse(person.user_permissions.exists())
        self.assertTrue(person.groups.filter(pk=group.pk).exists())
        kind = "treasury.role_concentration_blocked"
        entry = AuditLog.objects.get(event_type=kind)
        self.assertEqual(entry.detail, BrokerAuditEvent.objects.get(event_type=kind).metadata)
        self.assertEqual(entry.detail["attempted_codename"], second.codename)
        self.assertFalse(AuditLog.objects.filter(event_type="treasury.permission_granted").exists())
