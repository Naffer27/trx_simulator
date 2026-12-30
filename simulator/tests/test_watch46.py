"""Synthetic technical checks, isolated state, no notification transport."""
import base64
from pathlib import Path
import secrets
import tempfile
import time
from types import SimpleNamespace as Signal
from unittest.mock import AsyncMock, patch

import pyotp
from django.core import mail
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from deploy.scripts import watch46 as monitor
from simulator import watch_center as center, watch_state as w
from simulator.models import OwnerRoot, TOTPDevice
from simulator.observability import watch_finished
from simulator.watch_probe import probe
from .factories import make_user
from .staff_session import staff_session
from .test_staff_access import employee, _set_2fa_verified


def all_good():
    return {k: ["ok", ""] for k in w.LABELS if k != "observer"}


class PrivateState:
    def setUp(self):
        super().setUp()
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(root).resolve()
        self.enterContext(patch.object(w, "ROOT", self.root))
        self.now = int(time.time())


class MonitorTests(PrivateState, SimpleTestCase):
    def test_grace_and_silence(self):
        self.assertFalse(center.indicators()["fresh"])
        self.assertEqual(w.job_status(200, 100)["risk"][0], "waiting")
        self.assertEqual(w.job_status(1001, 100)["risk"][0], "unknown")
        s = w.initial()
        w.ingest(s, all_good(), 100)
        self.assertTrue(center.render_state(s, 280)["fresh"])
        for t in (99, 281):
            self.assertFalse(center.render_state(s, t)["fresh"])
        w.ingest(s, all_good(), 300)
        case = s["cases"]["Común/observer"]
        self.assertEqual((case["start"], case["recovered"]), (280, 300))

    def test_no_duplicate_or_cross_environment(self):
        s = w.initial()
        for scope in ("REAL", "DEMO"):
            for t in range(10, 16):
                w.sample(s, "ws", "down", t, scope)
        w.sample(s, "ws", "ok", 18, "DEMO")
        self.assertEqual([e[1] for e in s["log"]], ["open", "gap", "open", "gap", "recovery"])
        self.assertFalse(s["cases"]["REAL/ws"]["recovered"])

    def test_no_premature_close_and_no_false_recovery(self):
        s = w.initial()
        w.sample(s, "eur", "warn", 120)
        c = s["cases"]["Común/eur"]
        for key in ("closed", "idle", "waiting"):
            w.sample(s, "eur", key, 128)
            self.assertFalse(c["recovered"])
        w.operate(s, c["id"], "ack", "A", 130)
        with self.assertRaises(ValueError):
            w.operate(s, c["id"], "close", "A", 131)
        w.sample(s, "eur", "ok", 140)
        w.sample(s, "eur", "down", 150)
        self.assertFalse(c["ack"])
        self.assertFalse(c["recovered"])
        self.assertIn("reopen", [e[1] for e in s["log"]])

    def test_handoff_and_delivery_dedup(self):
        timeline = w.drill(5, "DEMO")
        self.assertEqual([e[1] for e in timeline],
                         ["open", "failed", "retry", "handoff", "ack", "recovery", "close"])
        self.assertEqual(len({e[3] for e in timeline}), 1)
        self.assertEqual(timeline[2][0] - timeline[1][0], 60)
        self.assertEqual(timeline[3][-1], "B")
        self.assertFalse(list(self.root.iterdir()))
        self.assertFalse(mail.outbox)

    def test_ack_prevents_handoff(self):
        s = w.initial()
        w.plan(s, ["AB"]*21, 5, 0, "A", 1)
        w.sample(s, "ws", "warn", 2)
        w.operate(s, s["cases"]["Común/ws"]["id"], "ack", "A", 8)
        w.sample(s, "ws", "down", 450)
        self.assertNotIn("handoff", [e[1] for e in s["log"]])

    def test_private_state_busy_corrupt_and_unsafe(self):
        with w.editing() as s:
            with self.assertRaises(BlockingIOError), w.editing():
                pass
            w.ingest(s, all_good(), self.now)
        self.assertTrue(center.indicators()["fresh"])
        f = self.root / "state.json"
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        f.write_text("invalid")
        self.assertTrue(center.snapshot()["unavailable"])
        with self.assertRaises(ValueError), w.editing():
            pass
        self.assertEqual(f.read_text(), "invalid")
        f.unlink()
        f.symlink_to(self.root / "lock")
        self.assertTrue(center.snapshot()["unavailable"])

    def test_job_only_records_technical_result(self):
        watch_finished(sender=Signal(name="other"), state="SUCCESS")
        self.assertFalse(list(self.root.iterdir()))
        info = Signal(name="simulator.observe_treasury_stuck_executions")
        watch_finished(sender=info, state="SUCCESS", retval={"written": 1, "id": "not-a-real-client"})
        self.assertNotIn("client", (self.root / "treasury.json").read_text())
        self.assertEqual(w.job_status(self.now+2, self.now)["delays"][0], "warn")
        self.assertEqual(w.job_status(self.now+1600, self.now)["treasury"][0], "down")
        watch_finished(sender=info, state="FAILURE")
        self.assertEqual(w.job_status(self.now+2, self.now)["treasury"][0], "down")
        with patch.object(w, "write", side_effect=OSError):
            watch_finished(sender=info, state="FAILURE")

    def test_fx_weekend_stale_missing_and_fresh(self):
        monday = w.utc(4*86400+50000)
        saturday = w.utc(2*86400+50000)
        self.assertEqual(monitor.quote("EURUSD", [-2]*3, None, saturday)[0], "closed")
        self.assertEqual(monitor.quote("BTCUSD", [-2]*3, None, saturday, True)[0], "warn")
        self.assertEqual(monitor.quote("EURUSD", [-2]*3, None, monday)[0], "idle")
        self.assertEqual(monitor.quote("EURUSD", [1, 2, 2], b"sim", monday)[0], "warn")
        self.assertEqual(monitor.quote("EURUSD", [9]*3, b"fx", monday)[0], "ok")

    async def test_socket_never_subscribes(self):
        recv = AsyncMock(return_value={"type": "websocket.connect"})
        send = AsyncMock()
        await probe({}, recv, send)
        self.assertEqual([x.args[0]["type"] for x in send.call_args_list], ["websocket.accept", "websocket.close"])

    def test_isolated_collector(self):
        def system(*args):
            if "Result" in args:
                return "success"
            if "ExecMainExitTimestampMonotonic" in args:
                return str(int((time.monotonic()-1600)*1000000))
            return "active"
        with patch.object(monitor, "system", system), patch("django.setup"), \
                patch.object(monitor, "web", return_value=(["ok", "HTTP 200"], 6)), \
                patch.object(monitor, "read_private", side_effect=ValueError("private")), \
                patch("shutil.disk_usage", return_value=Signal(total=100, free=4)), \
                patch("django.conf.settings.LOGGING_CONFIG", None), patch("django.conf.settings.EMAIL_BACKEND", "dummy"):
            rows = monitor.collect(self.now, self.now)
        self.assertEqual(rows["tls"][0], "warn")
        self.assertEqual(rows["disk"][0], "down")
        self.assertEqual(rows["aml"][0], "down")
        self.assertEqual(rows["postgres"][0], "unknown")
        self.assertNotIn("private", str(rows))

    def test_no_eager_task_markers(self):
        task = Signal(name="simulator.observe_broker_risk_alerts", request=Signal(is_eager=True))
        watch_finished(sender=task, state="SUCCESS")
        self.assertFalse(list(self.root.iterdir()))

    def test_clock_does_not_overwrite_newer_state(self):
        with w.editing() as s:
            w.ingest(s, all_good(), 200)
        with self.assertRaises(ValueError), w.editing() as s:
            w.ingest(s, all_good(), 199)
        self.assertEqual(w.load()["at"], 200)

    def test_recovery_is_required_even_for_acked_cases(self):
        s = w.initial()
        w.ingest(s, dict(all_good(), money=["down", ""]), 300)
        number = s["cases"]["Común/money"]["id"]
        w.operate(s, number, "ack", "A", 311)
        w.ingest(s, all_good(), 335)
        with self.assertRaises(ValueError):
            w.operate(s, number, "close", "A", 550)
        self.assertIn("Común/money", s["cases"])

    def test_passive_queue(self):
        with patch("deploy.scripts.production_health.signals", return_value={"beat_s": "alert"}), \
                patch("redis.from_url") as redis:
            redis.return_value.llen.return_value = 28
            redis.return_value.pipeline.return_value.execute.return_value = [55]*3+[b"fx"]
            rows = {}
            monitor.read_private(rows, self.now)
            self.assertEqual(rows["queue"][0], "warn")
            self.assertEqual(rows["beat_s"][0], "down")
            self.assertEqual(rows["btc"][0], "ok")
            redis.return_value.lpop.assert_not_called()


