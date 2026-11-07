"""CHART-HISTORY-PAGING-01 (autorizado por el Owner, nov 2026) — velas viejas al
arrastrar el gráfico. Verifica: apagado por defecto; validación; tope de 1 año;
una petición a la vez; límite por minuto; solo velas < before, ordenadas y sin
duplicar; caché; y que NUNCA toca precio/posiciones (no hay escritura de estado)."""
import asyncio
import json
import time
from unittest import mock

from django.test import SimpleTestCase, override_settings

from market_data import feeds
from simulator import consumers
from simulator.consumers import TradingConsumer


def _resp(rows, next_url=None, status="OK"):
    body = {"status": status, "results": rows}
    if next_url:
        body["next_url"] = next_url
    return json.dumps(body).encode()


def _row(t_sec, c=1.1):
    return {"t": t_sec * 1000, "o": c, "h": c + .001, "l": c - .001, "c": c, "v": 10}


class FeedOlderTests(SimpleTestCase):
    def setUp(self):
        feeds._OLDER_CACHE.clear()

    def _run(self, coro):
        return asyncio.run(coro)

    def test_unsupported_symbol_returns_none(self):
        with mock.patch.object(feeds, "MASSIVE_API_KEY", "k"):
            self.assertIsNone(self._run(feeds.fetch_massive_history_before("SOL/XYZ", "15m", 1_700_000_000)))

    def test_no_api_key_returns_none(self):
        with mock.patch.object(feeds, "MASSIVE_API_KEY", ""):
            self.assertIsNone(self._run(feeds.fetch_massive_history_before("EUR/USD", "15m", 1_700_000_000)))

    def test_filters_sorts_dedupes_limits_and_caches(self):
        before = 1_700_000_000
        rows = [_row(before), _row(before - 900), _row(before - 1800), _row(before - 900)]
        calls = []

        def fake_urlopen(req, timeout=10):
            calls.append(req.full_url)
            m = mock.MagicMock()
            m.__enter__.return_value.read.return_value = _resp(rows)
            return m

        with mock.patch.object(feeds, "MASSIVE_API_KEY", "k"), \
             mock.patch.object(feeds.urllib.request, "urlopen", side_effect=fake_urlopen):
            out = self._run(feeds.fetch_massive_history_before("EUR/USD", "15m", before, 300))
            again = self._run(feeds.fetch_massive_history_before("EUR/USD", "15m", before, 300))
        self.assertEqual([b["time"] for b in out], [before - 1800, before - 900])
        self.assertEqual(out, again)
        self.assertEqual(len(calls), 1, "la segunda vez sale de la caché")
        self.assertIn("/range/15/minute/", calls[0])
        self.assertIn(f"/{before * 1000 - 1}?", calls[0])

    def test_empty_range_widens(self):
        before = 1_700_000_000
        seen = []

        def fake_urlopen(req, timeout=10):
            seen.append(req.full_url)
            m = mock.MagicMock()
            m.__enter__.return_value.read.return_value = _resp([] if len(seen) == 1 else [_row(before - 86400)])
            return m

        with mock.patch.object(feeds, "MASSIVE_API_KEY", "k"), \
             mock.patch.object(feeds.urllib.request, "urlopen", side_effect=fake_urlopen):
            out = self._run(feeds.fetch_massive_history_before("BTCUSD", "1m", before, 300))
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(out), 1)
        self.assertIn("X:BTCUSD", seen[0])

    def test_network_failure_returns_empty_never_raises(self):
        with mock.patch.object(feeds, "MASSIVE_API_KEY", "k"), \
             mock.patch.object(feeds.urllib.request, "urlopen", side_effect=OSError("boom")):
            self.assertEqual(self._run(feeds.fetch_massive_history_before("EUR/USD", "1h", 1_700_000_000)), [])


class _FakeConsumer(TradingConsumer):
    def __init__(self):
        self.sent = []
        self.account = {}
        self._price_state, self._bid_state, self._ask_state = {}, {}, {}

    async def send_json(self, payload):
        self.sent.append(payload)

    def _symbol_allowed_for_account(self, symbol):
        return symbol in ("EUR/USD", "BTCUSD")


