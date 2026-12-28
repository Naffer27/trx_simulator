"""No real accounts or requests to the PAMM service."""
from datetime import datetime, timezone
from unittest.mock import patch, call

from django.http import Http404
from django.test import TestCase, SimpleTestCase, Client, override_settings
from django.urls import reverse

from simulator import partner_pamm
from simulator.models import OwnerRoot, PartnerPolicyVersion, StaffAccessEvent
from simulator.partner_center import _identity
from simulator.pamm_customer_pilot import Unavailable
from simulator.tests.factories import make_user
from simulator.tests.test_owner_finance import signed


def close(period=1, **values):
    return dict(dict(account="private-account", pool="private-pool", contract=123456789,
                     signed="2026-02-10T08:00:00Z", period=period, broker="8.01", trader="21.99",
                     fee="30.00", client_gain="70.00"), **values)


def page(*rows, number=1, pages=1):
    return {"page": number, "pages": pages, "rows": list(rows)}, 200


class StatementTests(SimpleTestCase):
    def setUp(self):
        self.api = self.enterContext(patch.object(partner_pamm, "trial"))
        self.enterContext(patch.object(partner_pamm.timezone, "now",
                                       return_value=datetime(2026, 2, 10, 19, tzinfo=timezone.utc)))

    def test_net_is_not_charged_twice_and_losses_keep_their_sign(self):
        self.api.return_value = page(close(3, direct={"broker": "8.01"}, wallet_profit_total="70"),
                                     close(2, signed="2026-02-09T21:45:00-02:00", client_gain="-100.00",
                                           broker="0", trader="0", fee="0"),
                                     close(1, signed="2025-02-10T17:00:00Z", broker="0", trader="30"))
        result = partner_pamm.summary()
        self.api.assert_called_once_with("reports", {"pagina": "1"})
        day, month, history = result["periods"]
        self.assertEqual(day, dict(label="Hoy", count=1, broker="$8.01", manager="$21.99",
                                   investors="$70.00", gross="$100.00", loss=False))
        self.assertEqual((month["count"], month["investors"], month["gross"], month["loss"]),
                         (2, "−$30.00", "$0.00", True))
        self.assertEqual((history["count"], history["broker"], history["manager"],
                          history["investors"], history["gross"]), (3, "$8.01", "$51.99", "$40.00", "$100.00"))
        self.assertNotIn("private", str(result))

    def test_same_period_different_funds_and_utc(self):
        self.api.return_value = page(close(), close(account="otro", signed="2026-02-09T22:00:00-04:00"))
        result = partner_pamm.summary()
        self.assertEqual(result["periods"][0]["gross"], "$200.00")
        self.assertEqual(result["latest"], "10/02/2026 08:00")

    def test_all_pages_and_consistent_snapshot(self):
        first = page(*(close(i) for i in range(51, 1, -1)), pages=2)
        self.api.side_effect = [first, page(close(), pages=2, number=2), first]
        totals = partner_pamm.summary()["periods"][-1]
        self.assertEqual(self.api.call_args_list, [call("reports", {"pagina": str(p)}) for p in (1, 2, 1)])
        self.assertEqual((totals["count"], totals["gross"]), (51, "$5,100.00"))

    def test_partial_changed_or_duplicated_data_not_shown(self):
        first = page(*(close(i) for i in range(51, 1, -1)), pages=2)
        second = page(close(), pages=2, number=2)
        for responses in ([first, Unavailable()], [first, second, page()], [first, first],
                          [first, page(close(51), pages=2, number=2)], [page(close(), pages=2)]):
            self.api.side_effect = responses
            self.assertEqual(partner_pamm.summary(), {"state": "unavailable"})

    def test_invalid_inputs_do_not_look_like_zero(self):
        for row in (close(fee="30.01"), close(broker="-3", trader="33"), close(trader="Infinity"),
                    close(signed="2026-02-10"), close(signed="2030-01-03T00:00:00Z"),
                    close(period=False), close(client_gain="0.001"), close(broker=8.01),
                    close(client_gain="NaN"), {}, None):
            self.api.return_value = page(row)
            self.assertEqual(partner_pamm.summary(), {"state": "unavailable"})

    def test_empty_and_unavailable_are_different(self):
        self.api.return_value = page()
        self.assertEqual(partner_pamm.summary(), {"state": "empty"})
        for failure in (Http404(), Unavailable(), ({}, 400), page(pages=0), page(pages=101)):
            self.api.side_effect = [failure]
            self.assertEqual(partner_pamm.summary(), {"state": "unavailable"})


