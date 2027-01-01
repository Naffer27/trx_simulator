"""Only isolated Django test databases and ephemeral test keys."""
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone
from simulator import partner_pamm
from simulator.models import TradingAccount, Wallet, BrokerLedger
from simulator.tests.factories import make_user
from simulator.tests.test_owner_finance import signed
from . import allocation, distribution, settlement, real_accounting
from .distribution_views import example
from .models import Distribution, ExecutionClaim, MemberReceipt, RealPammClose
from .test_control import Keys, fixture, positive, register
from .test_real_books import setup_pair


class Amounts(SimpleTestCase):
    def test_examples_and_segment_order(self):
        for name, expected in (("gain", [4800,3200]), ("loss", [-6000,-4000]),
                               ("cost", [5880,3920]), ("join", [8000,2000]), ("cents", [1,1,1])):
            doc = example(name)
            body, groups, refs = allocation.calculate(doc, 1)
            self.assertEqual([x[0]["net"] for x in groups.values()], expected)
            self.assertEqual(body["gross"], sum(expected) + body["fee"])
            self.assertEqual(sum(r["capital"] for r in body["ending"]), doc["closing"]-body["fee"])
            self.assertEqual(len(refs), len(set(refs)))
            doc["distribution"]["opening"].reverse()
            self.assertEqual(allocation.calculate(doc,1)[1], groups)
            for lots in groups.values():
                for lot in lots:
                    self.assertEqual(sum(p["gross"] for p in lot["parts"]),lot["gross"])

    def test_losses_and_remainders(self):
        doc = example("cents")
        for change in (-1, -2, -3, 1, 2, 3):
            doc.update(gross_cents=change, net_cents=change, closing=30000+change)
            for i,order in enumerate(doc["orders"]):
                order["cash"] = (1 if change > 0 else -1) if i%2 and i//2 < abs(change) else 0
            report, members, _ = allocation.calculate(doc,1)
            self.assertEqual(sum(x["capital"] for x in report["ending"]),30000+change)
            for x in report["ending"]:
                row = members[x["member"]][0]
                self.assertEqual(sum(v["gross"] for v in row["parts"]),x["capital"]-10000)

    def test_missing_mark_wrong_source_and_out_of_period(self):
        for field,value in [("marks", {}), ("marks", {"GOLD":500}), ("at","2020-01-01T00:00:00Z")]:
            doc = example("join")
            doc["distribution"]["joins"][0][field] = value
            with self.assertRaises(ValueError):
                allocation.calculate(doc,1)

    def test_many_rational_weights(self):
        import random
        rng=random.Random(48)
        for _ in range(4000):
            weights={i:rng.randint(1,100000) for i in range(rng.randint(1,15))}
            value=rng.randrange(10000000)
            parts=allocation.split(value,weights)
            total=sum(weights.values())
            self.assertEqual(sum(parts.values()),value)
            self.assertTrue(all(abs(v*total-value*weights[k]) < total for k,v in parts.items()))


