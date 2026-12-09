from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from simulator.models import OpsAdminProfile, OwnerRoot
from simulator.wallet_ledger import get_or_create_wallet, reconcile_wallet
from . import payments, services, weekly_calendar
from .models import Pool

FRIDAY = datetime(2026, 11, 27, 22, tzinfo=timezone.utc)
WEEK = timedelta(weeks=1)
SECOND = timedelta(seconds=1)


def at(when):
    return patch("django.utils.timezone.now", return_value=when)


class CalendarClockTests(SimpleTestCase):
    def test_new_york_wall_clock_including_gap_and_fold(self):
        deadline = weekly_calendar.utc_cutoff
        self.assertEqual(deadline(date(2026, 3, 6), time(17), "America/New_York").hour, 22)
        self.assertEqual(deadline(date(2026, 3, 13), time(17), "America/New_York").hour, 21)
        self.assertEqual(deadline(date(2026, 11, 1), time(1, 30), "America/New_York").hour, 5)
        spring = deadline(date(2026, 3, 8), time(2, 30), "America/New_York").astimezone(ZoneInfo("America/New_York"))
        self.assertEqual(spring.time(), time(3, 30))


class WeeklyCalendarTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user("titular", is_staff=True)
        OwnerRoot.objects.create(user=cls.owner, established_by="Ensayo local")
        cls.operator = users.create_user("operador", is_staff=True)
        OpsAdminProfile.objects.create(user=cls.operator, assigned_by=cls.owner)
        cls.reviewer = users.create_user("revisor", is_staff=True)
        cls.reviewer.user_permissions.add(Permission.objects.get(content_type__app_label="pamm_wallet",
                                                                 codename="review_pamm_close"))
        master, _ = get_or_create_wallet(users.create_user("master"))
        cls.pool = Pool.objects.create(name="Atlas FX", strategy_key="atlas", master=master, execution_account="calendario")
        cls.a = users.create_user("inversor-a")
        cls.b = users.create_user("inversor-b")
        cls.admin = reverse("local_risk:calendar", args=[cls.pool.pk])
        cls.mine = reverse("inversion", args=[cls.pool.pk])
        cls.ops = reverse("ops", args=[cls.pool.pk])
        with at(FRIDAY - timedelta(days=4)):
            for person, amount in ((cls.a, 1000), (cls.b, 3000)):
                wallet, _ = get_or_create_wallet(person)
                cls.pool.members.add(wallet)
                payments.submit(person, "deposit", amount, uuid4())
                services.request_movement(cls.pool.pk, person, 1, "aporte", amount, uuid4())
            services.prepare(cls.pool.pk, cls.operator, 1, 0, 0)
            services.approve(cls.pool.pk, cls.reviewer, 1)

    def post(self, user, url, data, status=302):
        self.client.force_login(user)
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, status, response.content[:300])
        return response

    def configure(self):
        with at(FRIDAY - timedelta(days=2)):
            self.post(self.owner, self.admin, {"weekday": 4, "local_time": "17:00", "zone_name": "America/New_York",
                                                "previous": 0})

    def apply(self, investor, key):
        data = {"action": "request", "kind": "rescate", "period": 2, "value": 50, "key": str(key)}
        self.post(investor, self.mine, data)
        return self.pool.movements.get(key=key)

    def assert_wallets(self, a, b):
        for user, expected in ((self.a, a), (self.b, b)):
            ledger = reconcile_wallet(user.wallet.pk)
            self.assertTrue(ledger["ok"])
            self.assertEqual(ledger["stored"], expected)

    def test_payments_on_opposite_sides_of_cutoff(self):
        self.configure()
        key_a = uuid4()
        prepare = {"action": "prepare", "period": 2, "gross": 4000, "free_cash": 4000}
        with at(FRIDAY - SECOND):
            first = self.apply(self.a, key_a)
            self.assertEqual((first.period, first.cutoff_at, first.accepted_at), (2, FRIDAY, FRIDAY - SECOND))
            self.post(self.operator, self.ops, prepare, 400)
        with at(FRIDAY):
            self.post(self.operator, self.ops, prepare)
        with at(FRIDAY + SECOND):
            self.client.force_login(self.b)
            form = self.client.get(self.mine)
            self.assertContains(form, 'value="rescate"')
            self.assertEqual(form.context["receiving"], 3)
            second = self.apply(self.b, uuid4())
            self.assertEqual((second.period, second.cutoff_at, second.accepted_at), (3, FRIDAY + WEEK, FRIDAY + SECOND))
            self.assertEqual(self.apply(self.a, key_a).pk, first.pk)
            self.post(self.a, self.mine, {"action": "cancel", "movement": first.pk}, 400)
            self.assert_wallets(0, 0)
            sign = {"action": "approve", "period": 2}
            self.post(self.operator, self.ops, sign, 403)
            self.post(self.reviewer, self.ops, sign)
            self.post(self.reviewer, self.ops, sign)
            self.assert_wallets(500, 0)
            second.refresh_from_db()
            self.assertFalse(second.settled)
            self.assertIsNone(second.entry_id)
        with at(FRIDAY + WEEK):
            self.post(self.operator, self.ops, {**prepare, "period": 3, "gross": 3500, "free_cash": 3500})
            self.post(self.reviewer, self.ops, {"action": "approve", "period": 3})
            self.post(self.reviewer, self.ops, {"action": "approve", "period": 3})
            self.assert_wallets(500, 1500)
            for move, who, amount in ((first, self.a, 500), (second, self.b, 1500)):
                move.refresh_from_db()
                self.assertTrue(move.settled)
                self.assertEqual(move.entry.amount, amount)
                self.assertEqual(who.wallet.transactions.filter(note=move.entry.note).count(), 1)
                period = self.pool.periods.get(number=move.period)
                self.assertEqual((period.prepared_by, period.approved_by), (self.operator, self.reviewer))
                self.client.force_login(who)
                panel = self.client.get(self.mine)
                self.assertEqual(panel.context["value"], amount)
                self.assertContains(panel, "Liquidada")
            self.pool.refresh_from_db()
            self.assertEqual((self.pool.next_period, self.pool.equity), (4, 2000))

    def test_exact_deadline_late_signatures_and_new_configuration(self):
        self.configure()
        with at(FRIDAY):
            item = self.apply(self.a, uuid4())
            self.assertEqual((item.period, item.cutoff_at), (3, FRIDAY + WEEK))
            version = self.pool.weekly_calendars.get()
            new = {"weekday": 0, "local_time": "09:30", "zone_name": "Europe/Madrid", "previous": version.pk}
            self.post(self.owner, self.admin, new)
            self.post(self.owner, self.admin, new, 400)
            self.assertEqual(self.pool.weekly_calendars.latest("pk").from_period, 4)
            self.post(self.a, self.mine, {"action": "cancel", "movement": item.pk})
            item.refresh_from_db()
            self.assertTrue(item.cancelled)
        rules = weekly_calendar.rules_for(self.pool)
        self.assertEqual(weekly_calendar.cutoff(rules, 3), FRIDAY + WEEK)
        new_cut = datetime(2026, 12, 7, 8, 30, tzinfo=timezone.utc)
        self.assertEqual(weekly_calendar.cutoff(rules, 4), new_cut)
        with at(new_cut):
            late = self.apply(self.b, uuid4())
            self.assertEqual((late.period, late.cutoff_at), (5, new_cut + WEEK))

    def test_calendar_activation_preserves_a_prepared_manual_period(self):
        with at(FRIDAY - timedelta(days=3)):
            first = self.apply(self.a, uuid4())
            self.assertIsNone(first.cutoff_at)
            services.prepare(self.pool.pk, self.operator, 2, 4000, 4000)
        self.configure()
        with at(FRIDAY - SECOND):
            version = self.pool.weekly_calendars.get()
            self.assertEqual(version.from_period, 3)
            queued = self.apply(self.b, uuid4())
            self.assertEqual((queued.period, queued.cutoff_at), (3, FRIDAY))
            services.approve(self.pool.pk, self.reviewer, 2)
            self.assert_wallets(500, 0)
            self.post(self.b, self.mine, {"action": "cancel", "movement": queued.pk})
            queued.refresh_from_db()
            self.assertTrue(queued.cancelled)
            self.assert_wallets(500, 0)

    def test_only_admin_can_edit_and_invalid_calendars_are_rejected(self):
        data = {"weekday": 4, "local_time": "17:00", "zone_name": "America/New_York", "previous": 0}
        for who in (self.a, self.operator, self.reviewer):
            response = self.post(who, self.admin, data)
            self.assertIn("/login/", response.url)
        for invalid in ({"zone_name": "Zona/inventada"}, {"weekday": 7}, {"local_time": "25:00"}):
            self.post(self.owner, self.admin, {**data, **invalid}, 400)
        self.assertFalse(self.pool.weekly_calendars.exists())