@override_settings(STAFF_ACCESS_ENFORCED=True, INTERACTIVE_SESSION_ENABLED=False, TOTP_STAFF_REQUIRED=True)
class AccessTests(PrivateState, TestCase):
    def setUp(self):
        super().setUp()
        self.owner = make_user(is_staff=True, is_superuser=True)
        OwnerRoot.objects.create(user=self.owner, established_by="test")
        self.center = reverse("admin:money_watch_center")
        self.post = reverse("admin:money_watch_manage")

    def test_no_access_or_bypass(self):
        with patch.object(center, "snapshot") as snap:
            self.assertEqual(self.client.get(self.center).status_code, 302)
            staff_session(self.client, employee())
            self.assertEqual(self.client.get(self.center).status_code, 403)
            self.client.force_login(self.owner)
            self.assertEqual(self.client.get(self.center).status_code, 302)
            snap.assert_not_called()

    def test_staff_read_only(self):
        staff_session(self.client, employee("can_view_ops"))
        self.assertContains(self.client.get(self.center), "Sin señal vigente")
        self.assertContains(self.client.get(reverse("simulator:ops_panel")), self.center)
        self.assertEqual(self.client.post(self.post, {"action": "ack"}).status_code, 403)
        self.assertEqual(self.client.post(self.center).status_code, 405)
        self.assertFalse(list(self.root.iterdir()))

    def test_owner_dashboard_and_dry_run(self):
        staff_session(self.client, self.owner)
        self.assertContains(self.client.get(reverse("admin:index")), self.center)
        url = reverse("simulator:crm_metrics")
        self.assertContains(self.client.get(url), self.center)
        self.assertNotContains(self.client.get(url+"?format=csv"), self.center)
        for scope in ("REAL", "DEMO"):
            self.assertRedirects(self.client.post(self.post, {"action":"drill", "scope":scope}), self.center)
            r = self.client.get(self.center)
            self.assertContains(r, scope+" · Silencio")
            self.assertIn("no-store", r["Cache-Control"])
            self.assertFalse(w.load()["cases"])
        self.assertFalse(mail.outbox)

    def test_calendar_validated_and_versioned(self):
        staff_session(self.client, self.owner)
        data = {"action":"rota", "minutes":15, "revision":0, **{"turn"+str(i):"" for i in range(21)}}
        for invalid in ("AA", "AZ", "recipient@example.invalid"):
            self.assertEqual(self.client.post(self.post, dict(data,turn1=invalid)).status_code, 409)
        self.assertRedirects(self.client.post(self.post, dict(data, turn0="BA")), self.center)
        self.assertEqual(center.snapshot()["gaps"], 20)
        self.assertEqual(self.client.post(self.post, data).status_code, 409)

    def test_manual_closure_and_csrf(self):
        with w.editing() as s:
            w.ingest(s, dict(all_good(), ws=["down",""]), self.now)
        case = next(iter(s["cases"].values()))
        c = Client(enforce_csrf_checks=True)
        staff_session(c, self.owner)
        data = dict(number=case["id"], action="ack")
        self.assertEqual(c.post(self.post, data).status_code, 403)
        staff_session(self.client, self.owner)
        self.assertRedirects(self.client.post(self.post, data), self.center)
        data["action"] = "close"
        self.assertEqual(self.client.post(self.post, data).status_code, 409)
        with w.editing() as s:
            w.ingest(s, all_good(), self.now)
        self.assertRedirects(self.client.post(self.post, data), self.center)
        self.assertFalse(w.load()["cases"])

    def test_admin_next_after_authy(self):
        raw = pyotp.random_base32()
        TOTPDevice.objects.create(user=self.owner, confirmed=True, secret="b64:"+base64.b64encode(raw.encode()).decode())
        password = secrets.token_urlsafe(24)
        self.owner.set_password(password)
        self.owner.save(update_fields=["password"])
        response = self.client.post(reverse("simulator:login"), {"username":self.owner.username,
                                    "password":password, "next":self.center}, secure=True)
        self.assertRedirects(response, "/login/2fa/", fetch_redirect_response=False)
        done = self.client.post(response.url, {"code":pyotp.TOTP(raw).now()}, secure=True)
        self.assertRedirects(done, self.center)


