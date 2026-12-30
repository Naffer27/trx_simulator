from html.parser import HTMLParser
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from simulator import pamm_customer_pilot as pilot
from .test_pamm_preview import _packaged_examples


class Inputs(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.values = {}
        self.feed(page.content.decode())

    def handle_starttag(self, tag, attrs):
        item = dict(attrs)
        if tag == "input" and "name" in item:
            self.values[item["name"]] = item.get("value", "")


@override_settings(PAMM_ENABLED=False, INTERACTIVE_SESSION_ENABLED=False)
class CustomerPilotTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.enterContext(override_settings(PAMM_DEMO_ACCOUNTS_DIR=self.temp.name))
        self.owner = get_user_model().objects.create_user(username="titular-piloto")
        self.other = get_user_model().objects.create_user(username="otro-cliente")
        self.url = reverse("simulator:pamm_cliente_piloto")
        self.preview = reverse("simulator:pamm_adelanto_inversion")
        self.invite(self.owner, "inversor-a")

    def invite(self, user, alias):
        (Path(self.temp.name)/f"{user.pk}.json").write_text(json.dumps(
            {"site_user_id": user.pk, "user": alias, "password": "prueba"}))

    def test_only_invited_customer_and_csrf(self):
        self.assertEqual(self.client.get(self.url).status_code,302)
        self.client.force_login(self.other)
        entrance = reverse("simulator:pamm_adelanto")
        if _packaged_examples():
            self.assertRedirects(self.client.get(entrance), reverse("simulator:pamm_fondos_catalogo") +
                                 "#fondos-disponibles", fetch_redirect_response=False)
        else:
            self.assertContains(self.client.get(entrance), "Explorar estrategias PAMM")
        with patch.object(pilot.TrialPortal, "login", side_effect=AssertionError("no access")):
            for method in (self.client.get,self.client.post):
                self.assertEqual(method(self.url, {"user":self.owner.pk}).status_code,403)
            self.assertEqual(self.client.get(self.preview).status_code,200)
        self.client.force_login(self.owner)
        if _packaged_examples():
            self.assertRedirects(self.client.get(entrance), reverse("simulator:pamm_fondos_catalogo") +
                                 "#fondos-disponibles", fetch_redirect_response=False)
        else:
            self.assertRedirects(self.client.get(entrance), self.url, fetch_redirect_response=False)
        self.assertContains(self.client.get(entrance, {"vista": "estrategias"}), "Explorar estrategias PAMM")
        self.assertRedirects(self.client.get(self.preview),self.url,fetch_redirect_response=False)
        from django.test import Client
        browser=Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        self.assertEqual(browser.post(self.url,{"action":"confirm"}).status_code,403)

    def test_portfolio_displays_ledger_units_and_reservation_period(self):
        snapshot = dict(fund="Atlas FX · Cuenta 1", investor="inversor-a", balance="200.00",
                        rate="20", value="160.00", peak="170.00", units="37/3",
                        period=5, last=4, share="25", can_subscribe=True, immediate=False,
                        redemption_mode="close", can_redeem=True, recovery="10",
                        receipts=[dict(period=4, gross="160", opening_peak="170", fee="0", value="160", peak="170",
                                       parts=[dict(rate="20", base="0", fee="0")])],
                        movements=[], entries=[dict(note="Mi reserva de prueba", amount="-100", balance_after="200")])
        self.client.force_login(self.owner)
        with patch.object(pilot.TrialPortal, "login"), patch.object(pilot.TrialPortal, "request"), \
             patch.object(pilot.TrialPortal, "read", return_value=snapshot):
            response = self.client.get(self.url)
            for label in ("Participación individual", "25,00 %", "Período 4", "Período 5",
                          "Unidades al último cierre", "12,333333", "$200,00", "$160,00", "$170,00",
                          "20,00 %", "hasta el cierre del período 5", "Revisar aporte",
                          "Falta por recuperar", "Solicitar un rescate", "Registrar solicitud",
                          "Mis comisiones por cierre", "Ganancia sujeta a comisión", "Mi reserva de prueba"):
                self.assertContains(response, label)

    def test_review_is_bound_to_the_invited_investor(self):
        snapshot = dict(fund="Atlas FX", balance="2000.00", rate="20", value="500.00", peak="500.00", units="5",
                        period=2, last=1, share="100", can_subscribe=True, receipts=[], movements=[])
        review = dict(error="",remaining="1900.00",amount="100.00",rate="20",key=str(uuid4()),
                      public_fee=4,personal_fee=3,period=2)
        self.client.force_login(self.owner)
        with patch.object(pilot.TrialPortal,"login"), patch.object(pilot.TrialPortal,"request"), \
             patch.object(pilot.TrialPortal,"read",side_effect=[review,snapshot]), patch.object(pilot.TrialPortal,"confirm") as confirm:
            response=self.client.post(self.url,{"action":"review","key":review["key"],"value":"100"})
            self.assertContains(response,"Confirmar aporte ficticio")
            token=Inputs(response).values["review"]
            confirm.assert_not_called()
        self.invite(self.other,"inversor-b")
        self.client.force_login(self.other)
        with patch.object(pilot.TrialPortal,"login"), patch.object(pilot.TrialPortal,"request"), \
             patch.object(pilot.TrialPortal,"confirm") as confirm:
            self.assertEqual(self.client.post(self.url,{"action":"confirm","review":token}).status_code,403)
            confirm.assert_not_called()
