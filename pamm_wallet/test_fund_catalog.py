from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from simulator.wallet_ledger import get_or_create_wallet
from .fund_catalog import FundForm, publish
from .models import FundListing, Movement, Pool
from .services import request_movement


class FundCatalogTests(TestCase):
    def setUp(self):
        self.ana = get_user_model().objects.create_user("Ana")
        self.ernesto = get_user_model().objects.create_user("Ernesto")
        self.wallet, _ = get_or_create_wallet(self.ernesto)
        self.client.force_login(self.ana)
        self.terms = dict(reference=str(uuid4()), name="Horizonte", description="Ensayo privado.",
                          fee="20", minimum="100", redemption_minimum="10", admission="open")

    def publish(self, **changes):
        form = FundForm({**self.terms, **changes})
        self.assertTrue(form.is_valid(), form.errors)
        return publish(self.ana, form.cleaned_data)

    def test_publish_join_review_reserve_and_retry(self):
        self.assertContains(self.client.get(reverse("home")), "Crear mi fondo")
        listing = self.publish()
        self.assertEqual(listing.pool.master.user, self.ana)
        self.publish()
        self.assertEqual(FundListing.objects.count(), 1)
        secret = Pool.objects.create(name="Otro fondo privado", master=listing.pool.master, execution_account="privado")
        self.client.force_login(self.ernesto)
        catalog = self.client.get(reverse("fund_catalog"))
        self.assertContains(catalog, listing.pool.name)
        self.assertNotContains(catalog, secret.name)
        self.assertEqual(self.client.post(reverse("fund_join", args=[secret.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("fund_join", args=[listing.pool_id])).status_code, 302)
        self.client.post(reverse("deposit"), {"amount": 1000, "key": uuid4()})
        path = reverse("aporte", args=[listing.pool_id])
        data = dict(action="review", key=uuid4(), value="99.99")
        self.assertContains(self.client.post(path, data), "El aporte mínimo", status_code=400)
        data["value"] = "500"
        self.assertContains(self.client.post(path, data), "Confirmar aporte")
        data.update(action="request", period=1, fee_version=listing.initial_fee_id, client_fee=0)
        self.assertEqual(self.client.post(path, data).status_code, 302)
        self.assertEqual(self.client.post(path, data).status_code, 302)
        self.wallet.refresh_from_db()
        entry = Movement.objects.get(pool=listing.pool, wallet=self.wallet)
        self.assertEqual(self.wallet.available_balance, 500)
        self.assertEqual(entry.accepted_percent, 20)
        self.assertEqual(entry.value, 500)
        self.assertFalse(entry.settled)
        with self.assertRaisesMessage(ValueError, "rescate mínimo"):
            request_movement(listing.pool_id, self.ernesto, 1, "rescate", 5, uuid4())

    def test_trader_dashboard_lists_owned_funds_without_staff_access(self):
        fund = self.publish().pool
        fund.members.add(self.wallet)
        retired = Pool.objects.create(name="Retirado", master=fund.master, execution_account="retirado",
                                      retired_at=timezone.now())
        url = "/pamm/ofertas/?vista=gestor"
        self.assertFalse(self.ana.is_staff)
        self.assertEqual(self.client.get(url).json()["funds"], [{"id": fund.pk, "name": fund.name}])
        self.assertEqual(self.client.get(f"/pamm/fondos/{retired.pk}/detalle/").status_code, 404)
        self.client.force_login(self.ernesto)
        self.assertEqual(self.client.get(url).json(), {"funds": [], "offers": []})
        self.assertEqual(self.client.get(f"/pamm/fondos/{fund.pk}/detalle/").status_code, 404)

    def test_invalid_terms_and_changed_publication(self):
        self.assertContains(self.client.post(reverse("fund_create"), self.terms), "Mi PAMM", status_code=410)
        for name, number in (("fee", "101"), ("minimum", "0"), ("redemption_minimum", "0")):
            form = FundForm({**self.terms, name: number})
            self.assertFalse(form.is_valid())
            self.assertIn(name, form.errors)
        self.assertFalse(FundListing.objects.exists())
        listing = self.publish()
        with self.assertRaisesMessage(ValueError, "otras condiciones"):
            self.publish(fee="55")
        self.assertEqual(listing.initial_fee.percent, 20)
        self.client.force_login(get_user_model().objects.create_user("Operador", is_staff=True))
        self.assertEqual(self.client.post(reverse("fund_create"), self.terms).status_code, 403)
