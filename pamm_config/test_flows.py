"""Offline end-to-end holder instructions with signed synthetic Libro A statements."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone
from simulator.tests.factories import make_user
from simulator.tests.test_owner_finance import signed
from . import flows, settlement
from .models import FlowRequest, FlowPolicy, FlowReceipt, Distribution, MemberReceipt
from .test_control import Keys, fixture
from .test_fees import Signed as _Base
from .test_fees import lot, register, policy
from .test_real_books import setup_pair


class Harness(Keys):
    setUp, tearDown, draw, ending = _Base.setUp, _Base.tearDown, _Base.draw, _Base.ending

    def seed(self, rule=None, member=1, pair=False):
        self.member = member
        self.rows = [lot("A",100000,member=member,rate=rule["rate"] if rule else 2000)]
        if pair:
            self.rows.append(lot("B",100000,member=member+1))
        register(self.plan,self.rows,rule=rule)
        self.post(self.draw(0,self.rows,0,0,0))

    def reserve(self, ref="exit", bps=5000, member=None, at=None):
        at = at or self.plan.first_cut+timedelta(hours=1)
        with patch("django.utils.timezone.now",return_value=at):
            return flows.request_exit(self.plan,member=member or self.member,lot="A",
                                      reference=ref,evidence="auth-"+ref,bps=bps)

    def cut(self,gain=0,fee=0,hold=False):
        doc=self.draw(1,self.ending(),gain,fee,fee*3//4)
        if hold:
            doc.update(held=doc["closing"],available=0)
        self.post(doc)
        return doc

    def exit_doc(self, amount=50000, ref="exit", n=2, fees=0):
        rows=self.ending()
        when=(self.plan.first_cut+timedelta(days=n-1)).isoformat()
        bridge=[dict(kind="withdraw",lot="A",ref=ref,amount=-amount,at=when)]
        if fees:
            bridge.append(dict(kind="fees",lot="",ref="fees",amount=-fees,at=when))
        a=rows[0]
        left=a["capital"]-amount
        if left:
            a.update(peak=(a["peak"]*left+a["capital"]//2)//a["capital"],capital=left)
        else:
            rows.pop(0)
        d=self.draw(n,rows,0,0,0,bridge)
        if not rows:
            d.update(orders=[],idle_reason="Último rescate del fondo.")
        return d


class SignedFlows(Harness, TestCase):
    def test_losing_partial_retry(self):
        self.seed()
        r=self.reserve()
        self.assertEqual(self.reserve(),r)
        self.cut(-20000)
        d=self.exit_doc(40000)
        self.assertTrue(self.post(d))
        self.assertFalse(self.post(d))
        self.assertEqual(self.ending()[0]["peak"],50000)
        self.assertEqual(FlowReceipt.objects.get(request=r).body["after"],40000)
        self.assertEqual(flows.active().count(),0)

    def test_request_cancel_repeat_scope_and_expiry(self):
        self.seed()
        r=self.reserve()
        for args in [dict(member=9),dict(bps=10001),dict(bps=1),dict(ref="other")]:
            with self.assertRaises(ValueError):
                self.reserve(**args)
        kw=dict(reference=r.reference,member=1,action="cancel",evidence="cancel1")
        with self.assertRaises(ValueError):
            flows.event(self.plan,**kw)
        with patch("django.utils.timezone.now",return_value=r.due-timedelta(minutes=30)):
            self.assertEqual(flows.event(self.plan,**kw),flows.event(self.plan,**kw))
        self.cut()
        with self.assertRaisesRegex(ValueError,"vigente"):
            self.post(self.exit_doc())
        self.assertEqual(FlowReceipt.objects.count(),1)

    def test_cutoff_and_open_deferral(self):
        self.seed()
        r=self.reserve(at=self.plan.first_cut+timedelta(days=1,seconds=1))
        self.assertEqual(r.due,self.plan.first_cut+timedelta(days=2))
        self.cut()
        with self.assertRaisesRegex(ValueError,"corte"):
            self.post(self.exit_doc())
        d=self.draw(2,self.ending(),0,0,0)
        d["orders"][0]["units"]="0.02"
        with self.assertRaises(ValueError):
            self.post(d)
        kwargs=dict(at=r.due,exposure_open=True,available=0,held=0,pending_members=[],reference="cut-3")
        self.assertEqual(flows.review_cut(self.plan,**kwargs),{"exit":"open"})
        self.assertEqual(flows.review_cut(self.plan,**kwargs),{"exit":"open"})
        self.assertEqual(r.events.count(),1)
        self.assertTrue(flows.active().filter(pk=r.pk).exists())
        self.assertFalse(FlowReceipt.objects.filter(request=r).exists())

    def test_held_release_link_and_atomic_retry(self):
        self.seed()
        r=self.reserve()
        prev=self.cut(hold=True)
        d=self.exit_doc()
        with self.assertRaisesRegex(ValueError,"Efectivo"):
            self.post(d)
        d["cash_release"]=dict(ref="free-1",source="other",amount=50000,at=prev["cutoff"])
        with self.assertRaisesRegex(ValueError,"liberación"):
            self.post(d)
        d["cash_release"]["source"]=settlement.fingerprint(prev)
        with patch.object(MemberReceipt.objects,"create",side_effect=RuntimeError),self.assertRaises(RuntimeError):
            self.post(d)
        self.assertFalse(FlowReceipt.objects.filter(request=r).exists())
        self.assertTrue(self.post(d))
        self.assertEqual(FlowReceipt.objects.get(request=r).body["amount"],50000)

    def test_simultaneous_entry_does_not_fund_exit(self):
        self.seed()
        self.reserve()
        self.cut(hold=True)
        d=self.exit_doc()
        c=lot("C",50000,member=3)
        register(self.plan,[c])
        d["distribution"]["opening"].append(c)
        d["distribution"]["bridge"].append(dict(kind="deposit",lot="C",ref="pay-in",
                                               amount=50000,at=d["distribution"]["bridge"][0]["at"]))
        d.update(opening=100000,closing=100000,available=100000)
        with self.assertRaisesRegex(ValueError,"Efectivo"):
            self.post(d)

    def test_authorized_deposit_and_exit(self):
        self.seed()
        self.reserve()
        self.cut()
        d=self.exit_doc()
        c=lot("C",50000,member=3)
        register(self.plan,[c])
        d["distribution"]["opening"].append(c)
        d["distribution"]["bridge"].append(dict(kind="deposit",lot="C",ref="cash-in",
                                               amount=50000,at=d["distribution"]["bridge"][0]["at"]))
        d.update(opening=100000,closing=100000,available=100000)
        self.assertTrue(self.post(d))
        self.assertEqual([v["capital"] for v in self.ending()],[50000,50000])
        self.assertEqual(FlowReceipt.objects.count(),3)
        self.assertTrue(self.post(dict(d,receipt="fix",reason="Revisión del extracto",
                                       supersedes=settlement.fingerprint(d))))
        self.assertEqual(FlowReceipt.objects.count(),3)

    def test_correction_cannot_remove_previous_liquidity(self):
        self.seed()
        self.reserve()
        prev=self.cut()
        self.post(self.exit_doc())
        changed=dict(prev,available=0,held=100000,receipt="fix",reason="Cambio de efectivo",
                     supersedes=settlement.fingerprint(prev))
        with self.assertRaisesRegex(ValueError,"continuidad"):
            self.post(changed)

    def test_total_free_must_cover_both_investors(self):
        self.seed(pair=True)
        self.reserve()
        with patch("django.utils.timezone.now",return_value=self.plan.first_cut+timedelta(hours=1)):
            flows.request_exit(self.plan,member=2,lot="B",reference="outB",evidence="okB",bps=5000)
        d=self.draw(1,self.ending(),0,0,0)
        d.update(available=75000,held=125000)
        self.post(d)
        out=self.exit_doc()
        out["distribution"]["bridge"].append(dict(kind="withdraw",lot="B",ref="outB",
                                                  at=d["cutoff"],amount=-50000))
        out["distribution"]["opening"][1].update(peak=50000,capital=50000)
        out.update(opening=100000,closing=100000,available=100000)
        with self.assertRaisesRegex(ValueError,"Efectivo"):
            self.post(out)
        self.assertEqual(flows.active().count(),2)

    def test_wait_then_reprice(self):
        self.seed()
        r=self.reserve()
        self.cut(hold=True)
        self.assertEqual(flows.review_cut(self.plan,at=r.due,exposure_open=False,available=0,
                                        held=100000,pending_members=[],reference="cut2"),{"exit":"cash"})
        self.post(self.draw(2,self.ending(),-20000,0,0))
        self.post(self.exit_doc(40000,n=3))
        self.assertEqual(FlowReceipt.objects.get(request=r).body["amount"],40000)
        self.assertEqual(r.events.get().kind,"cash")

    def test_mismatch_approval_and_lot(self):
        self.seed(pair=True)
        self.reserve()
        self.cut()
        with self.assertRaisesRegex(ValueError,"solicitud"):
            self.post(self.exit_doc(40000))
        with self.assertRaisesRegex(ValueError,"solicitud"):
            self.post(self.exit_doc(ref="unknown"))
        d=self.exit_doc()
        d["distribution"]["opening"][0].update(capital=100000,peak=100000)
        d["distribution"]["opening"][1].update(capital=50000,peak=50000)
        d["distribution"]["bridge"][0].update(lot="B")
        with self.assertRaisesRegex(ValueError,"solicitud"):
            self.post(d)

    def test_full_exit_and_other_member(self):
        self.seed(pair=True)
        r=self.reserve(bps=10000)
        self.cut()
        self.post(self.exit_doc(100000))
        self.assertEqual(FlowReceipt.objects.get(request=r).body["after"],0)
        self.assertEqual(self.ending()[0]["member"],2)
        with self.assertRaisesRegex(ValueError,"participaciones"):
            self.reserve(ref="second")

    def test_last_exit_and_private_receipt(self):
        u=make_user()
        self.seed(member=u.pk)
        r=self.reserve(bps=10000)
        self.cut(10000,2000)
        self.post(self.exit_doc(108000,fees=2000))
        t=FlowReceipt.objects.get(request=r)
        self.assertEqual((t.body["amount"],t.body["after"],t.body["prior_fee"]),(108000,0,2000))
        self.assertEqual(self.ending(),[])
        url=reverse("simulator:pamm_receipts")
        signed(self.client,u)
        self.assertContains(self.client.get(url),"Movimiento 1,080.00 USD")
        other=Client()
        signed(other,make_user())
        self.assertNotContains(other.get(url,{"member":u.pk}),"Movimiento 1,080.00 USD")

    def deferred(self,rule,blocked):
        self.seed(rule)
        self.reserve()
        self.cut(10000)
        d=self.exit_doc(55000)
        if blocked:
            with self.assertRaisesRegex(ValueError,"comisión pendiente"):
                self.post(d)
        else:
            self.assertTrue(self.post(d))

    def test_zero(self):
        self.deferred(policy(rate=0,every=3),False)

    def test_exempt(self):
        self.deferred(policy(own=1,every=3),False)

    def test_taxable(self):
        self.deferred(policy(every=3),True)


@skipUnless(connection.vendor=="postgresql","PostgreSQL row locking")
class Concurrent(Harness,TransactionTestCase):
    def test_one_reservation(self):
        self.seed()
        gate=Barrier(2)
        def submit(key):
            try:
                gate.wait(timeout=10)
                flows.request_exit(self.plan,member=1,lot="A",bps=10000,reference=key,evidence="ok-"+key)
                return True
            except ValueError:
                return False
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(submit,["one","two"])),1)
        self.assertEqual(flows.active().count(),1)


@override_settings(TOTP_STAFF_REQUIRED=True, STAFF_ACCESS_ENFORCED=True)
class Center(TestCase):
    def setUp(self):
        setup_pair(self)
        self.url=reverse("admin:pamm_flows")
        self.plan=fixture()
        self.payload=dict(action="simulate",kind="withdraw",capital=10000,fee=0,free=5000,share=50,
                          deposit=1000,reason="flat")

    def test_read_only_and_scope(self):
        self.assertContains(self.client.get(reverse("admin:index")),self.url)
        self.assertEqual(Client().get(self.url).status_code,302)
        self.assertEqual(self.second.post(self.url,dict(action="rules")).status_code,403)
        self.assertEqual(self.client.post(self.url,dict(action="transfer")).status_code,403)
        for changes,expected in [({}, "5,000.00"), (dict(free=0),"0.00"),
                                 (dict(reason="open"),"0.00"), (dict(kind="deposit"),"1,000.00")]:
            res=self.second.post(self.url,dict(self.payload,**changes))
            self.assertEqual(res.context["report"]["settled"],expected)
        self.assertEqual(FlowRequest.objects.count(),0)

    def test_owner_only_schedule(self):
        data={"action":"rules","rules-plan":self.plan.pk,"rules-lead_minutes":"15",
              "rules-cancel_minutes":"20","rules-review_hours":"6","rules-confirm":"on"}
        self.assertRedirects(self.client.post(self.url,data),self.url)
        p=FlowPolicy.objects.get()
        t=self.plan.first_cut-timedelta(minutes=10)
        due,until,review=flows.dates(self.plan,t,"withdraw",p)
        self.assertEqual(due,self.plan.first_cut+timedelta(days=1))
        self.assertEqual((due-until,review-due),(timedelta(minutes=20),timedelta(hours=6)))
        self.assertRaises(ValueError,p.delete)
        self.assertEqual(FlowRequest.objects.count(),0)


del _Base