class ConsumerOlderTests(SimpleTestCase):
    def _go(self, c, data, fake_bars=None):
        async def main():
            async def fake_fetch(sym, tf, before, limit):
                return fake_bars if fake_bars is not None else []
            with mock.patch.object(consumers, "fetch_massive_history_before", side_effect=fake_fetch):
                await c._history_before(data)
                t = getattr(c, "_older_task", None)
                if t:
                    await t
        asyncio.run(main())
        return c.sent[-1]

    def test_off_by_default(self):
        c = _FakeConsumer()
        r = self._go(c, {"symbol": "EUR/USD", "timeframe": "15m", "before": int(time.time()) - 3600})
        self.assertEqual((r["type"], r["code"]), ("history:older_unavailable", "disabled"))

    @override_settings(CHART_HISTORY_PAGING=True)
    def test_rejects_symbol_timeframe_before(self):
        now = int(time.time())
        self.assertEqual(self._go(_FakeConsumer(), {"symbol": "XXX", "timeframe": "15m", "before": now})["code"], "invalid_symbol")
        self.assertEqual(self._go(_FakeConsumer(), {"symbol": "EUR/USD", "timeframe": "7m", "before": now})["code"], "invalid_timeframe")
        self.assertEqual(self._go(_FakeConsumer(), {"symbol": "EUR/USD", "timeframe": "1s", "before": now})["code"], "invalid_timeframe")
        self.assertEqual(self._go(_FakeConsumer(), {"symbol": "EUR/USD", "timeframe": "15m", "before": "x"})["code"], "invalid_before")

    @override_settings(CHART_HISTORY_PAGING=True, CHART_HISTORY_MAX_DAYS=365)
    def test_beyond_one_year_is_done_without_fetch(self):
        r = self._go(_FakeConsumer(), {"symbol": "EUR/USD", "timeframe": "15m", "before": int(time.time()) - 400 * 86400})
        self.assertEqual((r["type"], r["data"], r["done"]), ("history:older", [], True))

    @override_settings(CHART_HISTORY_PAGING=True)
    def test_returns_bars_and_never_touches_price_state(self):
        before = int(time.time()) - 86400
        bars = [{"time": before - 1800, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 0},
                {"time": before - 900, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 0},
                {"time": before, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 0}]
        c = _FakeConsumer()
        r = self._go(c, {"symbol": "EUR/USD", "timeframe": "15m", "before": before}, bars)
        self.assertEqual(r["type"], "history:older")
        self.assertEqual([b["time"] for b in r["data"]], [before - 1800, before - 900])
        self.assertFalse(r["done"])
        self.assertEqual((c._price_state, c._bid_state, c._ask_state), ({}, {}, {}))

    @override_settings(CHART_HISTORY_PAGING=True)
    def test_empty_means_done(self):
        r = self._go(_FakeConsumer(), {"symbol": "BTCUSD", "timeframe": "1h", "before": int(time.time()) - 86400}, [])
        self.assertTrue(r["done"])

    @override_settings(CHART_HISTORY_PAGING=True)
    def test_one_at_a_time_and_rate_limit(self):
        c = _FakeConsumer()

        async def main():
            gate = asyncio.Event()

            async def slow(sym, tf, before, limit):
                await gate.wait()
                return []
            with mock.patch.object(consumers, "fetch_massive_history_before", side_effect=slow):
                await c._history_before({"symbol": "EUR/USD", "timeframe": "15m", "before": int(time.time()) - 3600})
                await c._history_before({"symbol": "EUR/USD", "timeframe": "15m", "before": int(time.time()) - 7200})
                self.assertEqual(c.sent[-1]["code"], "busy")
                gate.set()
                await c._older_task
        asyncio.run(main())
        c._older_stamps = [time.time()] * 30
        r = self._go(c, {"symbol": "EUR/USD", "timeframe": "15m", "before": int(time.time()) - 3600})
        self.assertEqual(r["code"], "rate_limited")

    def test_action_is_wired_in_receive(self):
        import inspect
        src = inspect.getsource(TradingConsumer.receive)
        self.assertIn('act == "history:before"', src)
