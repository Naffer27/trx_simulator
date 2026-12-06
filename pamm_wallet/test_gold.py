"""Two provider cutoffs with one carried gold position, through the local portal."""
import json
from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from simulator.models import Deposit, OpsAdminProfile, OwnerRoot, WalletTransaction
from simulator.wallet_ledger import get_or_create_wallet, reconcile_wallet

from .models import Pool

from .gold_example import ACCOUNT, ADAPTER, DEPOSITS, statements


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
                   PAMM_CERTIFICATION_ADAPTERS={ACCOUNT: ADAPTER})
class GoldPortalCase(TestCase):
    def setUp(self):
        self.users = {name: get_user_model().objects.create_user(name, is_staff=name in ("operador", "revisor"))
                      for name in [*DEPOSITS, "master", "operador", "revisor"]}
        OwnerRoot.objects.create(user=self.users["revisor"], established_by="ensayo")
        OpsAdminProfile.objects.create(user=self.users["operador"], assigned_by=self.users["revisor"])
        self.wallets = {name: get_or_create_wallet(user)[0] for name, user in self.users.items()}
        self.pool = Pool.objects.create(name="Atlas FX · Oro", master=self.wallets["master"], execution_account=ACCOUNT)
        self.pool.members.add(*(self.wallets[name] for name in DEPOSITS))
        self.id = uuid4()
        self.file = settings.PAMM_LOCAL_DATABASE_DIR / "extractos-oro.json"
        self.data = statements(self.id)
        self.save()
        for name, amount in DEPOSITS.items():
            self.client.force_login(self.users[name])
            data = {"amount": amount, "key": uuid4()}
            for _ in range(2):
                self.assertEqual(self.client.post(reverse("deposit"), data).status_code, 302)
            self.post(name, "inversion", {"action":"request", "period":1, "kind":"aporte", "value":amount, "key":uuid4()})
        self.prepare(1)
        self.approve(1)
        self.post("master", "master", dict(action="send_order", period=2, key=self.id, symbol="XAUUSD", side="buy", quantity=6))

    def save(self):
        self.file.write_text(json.dumps(self.data))

    def post(self, actor, page, payload, status=302):
        self.client.force_login(self.users[actor])
        response = self.client.post(reverse(page, args=[self.pool.pk]), payload)
        self.assertEqual(response.status_code, status, response.content.decode()[-9000:])
        return response

    def prepare(self, n, status=302):
        return self.post("operador", "venue_rehearsal", dict(action="prepare", period=n, revision=1), status)

    def approve(self, n, status=302, actor="revisor"):
        return self.post(actor, "ops", dict(action="approve", period=n, revision=1), status)


class GoldSettlementTests(GoldPortalCase):
    def setUp(self):
        super().setUp()
        self.post("inversor-a", "inversion", dict(action="request", period=2, kind="rescate", value=50, key=uuid4()))

    def test_two_marked_days(self):
        self.prepare(2)
        self.approve(2, 403, "operador")
        self.approve(2)
        self.approve(2)
        day1 = self.pool.periods.get(number=2)
        self.assertEqual((day1.statement["equity"], day1.statement["withdrawals"], day1.statement["fee"],
                          day1.statement["provisional"]), ("23015.38", "4147.70", "36.92", "203.08"))
        self.client.force_login(self.users["inversor-a"])
        response = self.client.get(reverse("inversion", args=[self.pool.pk]))
        self.assertEqual(Decimal(response.context["value"]), Decimal("4147.69"))
        self.assertEqual(self.client.get(reverse("ops", args=[self.pool.pk])).status_code, 403)
        self.prepare(3)
        self.approve(3)
        count = WalletTransaction.objects.count()
        self.approve(3)
        self.assertEqual(WalletTransaction.objects.count(), count)
        self.assertEqual(Deposit.objects.filter(credited=True).count(), 4)
        self.assertEqual(self.pool.instructions.count(), 1)
        self.assertEqual(self.pool.periods.filter(fee_entry__isnull=False).count(), 1)
        day2 = self.pool.periods.get(number=3)
        self.assertEqual((day2.statement["equity"], day2.statement["fee"], day2.statement["provisional"]),
                         ("21515.38", "0.00", "0.00"))
        self.assertEqual([day2.statement["net_by_wallet"][str(self.wallets[n].pk)] for n in DEPOSITS],
                         ["3911.89", "4889.86", "2933.91", "9779.72"])
        for name, wallet in self.wallets.items():
            result = reconcile_wallet(wallet.pk)
            self.assertTrue(result["ok"])
            self.assertEqual(result["stored"], Decimal({"inversor-a":"4147.70", "master":"36.92"}.get(name, "0")))

    def test_insufficient_cash_keeps_request_pending(self):
        self.data["periods"]["2"].update(margin="24000", free="2000")
        self.save()
        count = WalletTransaction.objects.count()
        self.assertContains(self.prepare(2, 400), "Rescate pendiente", status_code=400)
        self.assertFalse(self.pool.periods.filter(number=2).exists())
        self.assertTrue(self.pool.movements.filter(kind="rescate", settled=False, entry__isnull=True).exists())
        self.assertEqual(WalletTransaction.objects.count(), count)

    def test_changed_or_incomplete_statement_blocks_signing(self):
        self.prepare(2)
        count = WalletTransaction.objects.count()
        cut = self.data["periods"]["2"]
        for change in ({"symbol":"EURUSD"}, {"quantity_unit":"lot"}, {"mark":"2199"}, {"cash":"25999"}, {"free":"25000"}, {"orders":[]}, {"complete":False},
                       {"margin":"1201", "free":"24799"}):
            old = cut.copy()
            cut.update(change)
            self.save()
            with self.subTest(change=change):
                self.approve(2, 400)
                self.assertFalse(self.pool.periods.filter(number=2, approved_at__isnull=False).exists())
                self.assertEqual(WalletTransaction.objects.count(), count)
            cut.update(old)
        self.save()
        self.approve(2)
        with override_settings(PAMM_CERTIFICATION_ADAPTERS={}):
            self.post("operador", "ops", dict(action="prepare", period=3, gross=21515.38, free_cash=20315.38), 400)

    def test_sale_returns_to_flat_settlement(self):
        self.prepare(2)
        self.approve(2)
        sale = uuid4()
        cut = self.data["periods"]["3"]
        cut.update(ounces="0", entry="0", cash="21515.38", floating="0", flat=True, margin="0", free="21515.38")
        cut["orders"] = [dict(id=sale.hex, venue_id="prueba-venta-oro", symbol="XAUUSD", side="sell", quantity="6",
                              filled="6", price="1950", status="filled", realized="-300", cost="0")]
        self.save()
        self.post("master", "master", dict(action="send_order", period=3, key=sale, symbol="XAUUSD", side="sell", quantity=6))
        self.prepare(3)
        self.approve(3)
        closing = self.pool.periods.get(number=3)
        self.assertEqual(closing.statement["equity"], "21515.38")
        self.assertEqual(closing.statement["fee"], "0.00")
        self.assertEqual(closing.fictitious_execution["gold_position"]["ounces"], "0")
