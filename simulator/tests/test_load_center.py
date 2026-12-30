"""All fixtures are temporary. A test must never invoke a load generator."""
import csv
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import io
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from simulator import load_center as lab, staff_access
from simulator.models import OwnerRoot
from .test_staff_access import employee
from .test_staff_2fa_enforcement import _set_2fa_verified

ROOT = Path(__file__).resolve().parents[2]


class IsolationTests(SimpleTestCase):
    def setUp(self):
        spec = spec_from_file_location("lab44", ROOT/"load_tests"/"isolated.py")
        self.driver = module_from_spec(spec)
        spec.loader.exec_module(self.driver)

    def test_levels(self):
        self.assertEqual(self.driver.options([]), ([10, 25, 50], 30, 0))
        for k, v in [('levels','0'), ('levels','1,2,3,4'), ('levels','25,10'), ('levels','10,10'),
                     ('levels','51'), ('hold','0'), ('hold','1801'), ('p95-ms','-1'), ('p95-ms','30001')]:
            with self.subTest(v=v), self.assertRaises(RuntimeError):
                self.driver.options(['--'+k, v])

    def test_destinations_not_supported(self):
        for flag in ('--url', '--host', '--database', '--token', '--skip-auth'):
            with self.subTest(flag=flag), patch('sys.stderr', new=io.StringIO()), self.assertRaises(SystemExit):
                self.driver.options([flag,'invalid'])

    def test_production_guard(self):
        with patch.dict(os.environ, APP_ENV="production"), patch.object(self.driver, "isolated") as launch:
            with self.assertRaises(RuntimeError):
                self.driver.exercise([1], 1, 0)
            launch.assert_not_called()

    def test_concurrent_drills_refused(self):
        with tempfile.TemporaryDirectory() as d, patch.object(self.driver, "SOCKET", Path(d)), \
                patch.object(self.driver, "isolated") as launch, patch.dict(os.environ, APP_ENV="development"), \
                patch.object(self.driver, "ROOT", Path(d)):
            def try_again(*args):
                with self.assertRaises(BlockingIOError):
                    self.driver.exercise(*args)
            launch.side_effect = try_again
            self.driver.exercise([2], 1, 0)
            launch.assert_called_once()