@override_settings(STAFF_ACCESS_ENFORCED=True, TOTP_STAFF_REQUIRED=True)
class PartnerPammTests(TestCase):
    def setUp(self):
        self.api = self.enterContext(patch.object(partner_pamm, "trial", return_value=page(
            close(signed=datetime.now(timezone.utc).isoformat()))))
        self.owner = make_user(is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=self.owner, established_by="test")
        self.partner, self.other = make_user(is_staff=True), Client()
        signed(self.client, self.owner)
        signed(self.other, self.partner)
        self.url = reverse("simulator:partner_dashboard")
        self.scope = {"scope": "general"}

    def policy(self, deny=()):
        roles = {str(i): {"name": f"Perfil {i}", "codes": ["pamm", "finance_demo", "finance_real", "support"]}
                 for i in range(4)}
        member = {"identity": _identity(self.partner), "roles": ["2"], "deny": list(deny), "allow": []}
        return PartnerPolicyVersion.objects.create(actor_id=self.owner.pk, reason="Test", summary="Test",
            config={"members": {str(self.partner.pk): member}, "roles": roles})

    def test_owner_does_not_create_any_grants(self):
        r = self.client.get(self.url, self.scope)
        self.assertContains(r, "Reparto de ganancias PAMM")
        self.assertContains(r, "DEMO · USD virtuales")
        self.assertFalse(PartnerPolicyVersion.objects.exists())
        self.assertEqual(self.other.get(self.url, self.scope).status_code, 403)
        self.api.assert_called_once()

    def test_partner_only_aggregates_and_get(self):
        v = self.policy()
        events = StaffAccessEvent.objects.count()
        r = self.other.get(self.url, self.scope)
        self.assertContains(r, "$8.01")
        self.assertContains(r, "$21.99")
        self.assertContains(r, "$70.00")
        self.assertContains(r, "$100.00")
        for private in ("private-account", "private-pool", "123456789", "/owner/socios/", "/integracion/"):
            self.assertNotContains(r, private)
        self.assertIn("no-store", r.headers["Cache-Control"])
        self.assertEqual(self.other.post(self.url, self.scope).status_code, 405)
        self.assertEqual(self.other.get(reverse("simulator:partner_roles")).status_code, 403)
        self.assertEqual(PartnerPolicyVersion.objects.get().config, v.config)
        self.assertEqual(StaffAccessEvent.objects.count(), events)
        self.api.assert_called_once_with("reports", {"pagina": "1"})

    def test_either_denial_hides_results(self):
        for code in ("pamm", "finance_demo"):
            self.policy([code])
            r = self.other.get(self.url, self.scope)
            self.assertNotContains(r, 'id="pamm"')
            self.assertNotContains(r, "$70.00")
        self.api.assert_not_called()

    def test_no_cross_scope_or_unverified_session(self):
        self.policy()
        real = self.other.get(self.url, {"scope": "real"})
        self.assertNotContains(real, "reparto de ganancias PAMM")
        self.assertNotContains(real, 'id="pamm"')
        self.assertContains(self.other.get(self.url, {"scope": "demo"}), "?scope=general#pamm")
        unsigned = Client()
        unsigned.force_login(self.partner)
        self.assertNotEqual(unsigned.get(self.url, self.scope).status_code, 200)
        self.api.assert_not_called()

    def test_four_unassigned_roles_remain_unassigned(self):
        roles = {str(i): {"name": f"Perfil {i}", "codes": ["finance_real", "finance_demo", "pamm", code]}
                 for i, code in enumerate(["kyc", "deposits", "ib", "support"])}
        policy = {"members": {}, "roles": roles}
        PartnerPolicyVersion.objects.create(actor_id=self.owner.pk, reason="Test", summary="Test", config=policy)
        self.assertEqual(self.other.get(self.url, self.scope).status_code, 403)
        self.api.assert_not_called()
        self.assertContains(self.client.get(self.url, self.scope), "Reparto de ganancias PAMM")
        self.assertEqual(PartnerPolicyVersion.objects.get().config, policy)
        self.assertEqual(OwnerRoot.objects.get().user_id, self.owner.pk)

    def test_no_false_totals_when_service_down(self):
        self.api.side_effect = [page(), Unavailable()]
        self.assertContains(self.client.get(self.url, self.scope), "Todavía no hay cierres")
        r = self.client.get(self.url, self.scope)
        self.assertContains(r, "No se pudo verificar")
        self.assertContains(r, "PAMM · tarifas")
        self.assertNotContains(r, "$0.00")