@override_settings(STAFF_ACCESS_ENFORCED=True,APP_ENV="production",INTERACTIVE_SESSION_ENABLED=False)
class DiagnosticSimulation(PrivateState, TestCase):
    def setUp(self):
        super().setUp()
        with w.editing() as s:
            w.ingest(s, all_good(), self.now)
        who=employee("can_view_ops")
        self.client.force_login(who)
        _set_2fa_verified(self.client)
        redis=self.enterContext(patch('redis.from_url')).return_value
        redis.info.return_value={}
        redis.ping.return_value=True
        redis.get.return_value=None
        redis.lrange.return_value=[]
        redis.llen.return_value=0
        self.heartbeat=self.enterContext(patch('simulator.broker_audit.inspect_celery_beat_heartbeat_staleness'))
        for dep,name in [('backup','last_success_at'), ('offsite','last_verified_at'),('media','last_success_at')]:
            fn={'backup':'inspect_backup_staleness','offsite':'inspect_offsite_backup_staleness','media':'inspect_media_backup_staleness'}[dep]
            func=self.enterContext(patch('simulator.'+dep+'_monitoring.'+fn))
            func.return_value=Signal(status='ok' if dep=='backup' else 'fresh',age_seconds=30,stale_after_seconds=1000,**{name:None})
            setattr(self,dep,func)
        self.heartbeat.return_value=Signal(status='fresh',age_seconds=15,stale_after_seconds=900)
        self.pulse=self.enterContext(patch('trx_simulator.celery.app.control.inspect')).return_value
        self.pulse.ping.return_value={'synthetic':{}}
        self.pulse.active.return_value={}
        self.jobs=self.enterContext(patch('simulator.recovery_center.metrics',return_value={'alerts':0,'jobs':{}}))

    def test_metric_failures(self):
        self.assertEqual(self.client.get("/api/metrics/").status_code, 200)
        self.pulse.ping.return_value = {}
        self.assertEqual(self.client.get("/api/metrics/").status_code, 503)
        self.pulse.ping.return_value = {"worker":{}}
        self.jobs.return_value = {"alerts":1, "jobs":{}}
        self.assertEqual(self.client.get("/api/metrics/").status_code, 503)

        self.assertFalse(mail.outbox)

    def test_silent_monitor(self):
        with w.editing() as s:
            s["at"] -= 181
        for path in ("/api/health/detail/", "/api/metrics/"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 503)
            self.assertFalse(response.json()["watch"]["fresh"])
        self.assertFalse(mail.outbox)

    def test_private_grace_and_public_liveness(self):
        url = "/api/health/detail/"
        self.assertEqual(self.client.get(url).status_code, 200)
        self.heartbeat.return_value = Signal(status="missing", age_seconds=None, stale_after_seconds=900)
        with patch("simulator.views._health_started", time.monotonic()):
            self.assertEqual(self.client.get(url).status_code, 200)
        with patch("simulator.views._health_started", time.monotonic()-301):
            self.assertEqual(self.client.get(url).status_code, 503)
        self.heartbeat.return_value = Signal(status="fresh", age_seconds=50, stale_after_seconds=900)
        self.offsite.return_value = Signal(status="pending", age_seconds=None, stale_after_seconds=600, last_verified_at=None)
        self.assertEqual(self.client.get(url).status_code, 503)
        self.assertEqual(self.client.get("/api/health/").json(), {"status":"ok"})
        self.assertFalse(mail.outbox)
