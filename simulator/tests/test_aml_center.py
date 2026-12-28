"""Synthetic only. The checks use no remote catalogue or real wallets."""
import hashlib
from datetime import timedelta
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client, override_settings
from django.urls import reverse
from django.utils import timezone

from simulator import aml, aml_screening as screen
from simulator.aml_models import AMLSource, AMLProposal, AMLCheck, ComplianceAlert as Alert
from simulator.models import OwnerRoot
from simulator.tests import test_aml as fixture
from simulator.tests.factories import make_user

HEADER = b"id,name,aliases,birth,country,document\n"
CSV = HEADER + b"F1,Persona distinta,Alias ficticio,1970-02-01,CO,ABC123\n"


def sources(*, hit=False, version="1"):
    for kind in ("pep", "sanctions"):
        raw = CSV.replace(b"distinta", b"de ensayo" if hit else b"distinta")
        digest = hashlib.sha256(raw + (kind + version).encode()).hexdigest()
        today = timezone.localdate()
        AMLSource.objects.create(
            kind=kind, authority=kind.upper(), version=version, digest=digest, records=1,
            issued=today, valid_until=today+timedelta(days=60), approved=timezone.now(),
            author_id=2001, approver_id=2002, payload=aml.encrypt("aml-list:"+digest, screen.parse(raw)))