class Settlement(Keys,TestCase):
    def setUp(self):
        with patch("pamm_config.test_control.fixture",lambda:fixture(
                first_cut=timezone.now()-timedelta(days=1,minutes=10))):
            self.prepare()

    def tearDown(self):
        self.assertFalse(settlement._TRUST)
        self.assertFalse(any(model.objects.exists() for model in (Wallet,TradingAccount,BrokerLedger)))

    def next_day(self, *, repeat=False):
        doc=positive(self.plan)
        doc.update(period=3, cutoff=(self.plan.first_cut+timedelta(days=1)).isoformat(),
                   opening=108000, closing=118000, available=118000)
        for r in doc["orders"]:
            r.update(at=doc["cutoff"])
            if not repeat:
                r.update(id="n"+r["id"],ref="n"+r["ref"])
        book=doc["distribution"]
        book["opening"]=deepcopy(Distribution.objects.get().body["ending"])
        book["bridge"]=[dict(ref="fee-2",kind="fees",lot="",amount=-2000,at=self.doc["cutoff"])]
        return doc

    def test_real_requires_proof_and_unique_references_across_days(self):
        self.assertTrue(self.post(self.doc))
        self.assertFalse(self.post(self.doc))
        self.assertFalse(real_accounting.read_snapshot()["complete"])
        for field in ("ref","id"):
            doc=self.next_day()
            doc["orders"][0][field]=self.doc["orders"][0][field]
            with self.assertRaisesRegex(ValueError,"ya liquidada"):
                self.post(doc)
        self.assertEqual(Distribution.objects.count(),1)
        self.assertEqual(ExecutionClaim.objects.count(),6)
        self.assertTrue(self.post(self.next_day()))
        self.assertEqual(partner_pamm.real_summary()["periods"][-1]["broker"],"$10.00")

    def test_two_cuts_with_unexplained_cash_gap_are_not_reported(self):
        self.post(self.doc)
        doc=self.next_day()
        doc.update(opening=100000,closing=110000,available=110000)
        doc["distribution"]["bridge"]=[]
        with self.assertRaises(ValueError):
            self.post(doc)
        self.assertEqual(partner_pamm.real_summary()["state"],"gap")

    def test_cash_bridge_and_contract_frozen(self):
        self.post(self.doc)
        for change in ("missing","peak","manager","member","reference"):
            doc=self.next_day()
            book=doc["distribution"]
            if change=="missing":
                book["bridge"]=[]
            elif change=="reference":
                book["bridge"][0]["ref"]=""
            else:
                book["opening"][0][change]+=1
            with self.assertRaises(ValueError):
                self.post(doc)
        self.assertEqual(RealPammClose.objects.count(),1)

    def test_deposit_redemption_and_scheduled_fees(self):
        self.post(self.doc)
        doc=self.next_day()
        book=doc["distribution"]
        book["bridge"] += [dict(kind="withdraw", amount=-10800, at=self.doc["cutoff"], lot="first", ref="out"),
                           dict(kind="deposit", amount=10800, at=self.doc["cutoff"], lot="third", ref="in")]
        book["opening"][0].update(capital=54000,peak=54000)
        book["opening"].append(dict(book["opening"][0],capital=10800,peak=10800,member=3,lot="third"))
        register(self.plan, [book["opening"][-1]])
        # A statement is not a holder instruction. The authorized equivalent is in test_flows.
        with self.assertRaisesRegex(ValueError, "solicitud del titular"):
            self.post(doc)
        self.assertFalse(MemberReceipt.objects.filter(member=3).exists())

    def test_missing_investors_wrong_fees_and_legacy_bypass(self):
        for key in ("distribution","orders"):
            doc=deepcopy(self.doc)
            del doc[key]
            with self.assertRaises(ValueError):
                self.post(doc)
        with self.assertRaises(ValueError):
            self.post(dict(self.doc,manager_cents=1499,broker_cents=501))
        with self.assertRaises(ValueError):
            real_accounting.record_close(fund_id=self.plan.fund)
        self.assertFalse(ExecutionClaim.objects.exists())

    def test_many_lots_one_member_and_partial_fills(self):
        second = self.doc["distribution"]["opening"][1]
        second.update(member=1, lot="second-of-first")
        register(self.plan, [second])
        start,end=self.doc["orders"]
        self.doc["orders"]=[dict(start,units="0.02"),dict(end,cash=5050,cost=25),
                            dict(end,cash=5050,cost=25,ref="zz",id="bb")]
        self.assertTrue(self.post(self.doc))
        self.assertEqual(len(MemberReceipt.objects.get().body),2)

    def test_swap_is_counted_once(self):
        self.doc["orders"][1].update(cash=10200,swap=-100)
        self.assertTrue(self.post(self.doc))
        self.assertEqual(Distribution.objects.get().body["gross"],10000)

    def test_join_uses_only_future_returns(self):
        doc=self.doc
        a,b=doc["orders"]
        a.update(at=(self.plan.first_cut-timedelta(hours=2)).isoformat(),cost=0)
        b.update(cash=10000,cost=0)
        book=example("join")["distribution"]
        book["joins"][0]["at"]=(self.plan.first_cut-timedelta(hours=1)).isoformat()
        register(self.plan, book["opening"]+book["joins"][0]["lots"])
        doc.update(distribution=book,closing=216000,available=216000,fee_cents=0,
                   net_cents=10000,broker_cents=0,manager_cents=0)
        self.assertTrue(self.post(doc))
        self.assertEqual(MemberReceipt.objects.get(member=2).body[0]["net"],2000)

    def test_atomic_when_receipt_fails(self):
        with patch.object(MemberReceipt.objects,"create",side_effect=RuntimeError),self.assertRaises(RuntimeError):
            self.post(self.doc)
        for m in (MemberReceipt,Distribution,RealPammClose,ExecutionClaim):
            self.assertFalse(m.objects.exists())

    def test_signed_correction_keeps_one_effective_distribution(self):
        self.post(self.doc)
        updated=dict(self.doc,receipt="later",supersedes=settlement.fingerprint(self.doc),reason="Revisión aprobada")
        self.assertTrue(self.post(updated))
        self.assertEqual(distribution.effective().get().proof.version,2)
        self.assertEqual(ExecutionClaim.objects.count(),6)
        self.assertEqual(MemberReceipt.objects.count(),4)


@override_settings(TOTP_STAFF_REQUIRED=True,STAFF_ACCESS_ENFORCED=True)
class Views(Keys,TestCase):
    def setUp(self):
        setup_pair(self)
        self.url=reverse("admin:pamm_distribution")
        self.private=reverse("simulator:pamm_receipts")

    def test_navigation_and_isolation(self):
        self.assertContains(self.client.get(reverse("admin:index")),self.url)
        self.assertContains(self.client.get(reverse("admin:pamm_real_control")),self.url)
        self.assertEqual(self.second.get(self.url).status_code,200)
        for case in ("gain","loss","cost","join","cents"):
            res=self.client.get(self.url,{"case":case})
            self.assertContains(res,"Ensayo conciliado")
            self.assertIn("no-store",res.headers["Cache-Control"])
        self.assertEqual(self.client.post(self.url).status_code,405)
        self.assertEqual(self.client.get(self.url,{"case":"unexpected"}).status_code,404)
        self.assertFalse(RealPammClose.objects.exists())
        self.assertFalse(Distribution.objects.exists())

    def test_private_receipt_and_admin_view(self):
        self.prepare(register_terms=False)
        member=make_user()
        a,b=self.doc["distribution"]["opening"]
        a.update(member=member.pk)
        b.update(member=member.pk+100)
        register(self.plan,[a,b])
        self.post(self.doc)
        self.assertContains(self.client.get(self.url,{"cut":Distribution.objects.get().pk}),"48.00")
        anon=Client()
        self.assertEqual(anon.get(self.private).status_code,302)
        anon.force_login(member)
        self.assertEqual(anon.get(self.private).status_code,403)
        signed(anon,member)
        res=anon.get(self.private,{"member":member.pk+100})
        self.assertContains(res,"48.00")
        self.assertContains(res,"Máximo anterior")
        self.assertContains(res,"20,00 %")
        self.assertNotContains(res,"75,00 %")
        self.assertNotContains(res,"32.00")
        self.assertIn("no-store",res.headers["Cache-Control"])
        self.assertNotContains(self.client.get(self.private),"48.00")
        self.assertNotEqual(anon.get(self.url).status_code,200)
