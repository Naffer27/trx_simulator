"""Isolated collector checks. No live services."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

script = Path(__file__).resolve().parents[1]/"deploy/edge/observer.py"
spec = importlib.util.spec_from_file_location("money_observer", script)
observer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observer)


class Collector(unittest.TestCase):
    def setUp(self):
        self.win=observer.Window()
        self.now=self.win.started

    def test_nginx_row(self):
        self.assertTrue(self.win.record(b"<190>Dec 30 12:00:00 mb40: v1 charts api 429 2.013 1 1 1",self.now))
        data=self.win.minutes[self.now//60]
        self.assertEqual([data[k] for k in ['charts','charts_edge','total','observe','slow','limited']],[1]*6)

    def test_websocket_not_http_latency(self):
        self.assertTrue(self.win.record(b"mb40: v1 charts ws 101 981.433 0 0 0",self.now))
        data=self.win.minutes[self.now//60]
        self.assertEqual(data['upgrades'],1)
        self.assertEqual(data['slow'],0)

    def test_invalid(self):
        for msg in [b"mb40: v1 money https 200 1.000 0 0 0",b"mb40: v1 charts ws 101 1.000 0 0 0 private",
                    b"mb40: v1 evil api 200 0.001 0 0 0",b'']:
            self.assertFalse(self.win.record(msg,self.now))
        self.assertFalse(self.win.minutes)

    def test_expire(self):
        self.win.record(b"mb40: v1 money payments 500 0.100 0 0 0",self.now)
        self.assertEqual(self.win.minutes[self.now//60]['errors'],1)
        self.assertEqual(self.win.snapshot(self.now+900)['minutes'],{})

    def test_atomic_replace(self):
        with tempfile.TemporaryDirectory() as td:
            dst=Path(td)/"summary.json"
            self.win.publish(dst,self.now)
            self.win.record(b"mb40: v1 money auth 499 0.200 0 0 0",self.now+1)
            self.win.publish(dst,self.now+1)
            self.assertEqual(dst.stat().st_mode & 0o777,0o640)
            self.assertEqual(list(Path(td).iterdir()),[dst])
            self.assertEqual(next(iter(json.loads(dst.read_text())['minutes'].values()))['cancelled'],1)

    def test_configuration(self):
        config=script.with_name("money-ddos.conf").read_text()
        self.assertIn("limit_req_dry_run on;",config)
        self.assertIn("limit_conn_dry_run on;",config)
        self.assertIn("geo $realip_remote_addr",config)
        fields=config.split("log_format mb40 ")[-1].split(';')[0]
        self.assertNotIn('addr',fields)
        self.assertNotIn('$uri',fields)
        self.assertNotIn('$http_',fields)
        self.assertNotIn('$args',fields)
        self.assertIn('if=$mb40_site',config)


if __name__ == '__main__':
    unittest.main()