@override_settings(APP_ENV="development", RESIDENCE_TEST_KEY=Fernet.generate_key())
class AMLCenter(TestCase):
    send = fixture.ComplianceChecks.send
    submit = fixture.ComplianceChecks.submit
    scan = fixture.ComplianceChecks.scan

    def setUp(self):
        fixture.ComplianceChecks.setUp(self)
        self.root = make_user(is_staff=True, is_superuser=True)
        self.center = reverse("admin:simulator_aml_center")
        self.why = "Estudio ficticio del cargo, patrimonio y origen de fondos."

    def actor(self, user=None):
        fixture.staff_login(self.client, user or self.staff)

    def prepare(self, hit=False, **kwargs):
        row = self.submit(**kwargs)
        sources(hit=hit)
        self.actor()
        self.assertEqual(self.client.post(self.view, {"action":"screen","revision":0}).status_code,302)
        self.decision.update(screening=AMLCheck.objects.get().pk)
        return row

    def sign(self, action="approve", **changes):
        p = AMLProposal.objects.get(status="pending")
        data = dict(proposal=p.pk, action=action, revision=p.revision, sign_reason=self.why)
        return self.client.post(self.view, {**data, **changes}).status_code

    def post(self, **kwargs):
        return self.client.post(self.view, {**self.decision, **kwargs}).status_code

    def test_catalogue_and_lab_permissions(self):
        self.assertEqual(self.client.get(self.center).status_code, 302)
        fixture.staff_login(self.client, self.staff, verified=False)
        self.assertIn(self.client.get(self.center).status_code,(302,403))
        self.actor()
        self.assertContains(self.client.get(self.center), "Correcto", count=6)
        self.assertEqual(self.client.post(self.center, {"action":"approve"}).status_code, 403)
        self.assertFalse(AMLCheck.objects.exists())
        self.assertFalse(Alert.objects.exists())

    def upload(self, raw=CSV, version="01"):
        return self.client.post(self.center, dict(
            action="upload", kind="sanctions", authority="CAT", version=version, issued=self.today,
            valid_until=self.today+timedelta(days=15), upload=SimpleUploadedFile("lab.csv",raw)))

    def test_separate_source_approval(self):
        self.actor(self.root)
        self.assertEqual(self.upload().status_code,302)
        item=AMLSource.objects.get()
        self.assertNotIn(b"Persona",bytes(item.payload))
        params=dict(action="approve", source=item.pk, confirm="yes", digest=item.digest)
        self.assertEqual(self.client.post(self.center,params).status_code,400)
        self.actor(make_user(is_staff=True,is_superuser=True))
        self.assertEqual(self.client.post(self.center,dict(params,digest="x")).status_code,400)
        self.assertEqual(self.client.post(self.center,params).status_code,302)
        self.assertEqual(self.client.post(self.center,params).status_code,400)
        self.assertFalse(screen.ready(screen.catalog()))
        self.assertContains(self.upload(),"ya están registrados")
        self.assertEqual(AMLSource.objects.count(),1)

    def test_bad_input(self):
        self.actor(self.root)
        for raw in (HEADER,CSV+CSV.splitlines(True)[1],CSV.replace(b",CO,",b",??,"),
                    CSV.replace(b"1970",b"2999"),b"not a list",HEADER+b"\xff",CSV+b"\0"):
            self.assertContains(self.upload(raw), "Archivo inválido")
        self.assertFalse(AMLSource.objects.exists())

    def test_matching_and_variants(self):
        self.assertTrue(all(ok for _,ok in screen.lab()))
        records=screen.parse(CSV)
        hit=screen.compare(records,"Distinta Persona","1999-01-01","ES","")
        self.assertIn("distinto",hit[0]["signals"])
        self.assertIn("nacimiento distinto",hit[0]["signals"])
        self.assertTrue(screen.compare(records,"Desconocido", "", "CO","abc-123"))
        self.assertFalse(screen.compare(records,"", "", "", ""))

    def test_missing_or_outdated_lists_never_clear(self):
        self.submit()
        self.actor()
        self.assertEqual(self.post(),400)
        self.client.post(self.view,dict(action="screen",revision=0))
        self.assertEqual(self.post(screening=AMLCheck.objects.get().pk),400)
        sources()
        screen.periodic()
        self.assertTrue(AMLCheck.objects.latest('pk').complete)
        AMLSource.objects.update(valid_until=self.today-timedelta(days=1))
        screen.periodic()
        check=AMLCheck.objects.latest('pk')
        self.assertFalse(check.complete)
        self.assertEqual(self.post(screening=check.pk),400)

    def test_independent_evidence_and_dated_checks(self):
        self.prepare()
        for kw in [dict(source=""),dict(sanctions_source=self.decision["source"]),
                   dict(sanctions_source=""),dict(sanctions_checked=""),dict(checked=""),
                   dict(sanctions_checked=self.today-timedelta(days=1)),
                   dict(sanctions_checked=self.today+timedelta(days=1)),dict(screening=999)]:
            self.assertEqual(self.post(**kw),400)
        self.assertEqual(self.post(),302)
        self.assertContains(self.client.get(self.view),"Revisión vigente")

    def test_pep_needs_enhanced_review(self):
        row=self.prepare(pep="yes")
        self.assertEqual(self.post(pep="match",risk="low",enhanced=self.why),400)
        self.assertEqual(self.post(pep="match",risk="high"),400)
        self.assertEqual(self.post(pep="match",risk="high",enhanced=self.why),400)
        self.assertEqual(self.post(pep="match",risk="high",enhanced=self.why,position="Ministra ficticia",
                                   territory="CO",dates="2019 a 2022"),302)
        self.assertEqual(self.sign(),403)
        self.actor(self.root)
        self.assertContains(self.client.get(self.view),"Confirmar decisión")
        self.assertEqual(self.sign(risk="low",sanctions="match"),302)
        row.refresh_from_db()
        self.assertEqual((row.risk,row.pep,row.sanctions,row.state),("high","match","negative","done"))
        self.assertEqual(row.entries.count(),2)

    def test_candidate_has_to_be_explained(self):
        self.prepare(hit=True)
        self.assertTrue(AMLCheck.objects.get().candidate)
        self.assertContains(self.client.get(self.view),"Referencia F1")
        self.assertEqual(self.post(),400)
        self.assertEqual(self.post(enhanced=self.why),302)
        self.assertEqual(self.post(enhanced=self.why),409)
        self.assertEqual(self.sign(action="cancel"),302)
        self.assertEqual(AMLProposal.objects.get().status,"cancelled")

    def test_confirmed_sanction_cannot_be_erased(self):
        row=self.prepare()
        self.assertEqual(self.post(sanctions="match"),400)
        self.assertEqual(self.post(sanctions="match",state="review"),302)
        alert=Alert.objects.get(rule="match")
        url=reverse("admin:simulator_compliancealert_change",args=[alert.pk])
        def act(t,rev):
            return self.client.post(url,dict(state=t,revision=rev,reason=self.why)).status_code
        self.assertEqual(act("check",0),302)
        self.assertEqual(act("closed",1),400)
        self.assertEqual(self.post(state="review",revision=1),400)
        self.assertEqual(self.post(state="update",revision=1,sanctions="pending"),400)
        self.assertEqual(self.post(revision=1,enhanced=self.why),302)
        self.assertEqual(act("closed",1),400)
        self.assertEqual(self.sign(),403)
        row.refresh_from_db()
        self.assertEqual(row.sanctions,"match")
        self.actor(self.root)
        self.assertEqual(self.sign(),302)
        self.assertEqual(act("closed",1),302)
        row.refresh_from_db()
        self.assertEqual(row.sanctions,"negative")
        self.assertEqual(row.entries.count(),3)
        self.assertNotIn(b"ficticio",bytes(AMLProposal.objects.get().payload))
        self.assertEqual(row.profile.status,"approved")

    def test_proposal_independent_and_rejection(self):
        self.prepare(pep="unsure")
        self.assertEqual(self.post(enhanced=self.why),302)
        self.actor(make_user(is_staff=True))
        self.assertEqual(self.sign(),403)
        self.actor(self.root)
        self.assertEqual(self.sign("reject",sign_reason=""),400)
        self.assertEqual(self.sign("reject"),302)
        self.assertEqual(AMLProposal.objects.get().status,"rejected")
        self.assertEqual(self.profile.declarations.get().state,"review")

    def test_country_change_invalidates_review(self):
        row=self.prepare()
        self.assertEqual(self.post(),302)
        self.profile.country="Chile"
        self.profile.save(update_fields=["country"])
        self.assertTrue(aml.can_update(row,self.today,self.profile))
        self.assertNotContains(self.client.get(self.view),"Revisión vigente")
        screen.periodic()
        screen.periodic()
        self.assertEqual(AMLCheck.objects.count(),2)
        self.assertFalse(AMLCheck.objects.latest("pk").complete)
        self.assertEqual(Alert.objects.filter(rule="review").count(),1)
        self.client.force_login(self.client_user)
        self.assertEqual(self.send(previous=row.pk).status_code,302)
        self.assertEqual(self.profile.declarations.first().country,"CL")

    def test_changed_catalogue_invalidates_proposal(self):
        self.prepare(hit=True)
        self.assertEqual(self.post(enhanced=self.why),302)
        sources(version="2")
        self.actor(self.root)
        self.assertEqual(self.sign(),400)
        screen.periodic()
        self.assertEqual(self.sign(),400)
        self.assertEqual(AMLCheck.objects.count(),2)
        self.assertEqual(self.sign("reject"),302)

    def test_due_does_not_reuse_approval(self):
        row=self.prepare()
        self.assertEqual(self.post(),302)
        later=self.today+timedelta(days=5)
        self.profile.declarations.update(next_check=later)
        with patch("simulator.aml_screening.timezone.localdate",side_effect=lambda v=None: v.date() if v else later), patch("simulator.aml_screening.timezone.now",return_value=timezone.now()+timedelta(days=5)):
            screen.periodic()
            screen.periodic()
            self.assertEqual(AMLCheck.objects.count(),2)
            self.assertTrue(Alert.objects.filter(rule="review").exists())
        row.refresh_from_db()
        self.assertEqual(row.entries.count(),1)

    def test_no_backfill(self):
        self.submit()
        sources()
        with self.captureOnCommitCallbacks(execute=True):
            self.scan()
        self.assertFalse(AMLCheck.objects.exists())
        self.assertFalse(Alert.objects.exists())

    def test_visible_to_authorized_reviewers(self):
        self.actor(self.root)
        OwnerRoot.objects.create(user=self.root,established_by="internal-test")
        for url in ["simulator:ops_panel","simulator:crm_metrics",
                    "admin:simulator_duediligence_changelist","admin:simulator_compliancealert_changelist"]:
            self.assertContains(self.client.get(reverse(url)),reverse("admin:simulator_aml_center"))

    def test_ties_open_signal(self):
        self.submit(ties="yes")
        self.assertTrue(Alert.objects.filter(rule="pep").exists())

    def test_staff_proposal_needs_superuser(self):
        self.actor()
        self.assertEqual(self.upload().status_code,302)
        item=AMLSource.objects.get()
        params=dict(action="approve", source=item.pk, confirm="yes", digest=item.digest)
        self.actor(make_user(is_staff=True))
        self.assertEqual(self.client.post(self.center,params).status_code,403)
        self.assertFalse(screen.catalog())
        self.actor(self.root)
        self.assertEqual(self.client.post(self.center,params).status_code,302)

    def test_broken_catalog_retries_without_clearing(self):
        self.prepare()
        sources(version="2")
        with patch("simulator.aml_screening.compare",side_effect=ValueError):
            screen.periodic()
            screen.periodic()
        self.assertEqual(AMLCheck.objects.count(),1)
        alert=Alert.objects.get(source__startswith="screen:error:")
        self.assertEqual(self.post(),400)
        self.assertEqual(self.client.get(self.center).context["metrics"]["errors"],1)
        screen.periodic()
        self.assertEqual(AMLCheck.objects.count(),2)
        self.assertEqual(self.post(screening=AMLCheck.objects.latest("pk").pk),302)
        url=reverse("admin:simulator_compliancealert_change",args=[alert.pk])
        for rev,step in enumerate(("check","closed")):
            self.assertEqual(self.client.post(url,dict(state=step,revision=rev,reason=self.why)).status_code,302)
        m=self.client.get(self.center).context["metrics"]
        self.assertIsNotNone(m["hours"])
        self.assertEqual(m["errors"],0)


from django.test import TransactionTestCase


@override_settings(APP_ENV="development", RESIDENCE_TEST_KEY=Fernet.generate_key())
class IndependentSignatures(TransactionTestCase):
    setUp=AMLCenter.setUp
    prepare=AMLCenter.prepare
    actor=AMLCenter.actor
    send=AMLCenter.send
    submit=AMLCenter.submit
    post=AMLCenter.post

    def test_concurrent_approvals(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connection, connections
        if connection.vendor!="postgresql":
            self.skipTest("Prueba de bloqueo en PostgreSQL")
        row=self.prepare(hit=True)
        self.assertEqual(self.post(enhanced=self.why),302)
        p=AMLProposal.objects.get()
        clients=[Client(),Client()]
        for client in clients:
            fixture.staff_login(client,make_user(is_staff=True,is_superuser=True))
        gate=Barrier(2, timeout=15)
        def approve(client):
            try:
                gate.wait()
                return client.post(self.view,dict(proposal=p.pk,action="approve",revision=p.revision,
                                                  sign_reason=self.why)).status_code
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sorted(workers.map(approve,clients)),[302,409])
        self.assertEqual(row.entries.count(),2)
        self.assertEqual(AMLProposal.objects.get().status,"approved")