def approved(**values):
    return dict(dict(scope="REAL", currency="USD", status="APPROVED", reconciled=True,
                     close_id="txn-1", fund_id="private-fund", period=1,
                     approved_at="2026-02-10T08:00:00Z", broker_fee="12.30", manager_fee="40.20",
                     total_fee="52.50", investor_net="147.51", gross_result="200.01"), **values)


def snapshot(*closures, **values):
    return dict(dict(scope="REAL", currency="USD", complete=True, as_of="2026-02-10T11:00:00Z",
                     count=len(closures), closures=list(closures)), **values)


class RealSnapshotTests(SimpleTestCase):
    def setUp(self):
        self.demo = self.enterContext(patch.object(partner_pamm, "trial"))
        self.enterContext(patch.object(partner_pamm.timezone, "now",
                                       return_value=datetime(2026, 2, 10, 19, tzinfo=timezone.utc)))

    def tearDown(self):
        self.demo.assert_not_called()

    def read(self, data):
        with self.settings(PAMM_REAL_CLOSURES_READER=lambda: data):
            return partner_pamm.real_summary()

    def test_unconfigured_is_distinct_from_empty_and_offline(self):
        with self.settings(PAMM_REAL_CLOSURES_READER=None):
            self.assertEqual(partner_pamm.real_summary()["state"], "disconnected")
        self.assertEqual(self.read(snapshot())["state"], "empty")
        self.assertEqual(self.read(None), {"state": "unavailable"})

    def test_gains_losses_utc_and_no_individual_participants(self):
        loss = approved(close_id="txn-2", period=2, approved_at="2026-02-10T00:30:00+01:00",
                        broker_fee="0", manager_fee="0", total_fee="0", investor_net="-300.00",
                        gross_result="-300.00")
        previous = approved(fund_id="other", close_id="txn-3", approved_at="2025-02-10T00:30:00Z")
        report = self.read(snapshot(previous, approved(), loss))
        self.assertEqual(report["latest"], "10/02/2026 08:00")
        self.assertEqual(report["as_of"], "10/02/2026 11:00")
        day, month, history = report["periods"]
        self.assertEqual(day, dict(label="Hoy", count=1, broker="$12.30", manager="$40.20",
                                   investors="$147.51", gross="$200.01", loss=False))
        self.assertEqual((month["count"], month["gross"], month["investors"]), (2, "−$99.99", "−$152.49"))
        self.assertEqual((history["count"], history["gross"]), (3, "$100.02"))
        self.assertNotIn("txn-", str(report))
        self.assertNotIn("private-fund", str(report))

    def test_failed_reconciliation_and_mixed_environments_hide_entire_result(self):
        for bad in (dict(scope="DEMO"), dict(currency="EUR"), dict(status="DRAFT"), dict(status="REVERSED"),
                    dict(reconciled=1), dict(reconciled=False), dict(total_fee="52.51"), dict(gross_result="200.02"),
                    dict(broker_fee="-1", manager_fee="53.50"), dict(manager_fee="40.201"), dict(investor_net="NaN"),
                    dict(approved_at="2026-02-10T11:01:00Z"), dict(approved_at="2026-02-10T10:00:00"),
                    dict(period=True), dict(close_id=""), dict(fund_id=" ")):
            altered = approved(**{"period": 2, "close_id": "txn-2", **bad})
            with self.subTest(bad=bad):
                self.assertEqual(self.read(snapshot(approved(), altered)), {"state": "unavailable"})

    def test_repeated_period_or_settlement_id_rejected(self):
        for row in (approved(), approved(close_id="txn-3"), approved(period=3)):
            self.assertEqual(self.read(snapshot(approved(), row)), {"state": "unavailable"})

    def test_rejects_incomplete_or_rehearsal_snapshots(self):
        for data in (snapshot(approved(), count=2), snapshot(approved(), complete=False), snapshot(close()),
                     snapshot(scope="DEMO"), snapshot(currency="EUR"), snapshot(count=False),
                     snapshot(approved(), as_of="2027-01-01T00:00:00Z"), page(close())[0]):
            self.assertEqual(self.read(data), {"state": "unavailable"})


