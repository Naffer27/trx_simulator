# simulator/tests/test_svg_charts.py
"""Pure SVG geometry helpers and the new duration buckets."""
from decimal import Decimal

from django.test import SimpleTestCase

from simulator import svg_charts as sc
from simulator.account_analytics import duration_bucket

D = Decimal


class NiceTicksTests(SimpleTestCase):
    def test_covers_range_with_round_steps(self):
        ticks, step = sc.nice_ticks(-15, 5)
        self.assertLessEqual(ticks[0], -15)
        self.assertGreaterEqual(ticks[-1], 5)
        self.assertEqual(step, 5)

    def test_flat_range_does_not_crash(self):
        ticks, _ = sc.nice_ticks(0, 0)
        self.assertGreaterEqual(len(ticks), 2)


class ColumnsTests(SimpleTestCase):
    def test_empty_returns_none(self):
        self.assertIsNone(sc.columns([]))

    def test_negative_bar_sits_below_zero_line(self):
        c = sc.columns([{"label": "A", "value": D("-10")}, {"label": "B", "value": D("5")}])
        a, b = c["bars"]
        self.assertFalse(a["positive"])
        self.assertTrue(b["positive"])
        self.assertAlmostEqual(a["y"], c["zero"], places=1)          # starts at zero, goes down
        self.assertAlmostEqual(b["y"] + b["h"], c["zero"], places=1)  # ends at zero, goes up

    def test_zero_value_still_has_visible_height(self):
        c = sc.columns([{"label": "A", "value": D("0")}, {"label": "B", "value": D("3")}])
        self.assertGreater(c["bars"][0]["h"], 0)


class DonutTests(SimpleTestCase):
    def test_percentages_sum_to_100(self):
        d = sc.donut([{"label": "W", "value": 3}, {"label": "L", "value": 12}])
        self.assertAlmostEqual(sum(s["pct"] for s in d["slices"]), 100.0, places=1)
        self.assertEqual(d["total"], "15")

    def test_zero_and_empty_are_ignored(self):
        self.assertIsNone(sc.donut([{"label": "x", "value": 0}]))
        d = sc.donut([{"label": "x", "value": 0}, {"label": "y", "value": 2}])
        self.assertEqual(len(d["slices"]), 1)

    def test_slice_dashes_fit_circumference(self):
        d = sc.donut([{"label": "a", "value": 1}, {"label": "b", "value": 3}])
        for s in d["slices"]:
            self.assertAlmostEqual(s["dash"] + s["gap"], d["circ"], places=1)


class AreaScatterBubblesTests(SimpleTestCase):
    def test_area_needs_two_points(self):
        self.assertIsNone(sc.area([D(1)]))
        a = sc.area([D(100), D(90), D(120)], ["a", "b"], baseline=D(100))
        self.assertTrue(a["line"] and a["area"])
        self.assertIsNotNone(a["baseline_y"])

    def test_scatter_dots_and_legend(self):
        s = sc.scatter([{"hours": 1.5, "profit": D("10"), "symbol": "A"},
                        {"hours": 30, "profit": D("-5"), "symbol": "B"}])
        self.assertEqual(len(s["dots"]), 2)
        self.assertEqual({l["label"] for l in s["legend"]}, {"A", "B"})
        self.assertGreater(s["pos_h"], 0)
        self.assertGreater(s["neg_h"], 0)

    def test_scatter_empty(self):
        self.assertIsNone(sc.scatter([]))

    def test_bubbles_radius_grows_with_count(self):
        b = sc.bubbles([{"weekday": 0, "hour": 2, "n": 1, "profit": D("1")},
                        {"weekday": 1, "hour": 5, "n": 4, "profit": D("-1")}],
                       ["L", "M", "X", "J", "V", "S", "D"])
        small, big = sorted(b["dots"], key=lambda d: d["r"])
        self.assertLess(small["r"], big["r"])
        self.assertTrue(small["positive"])
        self.assertFalse(big["positive"])


class DurationBucketTests(SimpleTestCase):
    def test_boundaries(self):
        self.assertEqual(duration_bucket(10), "< 30 min")
        self.assertEqual(duration_bucket(45 * 60), "30-60 min")
        self.assertEqual(duration_bucket(90 * 60), "1-2 h")
        self.assertEqual(duration_bucket(5 * 3600), "2-8 h")
        self.assertEqual(duration_bucket(20 * 3600), "8-24 h")
        self.assertEqual(duration_bucket(3 * 86400), "1 d - 1 sem")
        self.assertEqual(duration_bucket(30 * 86400), "> 1 sem")


class WideChartTests(SimpleTestCase):
    def test_area_and_bubbles_honour_width(self):
        a = sc.area([D(1), D(2), D(3)], w=1100)
        self.assertEqual(a["w"], 1100)
        self.assertEqual(a["right"], 1100 - sc.RIGHT)
        b = sc.bubbles([{"weekday": 0, "hour": 1, "n": 1, "profit": D("1")}], ["L"] * 7, w=1100)
        self.assertEqual(b["w"], 1100)


class DarkStyleHelpersTests(SimpleTestCase):
    def test_gauge_clamps_and_scales(self):
        g = sc.gauge(50)
        self.assertAlmostEqual(g["value"], g["track"] / 2, places=0)
        self.assertEqual(sc.gauge(250)["pct"], 100.0)
        self.assertEqual(sc.gauge(-5)["value"], 0)

    def test_area_marks_peak_trough_and_zone(self):
        ch = sc.area([21, 27, 20, 3], ["a", "b"], baseline=21)
        self.assertEqual(ch["peak"]["value"], "27.00")
        self.assertEqual(ch["trough"]["value"], "3.00")
        self.assertEqual(ch["trough"]["drop"], "24.00")
        self.assertGreater(ch["zone"]["w"], 0)
        self.assertEqual(len(ch["dots"]), 3)
        self.assertTrue(ch["curve"].startswith("M"))

    def test_area_without_drop_has_no_trough(self):
        ch = sc.area([1, 2, 3])
        self.assertIsNone(ch["trough"])
        self.assertIsNone(ch["zone"])
