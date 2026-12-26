from decimal import Decimal as M

from django.test import TestCase, override_settings
from django.utils import timezone as tz

from simulator import ib_commission_reversal as ar
from simulator.crm_metrics import build_metrics
from simulator.models import IBCommissionObligation as O
from simulator.models import (
    LedgerEntry,
    PayoutAttempt,
    WalletTransaction,
    WithdrawalRequest,
)
from simulator.tests import test_crm_metrics as crm
from simulator.tests import test_ib_settlement_integrity as settle
from simulator.tests import test_ib_treasury_credit_03 as ib
from simulator.tests.factories import make_account, make_trade, make_user


def ago(days):
    return tz.now() - tz.timedelta(days=days)


def shift(obj, **kw):
    type(obj).objects.filter(pk=obj.pk).update(**kw)


@override_settings(INTERACTIVE_SESSION_ENABLED=False)
class Informes(TestCase):
    def setUp(self):
        self.u = make_user(email="cliente-interno@example.invalid")
        self.ref = ib._make_referral()
        self.a = ib._make_attribution(self.u, self.ref)
        shift(self.u, date_joined=ago(70))
        shift(self.a, attributed_at=ago(65))
        self.client.force_login(self.ref.user)

    def get(self, path, **params):
        res = self.client.get(path, params)
        self.assertEqual(res.status_code, 200)
        return res

    def credit(self, fn, age=1, **kw):
        r = fn(self.u, **kw)
        shift(r, created_at=ago(age), credited_at=ago(age))
        return r

    @override_settings(LUMA_PAYMENTS_ENABLED=True)
    def test_deposit_sources(self):
        dep = self.credit(crm.legacy, amount="30", confirmed_amount_usd=M("27"), linked=False)
        from simulator.luma_payments import settle_receipt
        from simulator.wallet_ledger import (
            credit_wallet,
            get_or_create_wallet,
            reconcile_wallet,
        )

        wallet, _ = get_or_create_wallet(self.u)
        credit_wallet(wallet.pk, M("27"), WalletTransaction.TX_DEPOSIT, deposit=dep)
        q = crm.luma(self.u, amount="25", status="WAITING")
        shift(q, intent_token="ficticio-interno", created_at=ago(1))
        data = {
            "token": "ficticio-interno",
            "status": "VERIFIED",
            "deposit_receipt": {
                "event_id": "evento-ficticio",
                "tx_hash": "a" * 64,
                "currency": q.currency,
                "gross_amount": "25",
                "net_amount": "25",
                "fee_amount": "0",
            },
            "amount": "25",
            "network": q.network,
            "currency": q.currency,
            "customer_id": q.customer_ref,
            "project_slug": q.project_slug,
        }
        sim = {"event_id": "evento-ficticio", "event": "payment_intent.verified", "data": data}
        self.assertEqual(settle_receipt(sim), "credited")
        self.assertEqual(settle_receipt(sim), "duplicate")
        wallet.refresh_from_db()
        self.assertEqual(wallet.available_balance, 52)
        self.assertTrue(reconcile_wallet(wallet.pk)["ok"])
        self.assertEqual(
            wallet.transactions.count()
            if hasattr(wallet, "transactions")
            else WalletTransaction.objects.filter(wallet=wallet).count(),
            2,
        )
        dash = self.get("/associates/", period="7d").context
        crm_total = build_metrics(period="all", ib=str(self.ref.pk))["totals"]["deposits_total"]
        self.client.force_login(self.u)
        res = self.get("/deposit/history/")
        rows = list(res.context["deposits"])
        self.assertEqual(
            (crm_total, dash["ib_deposits_total"], len(rows), sum(r.posted for r in rows)), (52, 52, 2, 52)
        )
        self.assertContains(res, "Luma")
        confirm = self.get(f"/deposit/{dep.pk}/status.json").json()
        self.assertEqual((confirm["amount_usd"], confirm["credited_usd"]), ("30.00", "27.00"))
        self.assertEqual(self.get(f"/deposit/{dep.pk}/").context["posted_amount"], 27)
        table = self.get("/history/statement/", format="csv", period="all").content.decode("utf-8-sig")
        self.assertIn("Saldo final,52.00", table)
        self.assertEqual(table.count("Movimiento,"), 2)
        self.assertRegex(res.content.decode(), r'dh-amount">\$27[,.]00')

    def test_challenge(self):
        from simulator.tests.factories import make_challenge_product

        prod = make_challenge_product()
        dep = self.credit(crm.legacy, amount=str(prod.price_usd), challenge_product=prod)
        dash = self.get("/associates/", period="all").context
        self.assertEqual(dash["ib_deposits_total"], 0)
        self.client.force_login(self.u)
        page = self.get("/deposit/history/")
        self.assertContains(page, "Compra de desafío")
        self.assertEqual([r.pk for r in page.context["deposits"]], [dep.pk])

    def test_registration_vs_activity(self):
        self.credit(crm.luma, amount="25")
        crm_total = build_metrics(period="7d", ib=str(self.ref.pk))["totals"]
        clients = self.get("/associates/clients/", period="7d").context
        dash = self.get("/associates/", period="7d").context
        values = (
            crm_total["registrations"],
            crm_total["deposits_total"],
            clients["total_clients"],
            dash["ib_deposits_total"],
        )
        self.assertEqual(values, (0, 0, 0, 25))

    def test_export_dates_and_privacy(self):
        self.credit(crm.luma, amount="25")
        url = "/associates/statement/"
        opt = dict(format="csv", period="7d")
        self.assertContains(self.get(url, **opt), "IB · Movimientos")
        self.assertContains(self.get(url, **opt), "Depósitos 25.00")
        opt["basis"] = "registration"
        table = self.get(url, **opt)
        self.assertContains(table, "IB · Altas directas")
        self.assertContains(table, "Depósitos 0.00")
        self.assertNotContains(table, "Altas del día")
        shift(self.u, date_joined=ago(3))
        shift(self.a, attributed_at=ago(2))
        table = self.get(url, **opt)
        self.assertContains(table, "Altas del día")
        self.assertContains(table, "Clientes directos 1")
        self.assertNotContains(table, self.u.email)
        self.assertContains(table, "Depósitos 25.00")
        opt["format"] = "pdf"
        pdf = self.get(url, **opt)
        self.assertEqual(pdf["Content-Disposition"][:-5], table["Content-Disposition"][:-5])
        self.assertEqual(self.client.get(url, {"basis": "other", "format": "csv"}).status_code, 400)

    def test_history(self):
        acct = make_account(self.u, account_type="DEMO", balance=55)
        x = make_trade(acct, symbol="BTCUSD", exit_price="1.23", profit_loss="12")
        shift(x, opened_at=ago(15), closed_at=ago(14))
        y = make_trade(acct, symbol="BTCUSD", exit_price="1.22", profit_loss="3")
        shift(y, opened_at=ago(2), closed_at=ago(1))
        LedgerEntry.objects.bulk_create(
            [
                LedgerEntry(account=acct, event_type="DEPOSIT", amount=1, balance_after=i + 1)
                for i in range(55)
            ]
        )
        self.client.force_login(self.u)
        s = self.client.session
        s["account_id"] = acct.pk
        s.save()
        r = self.get("/history/", period="7d", symbol="BTCUSD").context
        values = (
            r["total"],
            r["total_pnl"],
            LedgerEntry.objects.filter(account=acct).count(),
            len(r["ledger"]),
        )
        self.assertEqual(values, (1, 3, 55, 50))
        self.assertEqual(len(self.get("/history/", events=2).context["ledger"]), 5)
        options = dict(account=acct.pk, period="7d")
        table = self.get("/history/statement/", format="csv", **options)
        self.assertEqual(table.content.count(b"Movimiento,"), 55)
        self.assertEqual(table.content.count(b"Cierre,"), 1)
        self.assertIn(b"Saldo final,55.00", table.content)
        pdf = self.get("/history/statement/", format="pdf", **options)
        self.assertTrue(pdf.content.startswith(b"%PDF-"))
        self.assertEqual(pdf["Content-Disposition"][:-5], table["Content-Disposition"][:-5])
        self.assertIn("no-store", pdf["Cache-Control"])

    def test_ib_pager(self):
        rule = ib._make_rule(referral=self.ref)
        for i in range(21):
            ob = ib._make_obligation(self.ref, rule, calculated_amount="1.00")
            if i < 20:
                shift(ob, created_at=ago(20))
        page = self.get("/associates/", period="7d")
        ctx = page.context
        self.assertEqual(ctx["period_summary"]["generated"], 1)
        self.assertEqual(ctx["history_page"].paginator.count, 1)
        page = self.get("/associates/", period="30d")
        self.assertContains(page, 'href="?period=30d&amp;page=2"')
        nextpage = self.get("/associates/", period="30d", page=2)
        self.assertEqual(len(nextpage.context["history_rows"]), 1)
        self.assertEqual(nextpage.context["period"], "30d")

    def test_withdrawal(self):
        wd = WithdrawalRequest.objects.create(
            user=self.u,
            amount_usd="100",
            fee_rate="3",
            fee_amount="3",
            net_amount="97",
            crypto_currency="USDT",
            wallet_address="ficticio",
            status="completed",
        )
        shift(wd, created_at=ago(10))
        a = PayoutAttempt.objects.create(
            withdrawal_request=wd,
            provider="sim",
            attempt_number=1,
            idempotency_key="sim21",
            requested_amount_usd="97",
            requested_asset="USDT",
            destination_address="ficticio",
            status="completed",
            completed_at=ago(1),
        )
        shift(a, created_at=ago(9), submitted_at=ago(9))
        v = tuple(self.get("/associates/", period=p).context["ib_withdrawals_total"] for p in ("7d", "30d"))
        self.assertEqual(v, (100, 100))
        payment = self.get("/associates/", period="7d").context["payments"]
        self.assertEqual((payment["gross"], payment["net"], payment["fee"]), (100, 97, 3))

    def test_demo(self):
        make_account(self.u, account_type="DEMO")
        self.credit(crm.luma, amount="25")
        vals = [
            build_metrics(period="all", ib=str(self.ref.pk), account_scope=scope)["totals"]["deposits_total"]
            for scope in ["real", "demo"]
        ]
        self.assertEqual(vals, [25, 0])

    def test_privacy(self):
        alt = make_user()
        ib._make_attribution(alt, ib._make_referral())
        crm.luma(alt, amount="89")
        r = self.get("/associates/clients/", q=alt.username)
        self.assertEqual(r.context["total_clients"], 0)
        self.assertEqual(self.get("/associates/", period="all").context["ib_deposits_total"], 0)

    def test_owned_exports_and_scope(self):
        other = make_user()
        account = make_account(other)
        self.client.force_login(self.u)
        for fmt in ("csv", "pdf"):
            self.assertEqual(
                self.client.get("/history/statement/", dict(format=fmt, account=account.pk)).status_code, 404
            )
            self.assertEqual(
                self.client.get("/associates/statement/", dict(format=fmt, referral=self.ref.pk)).status_code,
                404,
            )
        from simulator.models import Referral

        self.assertFalse(Referral.objects.filter(user=self.u).exists())
        self.client.logout()
        for path in ("/history/statement/", "/associates/statement/"):
            self.assertEqual(self.client.get(path, {"format": "csv"}).status_code, 302)

    def test_bad_ranges(self):
        for opt in [
            {"from": "2026-02-31"},
            {"from": "2024-02-01", "to": "2024-01-01"},
            {"period": "invalid"},
            {"to": "9999-12-31"},
        ]:
            self.assertEqual(
                self.client.get("/associates/statement/", dict(format="csv", **opt)).status_code, 400
            )
        self.assertEqual(self.client.post("/associates/statement/").status_code, 405)

    def test_checked_boundaries_and_drift(self):
        acct = make_account(self.u, account_type="STANDARD", balance="110")
        start = ago(7).replace(hour=0, minute=0, second=0, microsecond=0)
        for offset, total in [(-1, 90), (0, 100), (86400, 110)]:
            item = LedgerEntry.objects.create(
                account=acct, event_type="DEPOSIT", amount=10, balance_after=total
            )
            shift(item, created_at=start + tz.timedelta(seconds=offset))
        self.client.force_login(self.u)
        params = {"account": acct.pk, "format": "csv", "from": start.date(), "to": start.date()}
        res = self.get("/history/statement/", **params)
        self.assertIn(b"Saldo inicial,90.00", res.content)
        self.assertIn(b"Saldo final,100.00", res.content)
        self.assertEqual(res.content.count(b"Movimiento,"), 1)
        shift(item, balance_after=200)
        self.assertEqual(self.client.get("/history/statement/", params).status_code, 400)

    def test_dedup_and_private_csv(self):
        dep = self.credit(crm.legacy, amount="25")
        q = self.credit(crm.luma, amount="25")
        shift(q.wallet_transaction, deposit=dep)
        self.client.force_login(self.u)
        page = self.get("/deposit/history/")
        self.assertEqual(len(page.context["deposits"]), 1)
        self.assertTrue(page.context["deposits"][0].is_luma)

    def test_indirect_ib(self):
        other = ib._make_referral()
        rule = ib._make_rule(referral=other)
        ib._make_attribution(make_user(), other)
        ib._make_obligation(other, rule, calculated_amount="999")
        r = ib._make_rule(referral=self.ref)
        from simulator.models import IBCommissionRule

        ib._make_obligation(self.ref, r, rule_type=IBCommissionRule.RULE_SUB_IB_PER_LOT)
        res = self.get("/associates/statement/", format="csv", referral=other.pk)
        self.assertContains(res, "Red")
        self.assertNotContains(res, self.u.username)
        self.assertNotContains(res, "999.00")
        self.assertNotContains(res, self.u.email)
        self.assertIn("attachment", res["Content-Disposition"])
        cohort = self.get("/associates/statement/", format="csv", period="all", basis="registration")
        self.assertNotContains(cohort, ",Generación,")
        self.assertNotContains(cohort, self.u.email)
        self.assertNotContains(cohort, "999.00")