@override_settings(STAFF_ACCESS_ENFORCED=True, TOTP_STAFF_REQUIRED=True, PAMM_REAL_CLOSURES_READER=None)
class RealAccessTests(TestCase):
    def setUp(self):
        self.owner = make_user(is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=self.owner, established_by="test")
        self.partner, self.other = make_user(is_staff=True), Client()
        signed(self.client, self.owner)
        signed(self.other, self.partner)
        self.url = reverse("simulator:partner_dashboard")
        self.demo = self.enterContext(patch.object(partner_pamm, "trial", return_value=page(close())))
        self.reader = self.enterContext(patch.object(partner_pamm.settings, "PAMM_REAL_CLOSURES_READER",
                                                     return_value=snapshot(approved())))

    def policy(self, deny=(), assigned=True):
        codes = ["pamm", "finance_real", "risk_real", "finance_demo", "support"]
        roles = {str(i): {"name": f"Dirección {i}", "codes": codes} for i in range(4)}
        member = {"identity": _identity(self.partner), "roles": ["1"], "deny": list(deny), "allow": []}
        members = {str(self.partner.pk): member} if assigned else {}
        return PartnerPolicyVersion.objects.create(actor_id=self.owner.pk, reason="Test", summary="Test",
            config={"members": members, "roles": roles})

    def test_disabled_preview_does_not_assign_any_profiles(self):
        state = self.policy(assigned=False)
        with self.settings(PAMM_REAL_CLOSURES_READER=None):
            r = self.client.get(self.url, {"scope": "real", "source": "demo", "enabled": "true"})
        self.assertContains(r, "Fuente pendiente de conexión")
        section = r.content.decode().split('id="pamm-real"')[1].split("</section>")[0]
        self.assertEqual(section.count(">—</strong>"), 12)
        self.assertNotIn("$", section)
        self.assertNotIn("DEMO", section)
        self.assertNotIn("0 cierres", section)
        self.assertEqual(self.other.get(self.url, {"scope": "real"}).status_code, 403)
        self.assertEqual(PartnerPolicyVersion.objects.get().config, state.config)
        self.assertEqual(OwnerRoot.objects.get().user_id, self.owner.pk)
        self.reader.assert_not_called()
        self.demo.assert_not_called()

    def test_real_grants_read_only_and_no_rehearsal(self):
        self.policy(["finance_demo"])
        r = self.other.get(self.url, {"scope": "real"})
        self.assertContains(r, "REAL · USD")
        for item in ("$12.30", "$40.20", "$147.51", "$200.01"):
            self.assertContains(r, item)
        for private in ("private-fund", "txn-1", "USD virtuales", "$70.00", "<form", "/owner/socios/"):
            self.assertNotContains(r, private)
        self.assertIn("no-store", r.headers["Cache-Control"])
        self.assertEqual(self.other.post(self.url, {"scope": "real"}).status_code, 405)
        self.assertEqual(self.other.get(reverse("simulator:partner_roles")).status_code, 403)
        self.reader.assert_called_once_with()
        self.demo.assert_not_called()

    def test_finance_or_pamm_denial_is_respected(self):
        for grant in ("finance_real", "pamm"):
            self.policy([grant])
            r = self.other.get(self.url, {"scope": "real"})
            self.assertNotContains(r, 'id="pamm-real"')
            self.assertNotContains(r, "$147.51")
        self.reader.assert_not_called()
        self.demo.assert_not_called()

    def test_no_real_query_on_other_tabs_or_ambiguous_scope(self):
        self.policy()
        self.assertEqual(self.other.get(self.url + "?scope=real&scope=demo").status_code, 403)
        r = self.other.get(self.url, {"scope": "general"})
        self.assertContains(r, "?scope=real#pamm-real")
        self.assertContains(r, "$70.00")
        self.assertNotContains(r, "$147.51")
        self.assertContains(self.other.get(self.url, {"scope": "demo"}), "?scope=general#pamm")
        self.demo.assert_called_once()
        self.reader.assert_not_called()

    def test_read_failure_no_partial_report_or_fallback(self):
        self.policy()
        self.reader.side_effect = RuntimeError("private details")
        r = self.other.get(self.url, {"scope": "real"})
        self.assertContains(r, "No se pudo verificar")
        self.assertNotContains(r, "private details")
        self.assertNotContains(r, "USD virtuales")
        self.assertNotContains(r, "Fuente pendiente")
        self.demo.assert_not_called()
