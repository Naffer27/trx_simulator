"""Compare the same redemption with gold marked at 2,200 at request and 1,950 at close."""
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.urls import reverse
from django.utils import timezone
from simulator.wallet_ledger import reconcile_wallet

from .models import RedemptionPolicy
from .test_gold import GoldPortalCase


class RedemptionPricingTests(GoldPortalCase):
    def config(self, mode, actor="revisor", strategy=None, status=302):
        self.client.force_login(self.users[actor])
        strategy = strategy or self.pool.fee_strategy
        current = RedemptionPolicy.current(strategy)
        response = self.client.post(reverse("fee_settings", args=[self.pool.pk]) + "?estrategia=" + strategy,
                                    {"action": "rescate", "rescate-mode": mode,
                                     "rescate-previous": current.pk if current else 0})
        self.assertEqual(response.status_code, status)

    def mark(self, price, reference, age=0, margin=1200):
        cut = self.data["periods"]["2"]
        floating = 6 * (price - 2000)
        equity = 26000 + floating
        cut.update(reference=reference, as_of=(timezone.now()-timedelta(seconds=age)).isoformat(),
                   mark=str(price), floating=str(floating), equity=str(equity), margin=str(margin),
                   free=str(max(0, min(26000, equity) - margin)))
        self.save()

    def redeem(self, mode, actor="inversor-a", percent=50, key=None, status=302):
        return self.post(actor, "inversion", dict(action="request", period=2, kind="rescate",
                         value=percent, key=key or uuid4(), redemption_mode=mode), status)

    def compare(self, mode, net, fee, ending):
        self.config(mode)
        self.mark(2200, "oro-solicitud")
        key = uuid4()
        self.redeem(mode, key=key)
        move = self.pool.movements.get(kind="rescate")
        self.assertEqual(reconcile_wallet(self.wallets["inversor-a"].pk)["stored"], 0)
        self.mark(1950, "oro-cierre")
        self.redeem(mode, key=key)
        if mode == "request":
            self.assertEqual(move.redemption_quote["net"], net)
            self.assertEqual(move.redemption_quote["receipt"]["gold_position"]["mark"], "2200")
            self.assertContains(self.post("inversor-a", "inversion", dict(action="cancel", movement=move.pk), 400),
                                "definitivo", status_code=400)
        self.config("close" if mode == "request" else "request")
        self.prepare(2)
        self.assertEqual(reconcile_wallet(self.wallets["inversor-a"].pk)["stored"], 0)
        self.approve(2)
        self.approve(2)
        move.refresh_from_db()
        report = self.pool.periods.get(number=2, approved_by=self.users["revisor"]).statement
        self.assertEqual((report["withdrawals"], report["fee"], report["equity"]), (net, fee, ending))
        self.assertEqual(report["payouts"], {str(move.pk): net})
        self.assertTrue(move.settled)
        self.assertEqual(self.wallets["inversor-a"].transactions.filter(note__contains="· rescate ").count(), 1)
        for who, balance in (("inversor-a", net), ("master", fee)):
            result = reconcile_wallet(self.wallets[who].pk)
            self.assertTrue(result["ok"])
            self.assertEqual(result["stored"], Decimal(balance))

    def test_at_close(self):
        self.compare("close", "3953.85", "0.00", "21746.15")

    def test_at_request(self):
        self.compare("request", "4147.70", "36.92", "21515.38")

    def test_policy_scope_and_freshness(self):
        self.config("request", strategy="oro")
        self.assertIsNone(RedemptionPolicy.current(self.pool.fee_strategy))
        self.config("request", actor="operador", status=403)
        self.config("request")
        self.assertContains(self.redeem("close", status=400), "Cambió la modalidad", status_code=400)
        self.mark(2200, "oro-antiguo", age=120)
        self.assertContains(self.redeem("request", status=400), "valoración actual", status_code=400)
        self.assertFalse(self.pool.movements.filter(kind="rescate").exists())

    def test_request_with_delayed_liquidity(self):
        self.config("request")
        self.mark(2200, "oro-solicitud")
        self.redeem("request")
        self.mark(1950, "oro-cierre", margin=25000)
        self.assertContains(self.prepare(2, 400), "efectivo libre", status_code=400)
        self.assertEqual(self.pool.movements.get(kind="rescate").redemption_quote["net"], "4147.70")
        self.assertEqual(reconcile_wallet(self.wallets["inversor-a"].pk)["stored"], 0)
        self.mark(1950, "oro-margen-liberado")
        self.prepare(2)
        self.approve(2)
        self.assertEqual(reconcile_wallet(self.wallets["inversor-a"].pk)["stored"], Decimal("4147.70"))

    def test_sequential_snapshots_and_full_exit_settle_at_reserved_prices(self):
        self.config("request")
        self.mark(2200, "oro-primera")
        self.redeem("request", percent=100)
        self.mark(1950, "oro-segunda")
        self.redeem("request", actor="inversor-b", percent=100)
        quotes = list(self.pool.movements.filter(kind="rescate").order_by("pk"))
        # After A exits, B owns 50 of 180 active units and shares the price fall with C and D.
        self.assertEqual([m.redemption_quote["net"] for m in quotes], ["8295.38", "4814.10"])
        self.mark(2100, "oro-cierre-final")
        self.prepare(2)
        self.approve(2)
        for who, move in zip(("inversor-a", "inversor-b"), quotes):
            self.assertFalse(self.pool.lots.filter(wallet=self.wallets[who]).exists())
            self.assertEqual(reconcile_wallet(self.wallets[who].pk)["stored"], Decimal(move.redemption_quote["net"]))

    def test_mixed_policies_share_only_the_residual_position(self):
        self.config("request")
        self.mark(2200, "oro-solicitud")
        self.redeem("request")
        self.config("close")
        self.redeem("close", actor="inversor-b", percent=100)
        self.mark(1950, "oro-cierre")
        self.prepare(2)
        self.approve(2)
        report = self.pool.periods.get(number=2).statement
        self.assertEqual(reconcile_wallet(self.wallets["inversor-a"].pk)["stored"], Decimal("4147.70"))
        # Residual assets 21,515.38; B owns 50 of the 220 remaining units.
        self.assertEqual(reconcile_wallet(self.wallets["inversor-b"].pk)["stored"], Decimal("4889.86"))
        self.assertEqual(report["equity"], "16625.52")

    def test_fixed_claim_survives_sale_of_gold_before_close(self):
        self.config("request")
        self.mark(2200, "oro-solicitud")
        self.redeem("request")
        self.mark(1950, "oro-cerrado", margin=0)
        cut = self.data["periods"]["2"]
        cut.update(ounces="0", entry="0", cash="25700", floating="0", flat=True)
        sale = uuid4()
        cut["orders"].append(dict(id=sale.hex, venue_id="venta-antes-del-cierre", symbol="XAUUSD", side="sell",
                                  quantity="6", filled="6", price="1950", status="filled", realized="-300", cost="0"))
        self.save()
        self.post("master", "master", dict(action="send_order", period=2, key=sale, symbol="XAUUSD", side="sell", quantity=6))
        self.prepare(2)
        self.approve(2)
        report = self.pool.periods.get(number=2).statement
        self.assertEqual((report["equity"], report["fee"], report["withdrawals"]), ("21515.38", "36.92", "4147.70"))

    def test_older_or_inconsistent_cut_cannot_settle_a_fixed_quote(self):
        self.config("request")
        self.mark(2200, "oro-solicitud")
        self.redeem("request")
        for reference, age in (("oro-anterior", 10), ("oro-solicitud", 0)):
            self.mark(1950, reference, age=age)
            self.assertContains(self.prepare(2, 400), "coherente", status_code=400)
        self.assertFalse(self.pool.periods.filter(number=2).exists())
        self.assertEqual(reconcile_wallet(self.wallets["inversor-a"].pk)["stored"], 0)