@override_settings(IB_SETTLEMENT_FROM="2020-01-01T00:00:00+00:00")
class Neto(TestCase):
    setUp = settle.SettlementIntegrityTests.setUp
    prep = settle.SettlementIntegrityTests.prep
    post = settle.SettlementIntegrityTests.post
    credit = settle.SettlementIntegrityTests.credit
    lot = settle.SettlementIntegrityTests.lot
    adjustment = settle.SettlementIntegrityTests.adjustment

    def test_fractions(self):
        settle.R.objects.filter(pk=self.rule.pk).update(fixed_amount=M("0.50"))
        obs = [self.lot("0.01") for i in range(2)]
        self.client.force_login(self.ib)
        dash = self.client.get("/associates/").context
        self.assertEqual(dash["commission_summary"]["pending"], M("0.01"))
        self.assertEqual([o.status for o in obs], [O.ST_ACCRUED, O.ST_PENDING])
        self.assertEqual(M(obs[0].metadata["carry_after"]), M("0.005"))
        self.assertEqual(M(obs[1].metadata["carry_after"]), 0)

    def test_ib_drift_blocks_export(self):
        ob = self.credit()
        shift(ob, calculated_amount=M("17.00"))
        self.client.force_login(self.ib)
        self.assertEqual(self.client.get("/associates/statement/", {"format": "pdf"}).status_code, 400)

    def test_direct_scope_reversal(self):
        ob = self.credit()
        a, op = self.adjustment(ob)
        self.post(op)
        self.assertEqual(ar.reconcile_pending_adjustments()["executed"], 1)
        self.client.force_login(self.ib)
        path = "/associates/statement/"
        opts = {"format": "csv", "period": "all", "basis": "registration"}
        self.assertContains(self.client.get(path, opts), "Neto acreditado,10.00")
        shift(self.client_user, date_joined=ago(70))
        opts["period"] = "7d"
        table = self.client.get(path, opts)
        self.assertContains(table, "Neto acreditado,0.00")
        self.assertNotContains(table, ",Ajuste,")
        self.assertNotContains(table, ",Abono,")
        opts["basis"] = "activity"
        self.assertContains(self.client.get(path, opts), "Neto acreditado,10.00")

    def test_net(self):
        ob = self.credit()
        a, op = self.adjustment(ob)
        self.post(op)
        self.assertEqual(ar.reconcile_pending_adjustments()["executed"], 1)
        self.w.refresh_from_db()
        self.client.force_login(self.ib)
        page = self.client.get("/associates/", {"period": "7d"})
        clients = self.client.get("/associates/clients/")
        d = page.context["commission_summary"]
        v = [
            d["generated"],
            d["credited"],
            d["reversed"],
            self.w.available_balance,
            clients.context["client_rows"][0]["commission_total"],
        ]
        self.assertEqual(v, [M("12.5"), M("12.5"), M("2.5"), 10, M("12.5")])

        self.assertEqual(clients.context["client_rows"][0]["attribution"].credit_net, 10)
        self.assertEqual(page.context["period_summary"]["net"], 10)
        file = self.client.get("/associates/statement/", {"format": "csv", "period": "all"})
        self.assertContains(file, "Neto acreditado,10.00")
        self.assertContains(file, "-2.50")
        shift(ob, created_at=ago(14), credited_at=ago(10))
        table = self.client.get("/associates/statement/", {"format": "csv", "period": "7d"})
        self.assertContains(table, "Neto acreditado,-2.50")
        self.assertNotContains(table, ",Abono,")
        self.assertNotContains(table, ",Generación,")
        self.assertTrue(
            self.client.get("/associates/statement/", {"format": "pdf", "period": "7d"}).content.startswith(
                b"%PDF-"
            )
        )
