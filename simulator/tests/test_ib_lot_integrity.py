"""Lot pricing, prospective changes and reconciliation, using disposable accounts only."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.contrib import admin
from django.core.cache import cache
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase, RequestFactory
from django.urls import reverse
from django.utils import timezone

from simulator.ib_admin_ops import change_commission_rate, InvalidCommissionRate
from simulator.ib_commission import generate_per_lot_obligation, resolve_applicable_rule
from simulator.ib_commission_triggers import sweep_per_lot
from simulator.ib_network import link_sub_ib
from simulator.models import (
    IBCommissionRule as Rule, IBCommissionObligation as Ob, IBNetworkPercentagePlan,
    LotExecutionEvent as Event, ReferralAttribution, TreasuryOperationRequest, WalletTransaction,
)
from simulator.tasks import sweep_ib_commission_triggers_task as cycle
from simulator.tests.factories import make_user, make_account
from .staff_session import staff_session
from simulator.tests.test_ib_commission_engine_01 import (
    _make_referral, _make_attribution, _make_rule, _make_lot_event,
)


def payload(amount="7.25", ref=None, start=None, end=None):
    data = {"rule_type": "PER_LOT", "fixed_amount": amount, "enabled": "on"}
    if ref:
        data["referral"] = ref.pk
    for name, value in [("effective_from", start), ("effective_until", end)]:
        if value:
            when = timezone.localtime(value)
            data[name + "_0"] = when.strftime("%Y-%m-%d")
            data[name + "_1"] = when.strftime("%H:%M:%S")
    return data


class LotCases(TestCase):
    def setUp(self):
        cache.delete("ib:direct:sweep:after:v1")
        self.ref = _make_referral()
        self.trader = make_user()
        _make_attribution(self.trader, self.ref)
        self.acc = make_account(user=self.trader, account_type="STANDARD")
        self.actor = make_user(is_staff=True, is_superuser=True)
        self.request = SimpleNamespace(user=self.actor)
        staff_session(self.client, self.actor)
        self.add = reverse("admin:simulator_ibcommissionrule_add")
        self.quick = reverse("admin:ib_referral_change_rate", args=[self.ref.pk])
        self.tomorrow = (timezone.now()+timedelta(days=1)).replace(microsecond=0)

    def tearDown(self):
        self.assertFalse(TreasuryOperationRequest.objects.exists())
        self.assertFalse(WalletTransaction.objects.exists())

    def event(self, **opts):
        return _make_lot_event(self.acc, qty="1", **opts)

    def test_no_duplicate_global_or_overlapping_individual(self):
        for owner in (None, self.ref):
            self.assertEqual(self.client.post(self.add, payload(ref=owner)).status_code, 302)
            for data in (payload(ref=owner), payload(ref=owner, end=self.tomorrow)):
                response = self.client.post(self.add, data)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context['adminform'].form.errors)
        self.assertEqual(Rule.objects.count(), 2)

    def test_adjacent_scopes_and_scheduled_rule(self):
        for start, end in [(None,self.tomorrow),(self.tomorrow,None)]:
            self.assertEqual(self.client.post(self.add, payload(ref=self.ref, start=start, end=end)).status_code,302)
        self.assertEqual(resolve_applicable_rule(self.ref,"PER_LOT",self.tomorrow).effective_from,self.tomorrow)

    def test_cannot_create_backdated_version(self):
        self.assertContains(self.client.post(self.add,payload(start=timezone.now()-timedelta(days=1))),"retroactiva")
        self.assertFalse(Rule.objects.exists())

    def test_delayed_event_keeps_prior_terms(self):
        _make_rule(fixed_amount=Decimal("5"))
        ev = self.event()
        self.assertEqual(self.client.post(self.add,payload(ref=self.ref)).status_code,302)
        self.assertEqual(generate_per_lot_obligation(ev).calculated_amount,Decimal("5"))
        self.assertEqual(generate_per_lot_obligation(self.event()).calculated_amount,Decimal("7.25"))

    def test_cannot_rewrite_prior_dates_actor_or_delete(self):
        rule = _make_rule()
        url = reverse("admin:simulator_ibcommissionrule_change",args=[rule.pk])
        fields = self.client.get(url).context["adminform"].form.fields
        for field in ("created_by","effective_from","fixed_amount","enabled"):
            self.assertNotIn(field,fields)
        old = rule.effective_from
        response = self.client.post(url,dict(payload(end=old-timedelta(days=1)),created_by=self.actor.pk))
        self.assertEqual(response.status_code,200)
        rule.refresh_from_db()
        self.assertIsNone(rule.effective_until)
        self.assertIsNone(rule.created_by_id)
        self.assertFalse(admin.site._registry[Rule].has_delete_permission(self.request,rule))

    def test_nonfinite_overflow_and_subcent_values_rejected(self):
        old = _make_rule(referral=self.ref)
        for raw in ("NaN","sNaN","Infinity","0.004","5.999","1E1000","10000000000","0","-1"):
            with self.assertRaises(InvalidCommissionRate):
                change_commission_rate(self.ref,raw,request=self.request)
        self.assertEqual(Rule.objects.count(),1)
        old.refresh_from_db()
        self.assertIsNone(old.effective_until)
        self.assertEqual(self.client.post(self.quick,{"new_fixed_amount":"0.004"}).status_code,200)
        self.assertEqual(Rule.objects.count(),1)

    def test_replaces_current_only_until_future_start(self):
        future = _make_rule(referral=self.ref,effective_from=self.tomorrow)
        self.assertContains(self.client.get(self.quick),"programada")
        new = change_commission_rate(self.ref,"8.25",request=self.request)
        self.assertEqual(new.effective_until,self.tomorrow)
        self.assertEqual(resolve_applicable_rule(self.ref,"PER_LOT",self.tomorrow).pk,future.pk)
        self.assertEqual(resolve_applicable_rule(self.ref,"PER_LOT").pk,new.pk)

    def test_earlier_end_respected_and_original_version_preserved(self):
        end = self.tomorrow-timedelta(hours=2)
        original = _make_rule(referral=self.ref,effective_until=end)
        future = _make_rule(referral=self.ref,effective_from=self.tomorrow)
        new = change_commission_rate(self.ref,"7",request=self.request)
        original.refresh_from_db()
        self.assertEqual(original.effective_until,new.effective_from)
        self.assertEqual(new.effective_until,end)
        self.assertIsNone(resolve_applicable_rule(self.ref,"PER_LOT",end))
        self.assertEqual(resolve_applicable_rule(self.ref,"PER_LOT",self.tomorrow),future)

    def test_reason_and_actor_are_saved(self):
        response = self.client.post(self.quick, {"expected": "", "new_fixed_amount": "8.20",
                                                "reason": "Nueva tarifa acordada"})
        self.assertEqual(response.status_code, 302)
        row = Rule.objects.get()
        self.assertEqual(row.created_by, self.actor)
        self.assertIn("Nueva tarifa acordada", row.notes)

    def test_window_may_end_in_future_but_cannot_be_reopened_after_expiry(self):
        rule = _make_rule()
        url = reverse("admin:simulator_ibcommissionrule_change", args=[rule.pk])
        self.assertEqual(self.client.post(url, payload(end=self.tomorrow)).status_code, 302)
        rule.refresh_from_db()
        self.assertEqual(rule.effective_until, self.tomorrow)
        with patch("simulator.ib_lot_rates.timezone.now", return_value=self.tomorrow+timedelta(days=1)):
            self.assertEqual(self.client.post(url, {"notes": "test"}).status_code, 200)
        rule.refresh_from_db()
        self.assertEqual(rule.effective_until, self.tomorrow)

    def test_stale_quick_form_blocked(self):
        _make_rule(referral=self.ref)
        self.assertEqual(self.client.post(self.quick,{"expected":"","new_fixed_amount":"7.00"}).status_code,200)
        self.assertEqual(Rule.objects.count(),1)

    def test_recovery_prospective_only(self):
        now = timezone.now()
        first = now - timedelta(hours=3)
        _make_rule(effective_from=first)
        ReferralAttribution.objects.filter(referral=self.ref).update(attributed_at=first)
        self.event(created_at=now-timedelta(hours=2))
        delayed = self.event(created_at=now-timedelta(minutes=31))
        with self.settings(IB_LOT_RECOVERY_FROM=(now-timedelta(hours=1)).isoformat()):
            self.assertEqual(cycle.run()["per_lot"]["generated"],1)
            self.assertEqual(cycle.run()["per_lot"]["generated"],0)
        self.assertEqual(Ob.objects.get().source_event_id,delayed.pk)

    def test_invalid_activation_does_not_expand_history(self):
        first = timezone.now()-timedelta(hours=3)
        _make_rule(effective_from=first)
        ReferralAttribution.objects.filter(referral=self.ref).update(attributed_at=first)
        self.event(created_at=timezone.now()-timedelta(minutes=31))
        with self.settings(IB_LOT_RECOVERY_FROM="invalid"):
            self.assertEqual(cycle.run()["per_lot"]["generated"],0)

    def test_future_execution_waits_on_both_routes(self):
        _make_rule()
        IBNetworkPercentagePlan.objects.create(effective_from=timezone.now(),created_by=self.actor,reason="test")
        self.event(created_at=self.tomorrow)
        stats = cycle.run()
        self.assertEqual(stats["network"]["scanned"],0)
        self.assertFalse(Ob.objects.exists())

    def test_501_without_network(self):
        _make_rule()
        events = Event.objects.bulk_create([Event(account=self.acc,qty=1,execution_price=1,
            symbol="EUR/USD",side="BUY",merged=False,entry_path=Event.ENTRY_MANUAL_WS) for _ in range(501)])
        n = sum(cycle.run()["per_lot"]["generated"] for _ in range(3))
        self.assertEqual(n,501)
        self.assertEqual(Ob.objects.count(),501)
        self.assertTrue(Ob.objects.filter(source_event_id=events[-1].pk).exists())

    def test_failed_direct_does_not_starve_next(self):
        _make_rule()
        start = timezone.now()
        first, second = self.event(), self.event()
        with patch("simulator.ib_commission_triggers.get_or_create_per_lot",side_effect=RuntimeError("retry")):
            with self.assertLogs("simulator.ib_commission_triggers",level="ERROR"):
                self.assertEqual(sweep_per_lot(start,1)["generated"],0)
        self.assertEqual(sweep_per_lot(start,1)["generated"],1)
        self.assertEqual(Ob.objects.get().source_event_id,second.pk)
        self.assertEqual(sweep_per_lot(start,1)["generated"],1)
        self.assertTrue(Ob.objects.filter(source_event_id=first.pk).exists())

    def test_direct_plus_five_uppers_counted_once(self):
        _make_rule(fixed_amount=Decimal("5"))
        child = self.ref
        for _ in range(5):
            parent = _make_referral()
            link_sub_ib(child,parent,reason="test")
            child = parent
        IBNetworkPercentagePlan.objects.create(effective_from=timezone.now(),created_by=self.actor,reason="test")
        self.event()
        first, second = cycle.run(), cycle.run()
        self.assertEqual((first["per_lot"]["generated"],first["network"]["generated"]),(1,5))
        self.assertEqual((second["per_lot"]["generated"],second["network"]["generated"]),(0,0))
        self.assertEqual(Ob.objects.count(),6)
        self.assertEqual(sum(ob.calculated_amount for ob in Ob.objects.all()),Decimal("10"))

    def test_preexisting_direct_not_recounted(self):
        _make_rule()
        link_sub_ib(self.ref,_make_referral(),reason="test")
        IBNetworkPercentagePlan.objects.create(effective_from=timezone.now(),created_by=self.actor,reason="test")
        generate_per_lot_obligation(self.event())
        stats = cycle.run()
        self.assertEqual((stats["per_lot"]["generated"],stats["network"]["generated"]),(0,1))


@skipUnless(connection.vendor=="postgresql","PostgreSQL row locks")
class LotRaceTests(TransactionTestCase):
    def race(self, fn):
        barrier = Barrier(2)
        def worker():
            try:
                barrier.wait(timeout=10)
                return fn()
            finally:
                connections.close_all()
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            return [f.result(timeout=20) for f in futures]

    def test_global_empty_scope_race(self):
        actor = make_user(is_staff=True, is_superuser=True)
        def write():
            request = RequestFactory().post("/")
            request.user = actor
            with transaction.atomic():
                ma = admin.site._registry[Rule]
                form = ma.get_form(request)(data=payload())
                if not form.is_valid():
                    return False
                ma.save_model(request, form.save(commit=False), form, False)
                return True
        self.assertEqual(sorted(self.race(write)),[False,True])
        self.assertEqual(Rule.objects.count(),1)

    def test_two_sweeps_count_one_insert(self):
        user=make_user()
        _make_attribution(user,_make_referral())
        _make_rule()
        event = _make_lot_event(make_account(user=user,account_type="STANDARD"))
        counts=self.race(lambda:sweep_per_lot(event.created_at)["generated"])
        self.assertEqual(sum(counts),1)
        self.assertEqual(Ob.objects.count(),1)
