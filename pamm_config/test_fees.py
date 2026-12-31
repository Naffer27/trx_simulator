"""Synthetic, non-posting trials for the internal performance fee centre."""
from copy import deepcopy
from datetime import timedelta
from random import Random
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings, Client
from django.urls import reverse
from django.utils import timezone

from simulator.models import TradingAccount, BrokerLedger, Wallet
from .fee_contracts import acknowledge
from .fee_fixtures import register
from .models import FeePolicy, FeeDecision, FeeAcceptance, RealPammClose, Distribution, MemberReceipt
from .performance import assess, terms
from .test_control import Keys, fixture, positive
from .test_real_books import setup_pair
from . import settlement, real_accounting
from .fee_center import compare


def policy(**change):
    return terms(**dict(dict(rate=2000, manager=7500, basis="member", mode="share",
                            every=1, mixed="review", own=0), **change))


def lot(key, capital, member=1, **changes):
    return dict(dict(lot=key, capital=capital, peak=capital, member=member, contract="T1",
                     rate=2000, manager=7500), **changes)


class Math(SimpleTestCase):
    def run_case(self, values, index=1, **changes):
        rule = policy(**changes)
        rows = {k: lot(k, 50000, rate=rule["rate"], manager=rule["manager"]) for k in values}
        return assess(rows, values, dict.fromkeys(rows, rule), index)

    def test_invoice_rounds_only_once(self):
        for gain in [4, 6]:
            result = self.run_case(dict(A=50000+gain//2, B=50000+gain//2), manager=5000)
            self.assertEqual(sum(v["fee"] for v in result.values()), 1)
            self.assertEqual(sum(v["trader"] for v in result.values()), 1)

    def test_two_members_manager_rounds_once(self):
        rows = {"A":lot("A",50000,manager=5000),"B":lot("B",50000,2,manager=5000)}
        r = assess(rows,dict(A=50003,B=50003),dict.fromkeys(rows,policy(manager=5000)),1)
        self.assertEqual([sum(v[z] for v in r.values()) for z in ("fee","trader","broker")],[2,1,1])

    def test_exact_direct_and_own(self):
        v=self.run_case(dict(A=150000),rate=5500,manager=5000,mode="direct")["A"]
        self.assertEqual([v[z] for z in ("fee","trader","broker")],[55000,50000,5000])
        self.assertEqual(self.run_case(dict(A=150000),own=1)["A"]["fee"],0)
        self.assertEqual(self.run_case(dict(A=150000),manager=0)["A"]["broker"],20000)
        self.assertEqual(self.run_case(dict(A=150000),manager=10000)["A"]["broker"],0)

    def test_invalid_terms(self):
        for change in [dict(mode="direct",manager=3000),dict(mode=""),dict(basis="auto"),dict(rate=True),
                       dict(manager=-1),dict(mixed="ignore"),dict(every=0),dict(rate=10001)]:
            with self.assertRaises(ValueError):
                policy(**change)

    def test_fuzz_cent_conservation_and_order(self):
        rng=Random(49)
        for _ in range(1400):
            rule=policy(mixed="defer",rate=rng.randrange(10001),manager=rng.randrange(10001),
                        basis=rng.choice(("member","lot")))
            rows={str(i):lot(str(i),rng.randrange(1,100000),1+i%4,rate=rule["rate"],
                             manager=rule["manager"]) for i in range(rng.randrange(1,14))}
            values={k:rng.randrange(110000) for k in rows}
            r=assess(rows,values,dict.fromkeys(rows,rule),1)
            self.assertEqual(r,assess(dict(reversed(list(rows.items()))),values,dict.fromkeys(rows,rule),1))
            self.assertTrue(all(0<=v["fee"]<=values[k] and v["broker"]+v["trader"]==v["fee"]
                                and 0<=v["trader"]<=v["fee"] for k,v in r.items()))
            self.assertLessEqual(sum(v["fee"] for v in r.values()),
                                 max(0,sum(values.values())-sum(v["capital"] for v in rows.values())))


class Signed(Keys, TestCase):
    def setUp(self):
        with patch("pamm_config.test_control.fixture",
                   lambda:fixture(first_cut=timezone.now()-timedelta(days=3,minutes=15))):
            self.prepare(register_terms=False)

    def tearDown(self):
        self.assertFalse(settlement._TRUST)
        self.assertFalse(any(m.objects.exists() for m in (Wallet,TradingAccount,BrokerLedger)))

    def draw(self,n,rows,gain,fee,manager,bridge=None):
        d=positive(self.plan)
        t=self.plan.first_cut+timedelta(days=n)
        start=sum(r['capital'] for r in rows)
        d.update(period=self.plan.first_period+n,opening=start,closing=start+gain,available=start+gain,
                 gross_cents=gain,fee_cents=fee,manager_cents=manager,broker_cents=fee-manager,
                 net_cents=gain-fee,cutoff=t.isoformat(),
                 distribution=dict(opening=deepcopy(rows),bridge=bridge or [],joins=[]))
        for j,o in enumerate(d['orders']):
            o.update(at=(t-timedelta(hours=3-2*j)).isoformat(),id=f'ord{n}-{j}',ref=f'fill{n}-{j}',cash=gain+100 if j else 0)
        return d

    def ending(self):
        return Distribution.objects.order_by('-pk').first().body['ending']

    def test_acceptance_required_and_cannot_reprice(self):
        with self.assertRaisesRegex(ValueError,"aceptación"):
            self.post(self.doc)
        register(self.plan,self.doc["distribution"]["opening"])
        for action in ("rate","manager","member","contract"):
            bad=deepcopy(self.doc)
            row=bad["distribution"]["opening"][0]
            row[action]="T2" if action=="contract" else row[action]+1
            with self.assertRaisesRegex(ValueError,"condiciones aceptadas"):
                self.post(bad)
        self.assertTrue(self.post(self.doc))
        self.assertFalse(self.post(self.doc))
        corrected=dict(deepcopy(self.doc),supersedes=settlement.fingerprint(self.doc),
                       receipt="rev",reason="Cambio de tarifas",fee_cents=3000,manager_cents=2250,
                       broker_cents=750,net_cents=7000)
        for x in corrected["distribution"]["opening"]:
            x["rate"]=3000
        with self.assertRaisesRegex(ValueError,"rectificación"):
            self.post(corrected)
        self.assertEqual(real_accounting.read_snapshot()["closures"][0]["total_fee"],"20.00")
        self.assertEqual(len(compare(Distribution.objects.get())[0]),2)

    def test_loss_recovery(self):
        rows=[lot("a",100000)]
        register(self.plan,rows)
        self.post(self.draw(0,rows,-20000,0,0))
        self.post(self.draw(1,self.ending(),20000,0,0))
        self.post(self.draw(2,self.ending(),10000,2000,1500))
        self.assertEqual(self.ending()[0]['peak'],108000)

    def second(self,basis,fee):
        r=[lot("A",100000),lot("B",80000)]
        register(self.plan,r,rule=policy(basis=basis))
        d=self.draw(0,r[:1],-20000,0,0)
        self.post(d)
        bridge=[dict(kind="deposit",lot="B",ref="D",amount=80000,at=d["cutoff"])]
        self.post(self.draw(1,self.ending()+r[1:],10000,fee,fee*3//4,bridge))
        self.assertEqual(sum(x["capital"] for x in self.ending()),170000-fee)

    def test_investor_recovers_both_deposits(self):
        self.second("member",0)
        self.assertEqual(sum(x["peak"] for x in self.ending()),180000)

    def test_per_lot_only_when_agreed(self):
        self.second("lot",1000)

    def test_fixed_schedule_and_exit(self):
        r=[lot("A",100000)]
        register(self.plan,r,rule=policy(every=2))
        d=self.draw(0,r,10000,0,0)
        self.post(d)
        old=self.ending()
        self.assertEqual(old[0]["peak"],100000)
        bridge=[dict(kind="withdraw",lot="A",ref="out",amount=-55000,at=d["cutoff"])]
        with self.assertRaisesRegex(ValueError,"rescate"):
            self.post(self.draw(1,[lot('A',55000,peak=50000)],0,0,0,bridge))
        self.post(self.draw(1,old,-10000,0,0))
        self.assertEqual(self.ending()[0]["capital"],100000)

    def mixed(self,mode):
        rows=[lot("A",100000),lot("B",90000,2)]
        register(self.plan,rows,rule=policy(mixed=mode))
        d=self.draw(0,rows[:1],-2000,0,0)
        d.update(closing=188000,available=188000)
        d["distribution"]["joins"]=[dict(at=(self.plan.first_cut-timedelta(hours=2)).isoformat(),
            ref='dep',marks={'EURUSD':-9950},lots=rows[1:])]
        return d

    def test_mixed_review(self):
        with self.assertRaisesRegex(ValueError,"Revisión de comisión"):
            self.post(self.mixed("review"))
        self.assertFalse(RealPammClose.objects.exists())

    def test_mixed_defer_preserves_gain(self):
        self.post(self.mixed("defer"))
        entry=MemberReceipt.objects.get(member=2).body[0]
        self.assertEqual((entry["calculation"]["estimate"],entry["fee"],entry["gross"]),(800,0,4000))
        self.post(self.draw(1,self.ending(),10000,1800,1350))
        self.assertEqual(self.ending()[1]["capital"],97200)

    def test_cash_hold_and_unavailable(self):
        register(self.plan,self.doc["distribution"]["opening"])
        with self.assertRaisesRegex(ValueError,"efectivo libre"):
            self.post(dict(self.doc,available=0,held=110000))
        self.assertFalse(RealPammClose.objects.exists())


@override_settings(TOTP_STAFF_REQUIRED=True, STAFF_ACCESS_ENFORCED=True)
class Center(TestCase):
    def setUp(self):
        setup_pair(self)
        self.url=reverse("admin:pamm_fees")
        self.plan=fixture(first_cut=timezone.now()+timedelta(days=2))
        self.form=dict(action="propose",plan=self.plan.pk,reference="T1",basis="member",mode="share",
                       rate="20",manager="75",every=1,mixed="review",own=0,confirm="on",note="Solo ensayo")

    def test_role_and_proposal(self):
        self.assertContains(self.client.get(reverse("admin:index")),self.url)
        self.assertContains(self.client.get(self.url),"Neto del inversor")
        self.assertEqual(self.second.post(self.url,self.form).status_code,403)
        self.assertEqual(Client().get(self.url).status_code,302)
        self.assertRedirects(self.client.post(self.url,self.form),self.url)
        p=FeePolicy.objects.get()
        payload=dict(action="approve",digest=p.digest,confirm="yes")
        self.assertEqual(self.client.post(self.url,payload).status_code,403)
        self.assertRedirects(self.second.post(self.url,payload),self.url)
        self.assertContains(self.second.post(self.url,payload),"Revisa la versión")
        self.assertFalse(FeeAcceptance.objects.exists())
        self.assertFalse(RealPammClose.objects.exists())
        self.assertRaises(ValueError,p.delete)
        self.assertRaises(ValueError,FeePolicy.objects.update,terms={})
        with self.assertRaises(ValueError):
            acknowledge(FeeDecision.objects.get(),lot="L1",member=2,amount=10000,digest="other",
                        evidence="fiction",accepted_at=timezone.now())

    def test_rejection(self):
        self.client.post(self.url,self.form)
        p=FeePolicy.objects.get()
        self.assertRedirects(self.second.post(self.url,dict(action="reject",digest=p.digest,confirm="yes")),self.url)
        with self.assertRaises(ValueError):
            acknowledge(FeeDecision.objects.get(),lot="L1",member=2,amount=10000,digest=p.digest,
                        evidence="fixture",accepted_at=timezone.now())

    def test_compare_only(self):
        data=dict(action="sample",basis="member",mode="share",rate=20,manager=75,every=1,
                  mixed="review",index=1,capital=800,deficit=200,extra=800,result=100)
        self.assertEqual(self.client.post(self.url,data).context["report"]["fee"],"0.00")
        self.assertEqual(self.second.post(self.url,dict(data,basis="lot")).context["report"]["fee"],"10.00")
        self.assertContains(self.client.post(self.url,dict(data,mode="direct")),"supera la comisión total")
        self.assertFalse(FeePolicy.objects.exists())
        self.assertFalse(RealPammClose.objects.exists())