@override_settings(STAFF_ACCESS_ENFORCED=True)
class CapacityTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.report = self.path/"report.json"
        self.report.write_bytes(lab.REPORT.read_bytes())
        change = patch.multiple(lab, DRAFT=self.path, REPORT=self.report)
        change.start()
        self.addCleanup(change.stop)
        self.url = reverse("admin:money_capacity_center")
        self.export = reverse("admin:money_capacity_csv")
        self.save = reverse("admin:money_capacity_targets")
        self.data = dict(revision=0, clients=50, hold=30, p95=850)
        self.owner = employee()
        OwnerRoot.objects.create(user=self.owner, established_by="synthetic")
        self.login(self.owner)

    def login(self, user):
        self.client.force_login(user)
        _set_2fa_verified(self.client)

    def test_dashboard(self):
        page = self.client.get(self.url)
        self.assertContains(page, lab.TITLE)
        self.assertContains(page, 'Sin definir', count=3)
        self.assertContains(page, "Guardar borrador")
        self.assertContains(page, "Descargar CSV")
        self.assertNotContains(page, "Informe no verificable")
        self.assertIn("no-store", page["Cache-Control"])
        self.assertContains(self.client.get(reverse("admin:index")), self.url)
        self.assertFalse((self.path/"draft.json").exists())
        self.assertEqual(self.client.get(self.save).status_code, 405)
        for url in (self.export, self.url):
            self.assertEqual(self.client.post(url).status_code, 405)

    def test_roles(self):
        self.login(employee("can_view_ops"))
        self.assertNotContains(self.client.get(self.url), "Guardar borrador")
        self.assertEqual(self.client.get(self.export).status_code, 200)
        self.assertEqual(self.client.post(self.save, self.data).status_code, 403)
        self.login(employee())
        self.assertIn(self.client.get(self.url).status_code, [302,403])
        self.assertIn(self.client.get(self.export).status_code, [302,403])
        self.assertIn(self.client.post(self.save, self.data).status_code, [302,403])
        self.assertFalse((self.path/"draft.json").exists())

    def test_no_session_or_missing_second_factor(self):
        self.client.logout()
        for authenticate in (False, True):
            if authenticate:
                self.client.force_login(self.owner)
            for url in (self.url, self.export):
                self.assertIn(self.client.get(url).status_code, [302,403])
            self.assertIn(self.client.post(self.save, self.data).status_code, [302,403])
        self.assertFalse((self.path/"draft.json").exists())

    def test_revoked_session(self):
        staff_access.changed([self.owner.pk], "manual")
        self.assertNotEqual(self.client.get(self.export).status_code, 200)
        self.assertNotEqual(self.client.get(self.url).status_code, 200)

    def test_csrf(self):
        self.client = Client(enforce_csrf_checks=True)
        self.login(self.owner)
        self.assertEqual(self.client.post(self.save, self.data).status_code, 403)
        self.assertFalse((self.path/"draft.json").exists())

    def test_csv(self):
        resp = self.client.get(self.export)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("no-store", resp["Cache-Control"])
        self.assertIn("attachment", resp["Content-Disposition"])
        rows = list(csv.reader(io.StringIO(resp.content.decode('utf-8-sig'))))
        self.assertEqual(len(rows), 1+3*len(lab.LABELS))
        self.assertTrue(all(len(row) == 16 for row in rows))
        self.assertEqual({row[3] for row in rows[1:]}, {"10", "25", "50"})
        self.assertEqual({row[5] for row in rows[1:]}, set(lab.LABELS.values()))
        self.assertNotIn(b'synthetic44_', resp.content)

    def test_save_conflict_and_clear(self):
        before = self.report.read_bytes()
        self.assertEqual(self.client.post(self.save, self.data).status_code, 302)
        self.assertEqual(lab.draft(), dict(self.data, revision=1))
        self.assertContains(self.client.get(self.url), "Versión guardada del borrador · 1")
        self.assertEqual((self.path/"draft.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.client.post(self.save, self.data).status_code, 409)
        self.assertEqual(self.client.post(self.save, dict(revision=1, clients='', hold='', p95='')).status_code, 302)
        self.assertEqual(lab.draft(), dict(revision=2, clients=None, hold=None, p95=None))
        self.assertEqual(before, self.report.read_bytes())

    def test_malformed_targets(self):
        for changes in (dict(clients=0),dict(hold=1441),dict(p95=30001),dict(clients=[1,2]),
                        dict(host="invalid"),dict(revision=-1),dict(run="yes")):
            self.assertEqual(self.client.post(self.save, {**self.data, **changes}).status_code, 400)
        self.assertFalse((self.path/"draft.json").exists())

    def test_invalid_directory(self):
        self.path.chmod(0o755)
        self.assertEqual(self.client.post(self.save, self.data).status_code, 503)
        self.assertFalse((self.path/"draft.json").exists())

    def test_unsafe_target_file(self):
        (self.path/"draft.json").symlink_to(self.report)
        self.assertContains(self.client.get(self.url), "No se pudo leer el borrador")
        self.assertEqual(self.client.post(self.save, self.data).status_code, 503)

    def test_missing_and_invalid_evidence(self):
        self.report.unlink()
        self.assertContains(self.client.get(self.url), 'Informe no verificable')
        self.assertEqual(self.client.get(self.export).status_code, 503)
        self.report.write_text('{"sha256":"alterado","sample":{}}')
        self.assertNotContains(self.client.get(self.url), 'Descargar CSV')
        self.assertEqual(self.client.get(self.export).status_code, 503)

    def test_integrity_alone_insufficient(self):
        raw = self.report.read_bytes()
        for case in ("errors", "verified", "at", "percentile", "samples", "tag", "type", "goal"):
            data = json.loads(raw)["sample"]
            row = data["levels"][-1]
            if case == "at":
                data['at'] = "2999-01-01T00:00:00Z"
            elif case == "percentile":
                row['metrics']['open'][1] = row['metrics']['open'][-1]+1
            elif case == "samples":
                row['metrics']['tick'][0] -= 1
            elif case == "tag":
                row["metrics"]["=formula"] = []
            elif case == "type":
                row["errors"] = False
            elif case == "goal":
                data["goal"] = 1
                row["metrics"]["open"][1:] = [2,3,4,5]
            else:
                row[case] += 1
            digest = hashlib.sha256((json.dumps(data, sort_keys=True, indent=2)+'\n').encode()).hexdigest()
            self.report.write_text(json.dumps(dict(sample=data,sha256=digest)))
            with self.subTest(case=case), self.assertRaises(ValueError):
                lab.evidence(timezone.now())

    def test_comparison(self):
        peak = dict(n=50,hold=1800,metrics={"open":[50, 400, 650, 710, 800]})
        self.assertTrue(all(t[-1]=="Dentro del objetivo" for t in lab.comparison(self.data, peak)))
        strict = dict(self.data, clients=51, hold=31, p95=649)
        self.assertTrue(all(t[-1]=="Revisar" for t in lab.comparison(strict, peak)))
