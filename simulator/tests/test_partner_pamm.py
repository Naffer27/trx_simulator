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
