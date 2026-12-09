"""Offline replay through the Practice transport, PAMM portal and both Ops signatures."""
from copy import deepcopy
from decimal import Decimal as D
from fractions import Fraction as F
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import SkipTest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import json

from django.apps import apps
from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

if not apps.is_installed("pamm_wallet"):
    raise SkipTest("Requiere el portal PAMM aislado.")

from simulator.models import WalletTransaction
from .models import Pool, PracticeOpening, TreasuryStatement
from .oanda_practice import ADAPTER
from .oanda_practice.client import SYMBOL
from .oanda_practice.roundtrip import run
from .oanda_practice.statement import digest
from .oanda_practice.venue import statement_path
from .payments import submit
from .persistent import ROLES
from .rehearsal import seed


class PracticeTape:
    """One buy and one close per request pair. All account and execution IDs are test IDs."""
    account = "practice-fixture"
    loss = D("-0.0003")

    def __init__(self):
        self.balance = D("100000.0000")
        self.rows = []
        self.trades = {}
        self.writes = []
        self.lose_ack = False

    def append(self, instrument, **row):
        row.update(id=str(len(self.rows) + 1), accountID=self.account, instrument=instrument,
                   time=timezone.now().isoformat())
        self.rows.append(row)
        return row

    def request(self, method, path, data=None):
        url = urlsplit(path)
        query = parse_qs(url.query)
        opened = [t for t in self.trades.values() if t["state"] == "OPEN"]
        if method == "GET":
            if path == "/accounts":
                return {"accounts": [{"id": self.account}]}
            if not path:
                return {"account": dict(id=self.account, currency="USD", trades=opened, orders=[], positions=[],
                                        openPositionCount=len(opened), balance=str(self.balance), NAV=str(self.balance),
                                        marginUsed="0", marginAvailable=str(self.balance)),
                        "lastTransactionID": str(len(self.rows))}
            if url.path == "/instruments":
                return {"instruments": [dict(name=SYMBOL, minimumTradeSize="1", tradeUnitsPrecision=0)]}
            if url.path == "/pricing":
                return {"prices": [dict(instrument=SYMBOL, tradeable=True, bids=[{"price":"1.1"}], asks=[{"price":"1.2"}])]}
            if url.path == "/transactions/sinceid":
                return {"transactions": deepcopy(self.rows[int(query["id"][0]):])}
            if url.path == "/transactions/idrange":
                return {"transactions": deepcopy(self.rows[int(query["from"][0])-1:int(query["to"][0])])}
            if url.path.startswith("/trades/"):
                return {"trade": deepcopy(self.trades[url.path.split("/")[2]])}
        if (method, path) == ("POST", "/orders"):
            assert not opened and data["order"]["instrument"] == SYMBOL and data["order"]["units"] == "1"
            order = self.append(SYMBOL, type="MARKET_ORDER", clientExtensions=data["order"]["clientExtensions"])
            trade_id = str(len(self.rows) + 1)
            opened_trade = dict(tradeID=trade_id, units="1")
            fill = self.append(SYMBOL, type="ORDER_FILL", orderID=order["id"], units="1", price="1.08214",
                               pl="0", accountBalance=str(self.balance), tradeOpened=opened_trade)
            self.trades[trade_id] = dict(id=trade_id, state="OPEN", currentUnits="1", instrument=SYMBOL)
        elif method == "PUT" and len(opened) == 1 and path == f'/trades/{opened[0]["id"]}/close':
            assert data == {"units": "ALL"}
            trade = opened[0]
            order = self.append(SYMBOL, type="MARKET_ORDER")
            self.balance += self.loss
            fill = self.append(SYMBOL, type="ORDER_FILL", orderID=order["id"], units="-1", price="1.08185",
                               pl=str(self.loss), accountBalance=str(self.balance), tradesClosed=[dict(tradeID=trade["id"])],
                               reason="MARKET_ORDER_TRADE_CLOSE")
            trade.update(state="CLOSED", currentUnits="0", closingTransactionIDs=[fill["id"]], realizedPL=str(self.loss))
        else:
            raise AssertionError((method, path))
        self.writes.append((method, path))
        if self.lose_ack:
            raise TimeoutError("Simulated loss after the fill.")
        return {"orderCreateTransaction": deepcopy(order), "orderFillTransaction": deepcopy(fill)}


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PracticeCloseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        _, cls.users = seed(dict.fromkeys(ROLES, "test"))
        cls.pool = Pool.objects.create(name="Atlas FX Practice", strategy_key="atlas", execution_account=PracticeTape.account,
                                      master=cls.users["master"].wallet)

    def setUp(self):
        from .oanda_practice import venue
        # The PAMM test database has its usual isolated directory. Keep this tape isolated per test too.
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(venue, "state_directory", return_value=Path(tmp)))
        self.enterContext(patch("pamm_wallet.oanda_practice.roundtrip.state_directory", return_value=Path(tmp)))
        self.enterContext(override_settings(PAMM_CERTIFICATION_ADAPTERS={self.pool.execution_account: ADAPTER}))
        self.api = PracticeTape()
        self.client = Client(enforce_csrf_checks=True)

    def post(self, who, page, expected=302, **fields):
        self.client.force_login(self.users[who])
        self.client.get(reverse("login"))
        fields["csrfmiddlewaretoken"] = self.client.cookies[settings.CSRF_COOKIE_NAME].value
        response = self.client.post(reverse(page, args=[self.pool.pk]), fields)
        self.assertEqual(response.status_code, expected, response.content.decode()[-2000:])

    def approval(self, who, number, expected=302):
        self.post(who, "ops", expected, action="approve", period=number, revision=1)

    def execute(self, n):
        return run(self.pool, self.users["master"], n, self.api)

    def first_close(self):
        self.api.lose_ack = True
        # Restart after both fills, before recording the statement; query the original references.
        with patch("pamm_wallet.oanda_practice.roundtrip.get_statement", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                self.execute(1)
        cut = self.execute(1)
        self.assertEqual(D(cut["resultado"]), D("-0.0003"))
        self.post("operador", "venue_rehearsal", action="prepare", period=1, revision=1)
        self.approval("operador", 1, 403)
        self.approval("revisor", 1)
        self.approval("revisor", 1)
        self.assertEqual(cut, self.execute(1))
        self.assertEqual(len(self.api.writes), 2)
        p = self.pool.periods.get(number=1)
        self.assertEqual(p.statement["investors"], {})
        self.assertEqual((p.treasury_entry.closing, p.treasury_entry.residual, p.treasury_entry.posted),
                         (D("99999.9997"), D("-0.0003"), 0))
        self.assertEqual(self.pool.instructions.filter(period=1).count(), 2)
        self.assertEqual(TreasuryStatement.objects.filter(period=p).count(), 1)

    def replay(self, mode):
        self.first_close()
        a = self.users["inversor-a"]
        self.pool.members.add(a.wallet)
        submit(a, "deposit", 1000, uuid4())
        self.post("operador", "ops", action="practice_policy", period=2, policy=mode)
        entry = dict(action="request", period=2, kind="aporte", value="1000", key=str(uuid4()), fee_version=0)
        self.post("inversor-a", "inversion", **entry)
        self.post("inversor-a", "inversion", **entry)
        before = WalletTransaction.objects.count()
        opening = PracticeOpening.objects.get(pool=self.pool, number=2)
        self.assertEqual(opening.movement.entry.amount.copy_abs(), D("1000"))
        self.post("operador", "ops", 400, action="practice_policy", period=2, policy=mode)
        self.execute(2)
        self.post("operador", "venue_rehearsal", action="prepare", period=2, revision=1)
        self.approval("operador", 2, 403)
        path = statement_path(self.api.account, 2)
        original = path.read_bytes()
        modified = json.loads(original)
        modified["corte"]["operaciones"][0]["precio"] = "1.0900"
        modified["sha256"] = digest(modified["corte"])
        path.write_text(json.dumps(modified))
        self.approval("revisor", 2, 400)
        self.assertFalse(self.pool.periods.get(number=2).approved_at)
        path.write_bytes(original)
        self.approval("revisor", 2)
        self.approval("revisor", 2)
        self.execute(2)
        p = self.pool.periods.get(number=2)
        self.assertEqual((p.prepared_by, p.approved_by), (self.users["operador"], self.users["revisor"]))
        rec = p.fictitious_execution["allocation"]
        expected = F(1000) / (F("99999.9997") + 1000) if mode == "prorrata" else F(1)
        self.assertEqual(F(rec["membership"]), expected)
        self.assertEqual(F(rec["client_pnl"]), expected * F("-0.0003"))
        self.assertEqual(F(rec["client_pnl"]) + F(rec["treasury_pnl"]), F("-0.0003"))
        self.assertEqual(F(rec["client_carry"]), F(rec["client_pnl"]))
        self.assertEqual(F(rec["client_end"]) + F(rec["treasury_end"]), F("99999.9994") + 1000)
        self.assertEqual(rec["prior_residual"], "-0.0003")
        self.assertEqual(D(p.statement["fee"]), 0)
        self.assertEqual(self.pool.periods.count(), 2)
        self.assertEqual(len(self.api.writes), 4)
        self.assertEqual(self.pool.instructions.count(), 4)
        self.assertEqual(self.pool.movements.count(), 1)
        self.assertEqual(self.pool.lots.count(), 1)
        self.pool.refresh_from_db()
        self.assertEqual((self.pool.equity, self.pool.next_period), (D("1000.00"), 3))
        self.assertEqual(self.pool.periods.get(number=1).treasury_entry.residual, D("-0.0003"))
        a.wallet.refresh_from_db()
        self.assertEqual(a.wallet.available_balance, 0)
        self.assertEqual(WalletTransaction.objects.count(), before)
        self.client.force_login(a)
        url = reverse("inversion", args=[self.pool.pk])
        page = self.client.get(url)
        self.assertContains(page, rec["client_display"] + " USD")
        self.assertNotContains(page, "Resultado nuevo de Tesorería")
        self.assertEqual(self.client.get(reverse("pamm_fee_ledger", args=[self.pool.pk])).status_code, 403)
        self.client.force_login(self.users["inversor-b"])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.users["operador"])
        for name in ("pamm_fee_ledger", "ops"):
            page = self.client.get(reverse(name, args=[self.pool.pk]))
            self.assertContains(page, rec["treasury_display"] + " USD")
            self.assertContains(page, rec["client_display"] + " USD")

    def test_treasury_then_proportional_investment(self):
        self.replay("prorrata")

    def test_treasury_then_investor_only(self):
        self.replay("solo-inversor")

    def test_missing_journal_after_fill_fails_before_any_new_order(self):
        with patch("pamm_wallet.oanda_practice.roundtrip.get_statement", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                self.execute(1)
        statement_path(self.api.account, 1).with_name("orders-1.json").unlink()
        with self.assertRaisesMessage(ValueError, "falta su diario"):
            self.execute(1)
        self.assertEqual(len(self.api.writes), 2)
        self.assertEqual(self.pool.instructions.count(), 2)

    def test_second_investor_joins_after_first_signed_allocation(self):
        self.replay("prorrata")
        previous = self.pool.periods.get(number=2).fictitious_execution["allocation"]
        a, b = self.users["inversor-a"], self.users["inversor-b"]
        self.pool.members.add(b.wallet)
        submit(b, "deposit", 500, uuid4())
        self.post("operador", "ops", action="practice_policy", period=3, policy="prorrata")
        entry = dict(action="request", period=3, kind="aporte", value="500", key=str(uuid4()), fee_version=0)
        self.post("inversor-b", "inversion", **entry)
        self.post("inversor-b", "inversion", **entry)
        self.post("operador", "ops", 400, action="practice_policy", period=3, policy="solo-inversor")
        self.execute(3)
        self.post("inversor-b", "inversion", 400, **dict(entry, key=str(uuid4())))
        # Practice posts B's units before trading; the published ownership still belongs to period 2.
        for user, signed_share in ((a, 100), (b, 0)):
            self.client.force_login(user)
            page = self.client.get(reverse("inversion", args=[self.pool.pk]))
            self.assertEqual(page.context["closing_share_percent"], signed_share)
        self.post("operador", "venue_rehearsal", action="prepare", period=3, revision=1)
        self.approval("operador", 3, 403)
        self.approval("revisor", 3)
        count = WalletTransaction.objects.count()
        self.approval("revisor", 3)
        self.execute(3)
        self.assertEqual((WalletTransaction.objects.count(), len(self.api.writes)), (count, 6))
        period = self.pool.periods.get(number=3)
        part = period.fictitious_execution["allocation"]
        expected = {a.wallet.pk: F(previous["client_end"]), b.wallet.pk: F(500)}
        total = sum(expected.values()) + F(previous["treasury_end"])
        self.assertEqual(F(part["treasury_opening"]), F(previous["treasury_end"]))
        self.assertEqual(len(part["holders"]), 2)
        values = {}
        for row in part["holders"]:
            capital = expected[row["wallet_id"]]
            self.assertEqual(F(row["opening_exact"]), capital)
            self.assertEqual(F(row["client_pnl"]), capital / total * F(self.api.loss))
            values[row["holder"]] = row["client_display"] + " USD"
        self.assertEqual(sum(F(r["client_pnl"]) for r in part["holders"]) + F(part["treasury_pnl"]), F(self.api.loss))
        self.assertEqual(D(period.statement["equity"]), D("1500.00"))
        for user, other in ((a, b), (b, a)):
            self.client.force_login(user)
            page = self.client.get(reverse("inversion", args=[self.pool.pk]))
            self.assertEqual(page.context["closing_share_percent"], F(200, 3) if user == a else F(100, 3))
            self.assertContains(page, "Participación en la operación")
            self.assertContains(page, values[user.username])
            self.assertNotContains(page, values[other.username])
        self.client.force_login(self.users["operador"])
        for name in ("ops", "pamm_fee_ledger"):
            page = self.client.get(reverse(name, args=[self.pool.pk]))
            for text in values.values():
                self.assertContains(page, text)
        self.post("operador", "ops", action="practice_policy", period=4, policy="solo-inversor")
        self.api.loss = D("0.12")
        self.execute(4)
        self.post("operador", "venue_rehearsal", action="prepare", period=4, revision=1)
        self.approval("revisor", 4)
        continued = self.pool.periods.get(number=4).fictitious_execution["allocation"]
        self.assertEqual(F(continued["treasury_pnl"]), 0)
        self.assertEqual(sum(F(r["client_pnl"]) for r in continued["holders"]), F("0.12"))

    def test_redeem_in_practice_and_withdraw_once(self):
        from .payments import sign_withdrawal
        from simulator.models import PayoutAttempt
        from simulator.wallet_ledger import reconcile_wallet
        self.replay("prorrata")
        b = self.users["inversor-b"]
        self.pool.members.add(b.wallet)
        deposit = uuid4()
        for _ in range(2):
            submit(b, "deposit", 500, deposit)
        self.post("operador", "ops", action="practice_policy", period=3, policy="prorrata")
        self.post("inversor-b", "inversion", action="request", period=3, kind="aporte",
                  value="500", key=str(uuid4()), fee_version=0)
        redeem = dict(action="request", period=3, kind="rescate", value="100", key=str(uuid4()))
        for _ in range(2):
            self.post("inversor-b", "inversion", **redeem)
        self.execute(3)
        self.post("inversor-a", "inversion", 400, **dict(redeem, key=str(uuid4())))
        self.post("operador", "venue_rehearsal", action="prepare", period=3, revision=1)
        self.approval("operador", 3, 403)
        self.approval("revisor", 3)
        self.approval("revisor", 3)
        p = self.pool.periods.get(number=3)
        exit_row = self.pool.movements.get(period=3, kind="rescate")
        self.assertEqual(exit_row.entry.amount, 500)
        self.assertFalse(self.pool.lots.filter(wallet=b.wallet).exists())
        details = p.statement["practice_settlement"]
        self.assertEqual(D(details["reserve_after"]), 1000)
        residual = F(details["inactive_residuals"][str(b.wallet.pk)])
        holder = next(r for r in p.fictitious_execution["allocation"]["holders"] if r["holder"] == b.username)
        self.assertEqual(residual, F(holder["client_end"]) - 500)
        attempt_key = uuid4()
        for _ in range(2):
            withdrawal = submit(b, "withdraw", 500, attempt_key).withdrawal
        sign_withdrawal(self.users["operador"], withdrawal.pk, "first")
        for _ in range(2):
            sign_withdrawal(self.users["revisor"], withdrawal.pk, "second")
        withdrawal.refresh_from_db()
        self.assertEqual(withdrawal.status, withdrawal.STATUS_COMPLETED)
        self.assertEqual(PayoutAttempt.objects.get(withdrawal_request=withdrawal).confirmed_amount, withdrawal.net_amount)
        self.assertEqual(withdrawal.fee_amount + withdrawal.net_amount, 500)
        b.wallet.refresh_from_db()
        self.assertEqual(b.wallet.available_balance, 0)
        self.assertTrue(reconcile_wallet(b.wallet.pk)["ok"])
        self.post("operador", "ops", action="practice_policy", period=4, policy="prorrata")
        self.execute(4)
        self.post("operador", "venue_rehearsal", action="prepare", period=4, revision=1)
        self.approval("revisor", 4)
        split = self.pool.periods.get(number=4).fictitious_execution["allocation"]
        self.assertEqual([r["holder"] for r in split["holders"]], ["inversor-a"])
        self.assertEqual(F(split["inactive_residuals"][str(b.wallet.pk)]), residual)
        self.assertEqual(F(split["holders"][0]["client_pnl"]) + F(split["treasury_pnl"]), F(self.api.loss))

    def test_partial_redemption_carries_only_the_remaining_exact_capital(self):
        self.replay("prorrata")
        self.post("operador", "ops", action="practice_policy", period=3, policy="prorrata")
        self.post("inversor-a", "inversion", action="request", period=3, kind="rescate", value="50", key=str(uuid4()))
        self.execute(3)
        self.post("operador", "venue_rehearsal", action="prepare", period=3, revision=1)
        self.approval("revisor", 3)
        third = self.pool.periods.get(number=3)
        self.assertEqual(third.statement["practice_settlement"], {"reserve_after": "500.00", "inactive_residuals": {}})
        self.assertEqual(self.pool.movements.get(period=3).entry.amount, 500)
        prior = third.fictitious_execution["allocation"]["holders"][0]
        self.post("operador", "ops", action="practice_policy", period=4, policy="prorrata")
        self.execute(4)
        self.post("operador", "venue_rehearsal", action="prepare", period=4, revision=1)
        self.approval("revisor", 4)
        fourth = self.pool.periods.get(number=4).fictitious_execution["allocation"]
        self.assertEqual(F(fourth["holders"][0]["opening_exact"]), F(prior["client_end"]) - 500)
        self.assertEqual(D(fourth["reserve"]), 500)

    def test_fee_only_cutoff_cannot_spend_unfunded_provider_profit(self):
        self.replay("solo-inversor")
        self.post("operador", "ops", action="practice_policy", period=3, policy="solo-inversor")
        self.api.loss = D("10000")
        self.execute(3)
        self.post("operador", "venue_rehearsal", 400, action="prepare", period=3, revision=1)
        self.assertFalse(self.pool.periods.filter(number=3).exists())
        self.pool.refresh_from_db()
        self.assertEqual(self.pool.next_period, 3)

    def test_practice_partial_redemption_and_local_reserve_limit(self):
        self.replay("solo-inversor")
        a = self.users["inversor-a"]
        self.post("operador", "ops", action="practice_policy", period=3, policy="solo-inversor")
        self.post("inversor-a", "inversion", action="request", period=3, kind="rescate", value="50", key=str(uuid4()))
        self.api.loss = D("2000")
        self.execute(3)
        self.post("operador", "venue_rehearsal", 400, action="prepare", period=3, revision=1)
        self.assertFalse(self.pool.periods.filter(number=3).exists())
        self.assertFalse(self.pool.movements.get(period=3).settled)
        self.assertEqual(a.wallet.available_balance, 0)

    def test_unconfigured_account_cannot_trade(self):
        with override_settings(PAMM_CERTIFICATION_ADAPTERS={}):
            with self.assertRaises(ValueError):
                self.execute(1)
        self.assertFalse(self.api.writes)
