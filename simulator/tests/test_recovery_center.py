"""Synthetic evidence only, including denial of writes and stale sessions."""
from datetime import timedelta
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from simulator import recovery_center as center
from simulator import staff_access
from simulator.backup_monitoring import inspect_backup_staleness
from simulator.media_monitoring import inspect_media_backup_staleness
from simulator.models import OwnerRoot
from simulator.offsite_monitoring import inspect_offsite_backup_staleness
from .test_staff_access import employee
from .test_staff_2fa_enforcement import _set_2fa_verified


@override_settings(OFFSITE_CONFIGURED=True, APP_ENV="production", BACKUP_STALE_SECONDS=129600,
                   OFFSITE_STALE_SECONDS=129600, MEDIA_BACKUP_STALE_SECONDS=129600)
class EvidenceTests(SimpleTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        ctx = override_settings(BACKUP_METADATA_PATH=tmp.name)
        ctx.enable()
        self.addCleanup(ctx.disable)
        for key in ("LAB", "REVIEW"):
            ctx = patch.object(center, key, self.root/key)
            ctx.start()
            self.addCleanup(ctx.stop)
        self.now = timezone.now()
        self.local = dict(schema_version=1, timestamp_utc=self.t(25), database_name="private",
                          filename="private.dump", size_bytes=452, sha256="b"*64,
                          hostname="private", integrity_verified=True)
        self.external = dict(self.local, timestamp_utc=self.t(24), remote_target="private",
                             source_timestamp_utc=self.t(25), restorability_verified=True)
        self.media = dict(self.local, file_count=10, archive_filename="private", remote_target="private")
        self.write("backup_success", self.local)
        self.write("offsite_success", self.external)
        self.write("media_backup_success", self.media)

    def t(self, hours):
        return (self.now - timedelta(hours=hours)).isoformat()

    def write(self, name, data):
        (self.root/(name+".json")).write_text(json.dumps(data))

    def test_later_failures_win_despite_recent_success(self):
        for name, _, inspect in center.JOBS:
            self.assertIn(inspect().status, ("ok", "fresh"))
            self.write(name+"_failure", {"timestamp_utc": self.t(1), "reason": "secret"})
            self.assertEqual(inspect().status, "failed")
            self.write(name+"_failure", {"timestamp_utc": self.t(26)})
            self.assertIn(inspect().status, ("ok", "fresh"))

    def test_first_failure_and_no_copy(self):
        (self.root/"backup_success.json").unlink()
        self.assertEqual(inspect_backup_staleness().status, "missing")
        self.write("backup_failure", {"timestamp_utc": self.t(2)})
        self.assertEqual(inspect_backup_staleness().status, "failed")
        self.assertEqual(inspect_offsite_backup_staleness().status, "unlinked")

    def test_transfer_cannot_refresh_stale_snapshot(self):
        self.write("backup_success", dict(self.local, timestamp_utc=self.t(38)))
        self.write("offsite_success", dict(self.external, source_timestamp_utc=self.t(38), timestamp_utc=self.t(1)))
        self.assertEqual(inspect_offsite_backup_staleness().status, "stale")

    def test_origin_mismatch(self):
        for field, value in (("database_name","other"), ("sha256","c"*64), ("size_bytes",99),
                             ("source_timestamp_utc",self.t(27)), ("filename","other.dump")):
            self.write("offsite_success", dict(self.external, **{field:value}))
            self.assertEqual(inspect_offsite_backup_staleness().status,"unlinked")

    def test_transfer_window_expires(self):
        for age, result in ((1, "pending"), (3, "unlinked")):
            self.write("backup_success", dict(self.local, timestamp_utc=self.t(age)))
            self.assertEqual(inspect_offsite_backup_staleness().status, result)

    def test_empty_and_sharp_drop(self):
        for count, status in [(0,"empty"), (4,"depleted"), (5,"fresh")]:
            self.write("media_backup_success", dict(self.media, file_count=count, reference_count=10))
            self.assertEqual(inspect_media_backup_staleness().status, status)

    def test_malformed_or_future_failure_is_not_healthy(self):
        for data in ({}, {"timestamp_utc": self.t(-2)}, {"timestamp_utc": False}):
            self.write("backup_failure", data)
            self.assertEqual(inspect_backup_staleness().status, "error")

    def test_inventory_must_match_latest_success(self):
        self.write("backup_success", dict(self.local, keep_backups=14))
        for age, count, result in [(25,14,"ok"), (25,0,"alert"), (26,10,"alert"), (25,15,"alert")]:
            self.write("backup_inventory", dict(timestamp_utc=self.t(age), retained=count, limit=14))
            self.assertEqual(center.metrics()["jobs"]["backup"], result)

    def test_media_empty_in_production_preserves_success_timestamp(self):
        self.write("media_backup_success", dict(self.media, file_count=0))
        r = center.snapshot()["rows"][2]
        self.assertEqual(r["state"], "alert")
        self.assertNotEqual(r["success"], "Sin registro")

    def test_marker_symlink_and_size_rejected(self):
        p = self.root/"backup_success.json"
        p.unlink()
        p.symlink_to(self.root/"media_backup_success.json")
        self.assertEqual(inspect_backup_staleness().status, "error")
        p.unlink()
        p.write_bytes(b" "*65537)
        self.assertEqual(inspect_backup_staleness().status, "error")

    def test_lab_is_separate_from_production(self):
        for age, success, label in [(1,True,"Ensayo correcto"), (200,True,"Ensayo vencido"),
                                    (1,False,"Falló el ensayo")]:
            center.LAB.write_text(json.dumps({"runs":[dict(ok=success, seconds=100, at=self.t(age))]}))
            snap = center.snapshot()
            self.assertEqual(snap["lab"], label)
            self.assertEqual(snap["pending"], len(center.REVIEWS))
            self.assertNotIn("private", str(snap))
            self.assertNotIn("b"*64, str(center.metrics()))

    def test_review_expires_and_future_never_passes(self):
        with patch.object(center,"read",return_value=dict(retention=self.t(47), keys=self.t(2200),
                                                         encryption=self.t(-1))):
            self.assertEqual([r["label"] for r in center.review(self.now) if r["ok"]],
                             [center.REVIEWS["retention"]])


@override_settings(STAFF_ACCESS_ENFORCED=True)
class CenterTests(TestCase):
    def setUp(self):
        self.url = reverse("admin:money_recovery_center")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = override_settings(BACKUP_METADATA_PATH=tmp.name)
        ctx.enable()
        self.addCleanup(ctx.disable)

    def login(self, u):
        self.client.force_login(u)
        _set_2fa_verified(self.client)

    def test_denied_before_reading(self):
        with patch.object(center,"snapshot") as read:
            self.assertEqual(self.client.get(self.url).status_code,302)
            self.login(employee())
            self.assertEqual(self.client.get(self.url).status_code,403)
            self.client.force_login(employee("can_view_ops"))
            self.assertEqual(self.client.get(self.url).status_code,302)
            read.assert_not_called()

    def test_no_actions_or_cache(self):
        self.login(employee("can_view_ops"))
        self.assertEqual(self.client.post(self.url).status_code,405)
        r = self.client.get(self.url)
        self.assertContains(r,"Centro de Respaldos y Recuperación")
        self.assertContains(r,"Controles documentados")
        self.assertIn("no-store",r["Cache-Control"])
        self.assertNotContains(r,".json")
        self.assertContains(self.client.get(reverse("admin:index")),self.url)

    def test_ops(self):
        self.login(employee("can_view_ops"))
        self.assertContains(self.client.get(reverse("simulator:ops_panel")),self.url)

    def test_metrics_html_not_csv(self):
        user = employee()
        OwnerRoot.objects.create(user=user, established_by="test-recovery")
        self.login(user)
        url = reverse("simulator:crm_metrics")
        self.assertContains(self.client.get(url),self.url)
        self.assertNotContains(self.client.get(url+"?format=csv"),self.url)

    def test_revoked(self):
        user = employee("can_view_ops")
        self.login(user)
        staff_access.changed([user.pk],"test")
        self.assertNotEqual(self.client.get(self.url).status_code,200)
