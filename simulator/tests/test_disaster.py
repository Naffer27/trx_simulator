from datetime import timedelta
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch

from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from simulator import disaster as dr
from simulator.models import OwnerRoot
from .test_staff_access import employee
from .test_staff_2fa_enforcement import _set_2fa_verified

scripts = Path(__file__).resolve().parents[2]/"deploy/scripts"
spec = spec_from_file_location("dr43",scripts/"disaster_lab.py")
lab = module_from_spec(spec)
spec.loader.exec_module(lab)


class GuardTests(SimpleTestCase):
    def test_retired_script(self):
        for args in ([], ["danger.dump"], ["--exercise", "bad"]):
            r = subprocess.run(["/bin/bash", scripts/"restore_postgres.sh", *args],
                               env={"PATH":"/usr/bin:/bin"},capture_output=True)
            self.assertEqual(r.returncode,2)

    def test_guard_rejects_partial_and_bad_health(self):
        ok = dict.fromkeys(lab.STEPS,True)
        self.assertEqual(set(lab.STEPS),set(dr.STEPS))
        self.assertTrue(lab.allowed_to_open(ok))
        for key in lab.STEPS:
            for value in (False,1,None):
                self.assertFalse(lab.allowed_to_open({**ok,key:value}))

    def test_ledger(self):
        example = [lab.EVENTS, lab.BALANCES, [("order-43","EURUSD",25)], [("in",100000),("out",-6500)]]
        lab.validate(*example)
        for key, fixture in ((0,lab.EVENTS[:-1]), (0,lab.EVENTS+lab.EVENTS[:1]),
                             (1,{**lab.BALANCES,"PAMM":0}), (2,[]), (3,[])):
            with self.assertRaises(RuntimeError):
                lab.validate(*example[:key],fixture,*example[key+1:])

    def test_documents(self):
        with tempfile.TemporaryDirectory() as root:
            p=Path(root)
            for k in "abc":
                (p/k).write_bytes(b"x")
            manifest = dict.fromkeys("abc",lab.hashlib.sha256(b"x").hexdigest())
            lab.check_files(p,manifest)
            (p/"b").write_bytes(b"y")
            with self.assertRaises(RuntimeError):
                lab.check_files(p,manifest)
            (p/"b").unlink()
            (p/"b").symlink_to(p/"a")
            with self.assertRaises(RuntimeError):
                lab.check_files(p,manifest)

    def test_no_live_target(self):
        with patch.object(lab.os,"geteuid",return_value=0):
            with self.assertRaises(RuntimeError):
                lab.exercise({})
        instance=object.__new__(lab.Sandbox)
        instance.active=Path("/tmp/unused")
        with self.assertRaises(RuntimeError):
            instance.start("target")

    def test_replay_before_writer(self):
        node = object.__new__(lab.Sandbox)
        with patch.object(node,"sql",side_effect=["t","f","off"]), patch.object(lab.time,"sleep") as delay:
            node.wait_for_writer()
            delay.assert_called_once()
        with patch.object(node,"sql",side_effect=["f","on"]), self.assertRaises(RuntimeError):
            node.wait_for_writer()
        with patch.object(node,"sql",return_value="t"), patch.object(lab.time,"monotonic",side_effect=[0,31]), self.assertRaises(RuntimeError):
            node.wait_for_writer()

    def test_offline(self):
        unit=(scripts.parent/"systemd/money-disaster-lab.service").read_text()
        for field in ("PrivateNetwork=yes","RestrictAddressFamilies=AF_UNIX","PrivateTmp=yes",
                      "PrivateIPC=yes","NoNewPrivileges=yes","ProtectSystem=strict","StateDirectoryMode=0700"):
            self.assertIn(field, unit)
        self.assertNotIn("EnvironmentFile=",unit)


