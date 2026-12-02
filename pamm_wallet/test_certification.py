from dataclasses import replace
from decimal import Decimal as D
from unittest import SkipTest
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.utils import timezone

if not apps.is_installed("pamm_wallet"):
    raise SkipTest("Requiere el portal PAMM aislado.")

from simulator.models import WalletTransaction
from simulator.pamm_execution import InstrumentLimits, PeriodOrderList, PoolValuation, VenueOrderReport
from .models import Period
from .persistent import ROLES
from .rehearsal import seed


class VendorSandbox:
    environment = "sandbox"
    integration_label = "Proveedor independiente de certificación"

    def __init__(self):
        self.orders = {}
        self.fills = {}
        self.timestamp = timezone.now()
        self.hidden = None
        self.complete = True
        self.spread_cost = D("1.25")
        self.snapshot_ref = "corte-2"
        self.down = False

    def sandbox_instruments(self, account):
        return dict.fromkeys(("X", "Y"), InstrumentLimits(D("0.25"), D(5), D("0.25")))

    def submit_market_order(self, order):
        key = order.client_order_id
        if key in self.orders:
            raise AssertionError("El cliente reenvió una orden ya ejecutada.")
        self.orders[key] = order
        pnl = D(1000) * order.quantity_units if order.side == "sell" else D(0)
        self.fills[key] = VenueOrderReport(key, "venue-"+key, "filled", order.quantity_units, D(125), pnl, self.spread_cost)
        if len(self.orders) == 1:
            self.hidden = key
            raise TimeoutError
        return self.fills[key]

    def lookup_order(self, account, key):
        if key == self.hidden:
            self.hidden = None
            return VenueOrderReport(key, None, "unknown", D(0), None)
        return self.fills.get(key, VenueOrderReport(key, None, "not_found", D(0), None))

    def read_period_orders(self, account, number):
        if self.down:
            raise TimeoutError
        return PeriodOrderList(account, number, "corte-2", self.complete, tuple(reversed(self.orders.values())))

    def read_pool_valuation(self, account, number):
        equity = D(16000) + sum(f.cash_delta_before_cost_usd - f.cost_usd for f in self.fills.values())
        return PoolValuation(account, number, self.snapshot_ref, self.timestamp, "USD", equity, equity-D(20),
                             False, True, D(20))


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class CertificationFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.pool, cls.users = seed(dict.fromkeys(ROLES, "test"))

    def setUp(self):
        self.vendor = VendorSandbox()
        path = f"{__name__}.build_adapter"
        self.enterContext(override_settings(PAMM_CERTIFICATION_ADAPTERS={self.pool.execution_account: path}))
        self.factory = self.enterContext(patch(path, create=True, return_value=self.vendor))
        self.client = Client(enforce_csrf_checks=True)
        self.ops = f"/staff/ops/pamm/{self.pool.pk}/"
        self.cutoff = f"/staff/ops/pamm/proveedor/{self.pool.pk}/"
        self.master = f"/pamm/master/{self.pool.pk}/"
        self.before = WalletTransaction.objects.count()

    def post(self, name, path, **fields):
        self.client.force_login(self.users[name])
        self.client.get("/ingresar/")
        fields["csrfmiddlewaretoken"] = self.client.cookies[settings.CSRF_COOKIE_NAME].value
        return self.client.post(path, fields)

    def order(self, symbol, side, quantity, key=None):
        key = key or uuid4()
        response = self.post("master", self.master, action="send_order", period=2, key=key,
                             symbol=symbol, side=side, quantity=quantity)
        self.assertEqual(response.status_code, 302)
        return key

    def prepare(self):
        return self.post("operador", self.cutoff, action="prepare", period=2, revision=1)

    def approve(self):
        return self.post("revisor", self.ops, action="approve", period=2, revision=1)

    def test_roles_orders_corrections_and_idempotent_payment(self):
        self.assertEqual(self.post("inversor-a", self.master, action="send_order").status_code, 404)
        self.assertEqual(self.post("operador", self.master, action="send_order").status_code, 404)
        self.assertEqual(self.post("operador", self.ops, action="prepare", period=2, revision=1, gross=10, free_cash=10).status_code, 400)
        self.assertEqual(self.post("master", self.master, action="send_order", period=2, key=uuid4(),
                                   symbol="X", side="buy", quantity=".35").status_code, 400)
        self.assertFalse(self.pool.instructions.exists())
        key = self.order("X", "buy", "1.25")
        self.assertEqual(self.pool.instructions.get().status, "unknown")
        self.assertEqual(self.post("master", self.master, action="send_order", period=2, key=uuid4(),
                                   symbol="X", side="buy", quantity="1.25").status_code, 400)
        self.assertEqual(len(self.vendor.orders), 1)
        self.assertEqual(self.post("master", self.master, action="retry_order", key=key).status_code, 302)
        self.order("X", "buy", "1.25", key)
        self.assertEqual(self.pool.instructions.get().status, "filled")
        self.assertEqual(self.prepare().status_code, 400)  # The account is still long X.
        self.order("Y", "buy", ".75")
        self.order("Y", "sell", ".75")
        self.order("X", "sell", "1.25")
        self.assertEqual(self.prepare().status_code, 302)
        self.assertEqual(self.prepare().status_code, 302)
        draft = Period.objects.get(pool=self.pool, number=2)
        self.assertEqual(draft.gross, D(17995))
        self.assertEqual(len(draft.fictitious_execution["events"]), 4)
        self.assertEqual(self.post("operador", self.ops, action="approve", period=2, revision=1).status_code, 403)
        self.vendor.down = True
        self.assertEqual(self.approve().status_code, 400)
        self.vendor.down = False
        fill = self.vendor.fills[key.hex]
        self.vendor.fills[key.hex] = replace(fill, average_fill_price=D(129))
        self.assertEqual(self.approve().status_code, 400)
        with override_settings(PAMM_CERTIFICATION_ADAPTERS={}):
            self.assertEqual(self.approve().status_code, 400)
        self.assertEqual(WalletTransaction.objects.count(), self.before)
        self.vendor.fills[key.hex] = fill
        self.assertEqual(self.approve().status_code, 302)
        self.vendor.down = True  # A retried, already signed close requires no new provider call.
        self.assertEqual(self.approve().status_code, 302)
        self.assertEqual(WalletTransaction.objects.count(), self.before+1)
        self.assertEqual(self.pool.instructions.count(), 4)
        self.assertEqual(len(self.vendor.orders), 4)
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.next_period, 3)

    def test_incomplete_manifest_wrong_environment_and_accounting_mismatch(self):
        self.vendor.environment = "live"
        self.assertEqual(self.prepare().status_code, 400)
        self.vendor.environment = "sandbox"
        self.vendor.complete = False
        self.assertEqual(self.prepare().status_code, 400)
        self.vendor.complete = True
        self.vendor.snapshot_ref = "other-cut"
        self.assertEqual(self.prepare().status_code, 400)
        self.vendor.snapshot_ref = "corte-2"
        key = self.order("X", "buy", "1")
        # Dropping both the order and its cash effect still disagrees with the master's persisted instruction.
        self.vendor.orders.pop(key.hex)
        self.vendor.fills.pop(key.hex)
        self.assertEqual(self.prepare().status_code, 400)
        self.assertFalse(Period.objects.filter(pool=self.pool, number=2).exists())
        self.assertEqual(WalletTransaction.objects.count(), self.before)
