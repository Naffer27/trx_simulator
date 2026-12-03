"""Pantalla /history/ (Análisis) rediseño A — solo presentación, solo lectura."""
from datetime import datetime, timedelta, timezone as dt_tz
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from simulator import history_summary as hs
from simulator.models import Trade
from simulator.tests.factories import make_account, make_trade, make_user

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=dt_tz.utc)


def _t(pl, mins=10, offset=0):
    o = T0 + timedelta(minutes=offset)
    return SimpleNamespace(profit_loss=None if pl is None else Decimal(str(pl)),
                           opened_at=o, closed_at=o + timedelta(minutes=mins))


class DurationLabelTests(SimpleTestCase):
    def test_formats(self):
        f = hs.duration_label
        self.assertEqual(f(T0, T0 + timedelta(minutes=5)), "5 min")
        self.assertEqual(f(T0, T0 + timedelta(seconds=10)), "1 min")
        self.assertEqual(f(T0, T0 + timedelta(hours=2, minutes=27)), "2 h 27 min")
        self.assertEqual(f(T0, T0 + timedelta(hours=3)), "3 h")
        self.assertEqual(f(T0, T0 + timedelta(days=1, hours=3)), "1 d 3 h")

    def test_missing_or_negative(self):
        self.assertEqual(hs.duration_label(T0, None), "")
        self.assertEqual(hs.duration_label(T0, T0 - timedelta(minutes=1)), "")


class FormatTests(SimpleTestCase):
    def test_price_label(self):
        self.assertEqual(hs.price_label(Decimal("79775.090000")), "79,775.09")
        self.assertEqual(hs.price_label(Decimal("1.121170")), "1.12117")
        self.assertEqual(hs.price_label(Decimal("77656.000000")), "77,656")
        self.assertEqual(hs.price_label(None), "")

    def test_money_label(self):
        self.assertEqual(hs.money_label(Decimal("64.2")), "+$64.20")
        self.assertEqual(hs.money_label(Decimal("-13.35")), "−$13.35")
        self.assertEqual(hs.money_label(Decimal("0")), "$0.00")
        self.assertEqual(hs.money_label(Decimal("1234.5"), signed=False), "$1,234.50")


class SparklineTests(SimpleTestCase):
    def test_cumulative_is_chronological(self):
        ts = [_t(-5, offset=60), _t(10, offset=0), _t(2, offset=120)]
        self.assertEqual(hs.cumulative_pnl(ts), [Decimal("10"), Decimal("5"), Decimal("7")])

    def test_ignores_null_pnl(self):
        self.assertEqual(hs.cumulative_pnl([_t(None), _t(4)]), [Decimal("4")])

    def test_sparkline_needs_two_points(self):
        self.assertIsNone(hs.sparkline([]))
        self.assertIsNone(hs.sparkline([Decimal("1")]))

    def test_sparkline_shape(self):
        sp = hs.sparkline([Decimal("1"), Decimal("-2"), Decimal("3")])
        self.assertEqual(len(sp["line"].split()), 3)
        self.assertTrue(sp["up"])
        self.assertGreater(sp["zero_y"], 0)

    def test_flat_series_does_not_divide_by_zero(self):
        self.assertIsNotNone(hs.sparkline([Decimal("0"), Decimal("0")]))

    def test_extremes(self):
        b, w = hs.extreme_trades([_t(3), _t(-9), _t(7)])
        self.assertEqual((b.profit_loss, w.profit_loss), (Decimal("7"), Decimal("-9")))
        self.assertEqual(hs.extreme_trades([]), (None, None))


class HistoryViewTests(TestCase):
    def setUp(self):
        self.user = make_user()
        self.acc = make_account(self.user, status="Activo")
        self.client.force_login(self.user)
        s = self.client.session
        s["account_id"] = self.acc.pk
        s.save()
        for sym, pl in (("BTCUSD", "64.20"), ("BTCUSD", "-13.77"), ("EUR/USD", "1.24")):
            t = make_trade(self.acc, symbol=sym, exit_price="1.2", profit_loss=pl)
            Trade.objects.filter(pk=t.pk).update(closed_at=t.opened_at + timedelta(minutes=30))

    def _get(self, **q):
        return self.client.get(reverse("simulator:history"), q)

    def test_renders_new_layout(self):
        r = self._get()
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "h-hero")
        self.assertContains(r, "30 min")
        self.assertContains(r, "+$51.67")
        self.assertContains(r, "−$13.77")
        self.assertEqual(r.context["total"], 3)
        self.assertIsNotNone(r.context["spark"])

    def test_filter_by_symbol_scopes_stats(self):
        r = self._get(symbol="EUR/USD")
        self.assertEqual(r.context["total"], 1)
        self.assertEqual(r.context["total_pnl"], Decimal("1.24"))
        self.assertEqual(r.context["selected_symbol"], "EUR/USD")

    def test_unknown_symbol_is_ignored(self):
        r = self._get(symbol="NOPE")
        self.assertEqual(r.context["total"], 3)
        self.assertEqual(r.context["selected_symbol"], "")

    def test_empty_account(self):
        acc2 = make_account(self.user, status="Activo")
        s = self.client.session
        s["account_id"] = acc2.pk
        s.save()
        r = self._get()
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.context["spark"])
        self.assertEqual(r.context["total"], 0)

    def test_does_not_modify_data(self):
        before = (Trade.objects.count(), self.acc.balance)
        self._get()
        self.acc.refresh_from_db()
        self.assertEqual((Trade.objects.count(), self.acc.balance), before)