@override_settings(STAFF_ACCESS_ENFORCED=True)
class ScreenTests(TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)
        for field in ("STATE","DRAFT"):
            obj=patch.object(dr,field,self.path)
            obj.start()
            self.addCleanup(obj.stop)
        settings=override_settings(BACKUP_METADATA_PATH=self.temp.name)
        settings.enable()
        self.addCleanup(settings.disable)
        self.url=reverse("admin:money_recovery_center")
        self.save=reverse("admin:money_disaster_targets")
        self.data=dict(revision=0,rto=60,rpo=5)
        self.owner=employee()
        OwnerRoot.objects.create(user=self.owner, established_by='synthetic')
        self.login(self.owner)

    def login(self,user):
        self.client.force_login(user)
        _set_2fa_verified(self.client)

    def report(self,**extra):
        row=dict(version=1,at=timezone.now().isoformat(),checks=dict.fromkeys(dr.STEPS,True),
                 ok=True,rpo=3,rto=5)
        (self.path/"last.json").write_text(json.dumps({**row,**extra}))

    def test_view_and_blank_defaults(self):
        page=self.client.get(self.url)
        self.assertContains(page,"Laboratorio de recuperación ante desastres")
        self.assertContains(page,"Sin aprobar")
        self.assertContains(page,"Guardar borrador")
        self.assertContains(page,"Sin definir",count=2)
        self.assertIn("no-store",page["Cache-Control"])
        self.assertFalse((self.path/"draft.json").exists())
        self.assertEqual(self.client.get(self.save).status_code,405)

    def test_staff_read_only(self):
        self.login(employee("can_view_ops"))
        self.assertNotContains(self.client.get(self.url),"Guardar borrador")
        self.assertEqual(self.client.post(self.save,self.data).status_code,403)
        self.assertFalse((self.path/"draft.json").exists())

    def test_requires_2fa(self):
        self.client.logout()
        self.client.force_login(self.owner)
        self.assertIn(self.client.post(self.save,self.data).status_code,[302,403])
        self.assertFalse((self.path/"draft.json").exists())

    def test_csrf(self):
        self.client=Client(enforce_csrf_checks=True)
        self.login(self.owner)
        self.assertEqual(self.client.post(self.save,self.data).status_code,403)

    def test_save_conflict_and_clear(self):
        r=self.client.post(self.save,self.data)
        self.assertEqual(r.status_code,302)
        self.assertTrue(r.url.endswith("#desastres"))
        self.assertEqual(dr.draft(),dict(revision=1,rto=60,rpo=5))
        self.assertEqual(self.client.post(self.save,self.data).status_code,409)
        self.assertEqual(self.client.post(self.save,dict(revision=1,rto="",rpo="")).status_code,302)
        self.assertEqual(dr.draft(),dict(revision=2,rto=None,rpo=None))

    def test_invalid_rejected(self):
        for params in ({"rpo":-1},{"rto":0},{"rto":10081},{"approved":1},{"rpo":[2,3]}):
            self.assertEqual(self.client.post(self.save,{**self.data,**params}).status_code,400)
        self.assertFalse((self.path/"draft.json").exists())

    def test_current_and_limits(self):
        self.report()
        self.assertContains(self.client.get(self.url),"8 controles superados")
        self.assertEqual(self.client.post(self.save,{**self.data,"rpo":0}).status_code,302)
        self.assertContains(self.client.get(self.url),"Fuera del objetivo de prueba")

    def test_expiry(self):
        self.report(at=(timezone.now()-timedelta(days=9)).isoformat())
        self.assertContains(self.client.get(self.url),"Ensayo vencido")

    def test_corrupt(self):
        for data in ({"checks":{}},{"ok":False},{"rpo":False},{"rto":-1},
                     {"at":(timezone.now()+timedelta(hours=1)).isoformat()}):
            self.report(**data)
            self.assertNotContains(self.client.get(self.url),"8 controles superados")
        (self.path/"draft.json").write_text('{"rto":"wrong"}')
        self.assertEqual(self.client.post(self.save,self.data).status_code,503)
