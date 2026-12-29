import tempfile
import uuid
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib import admin
from django.core.management import call_command, CommandError
from django.db import transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.client import RequestFactory
from django.urls import reverse
from django.utils import timezone
from simulator import audit, broker_audit, retention as r
from simulator.models import AuditLog, BrokerAuditEvent, AuditSnapshot, AuditBatch, AuditRetry, AuditActivity
from simulator.tasks import cleanup_audit_log_task
from .factories import make_user, make_account
from .test_staff_access import employee
from .test_staff_2fa_enforcement import _make_totp_device, _set_2fa_verified


def event(old=32, **kw):
    return AuditLog.objects.create(event_type="withdrawal.first_approved", created_at=timezone.now()-timedelta(days=old),
                                   action="test only", **kw)


def approve(stream="user", days=30):
    r.change_policy(stream, 1, days, "Prueba", 0, "propose")
    r.change_policy(stream, 2, days, "Prueba", 1, "approve")


def authorize(batch):
    r.authorize_retirement(batch.pk, 1, "Caso 001", False)
    r.authorize_retirement(batch.pk, 2, "Caso 001", True)


def archive():
    approve()
    event()
    r.archive("user")
    return AuditBatch.objects.get()


class Archive(TestCase):
    def test_schedule_defaults_to_preservation(self):
        item = event(800)
        for days in (-30, 0, 1, 30):
            self.assertEqual(cleanup_audit_log_task.run(days)["deleted"], 0)
        self.assertTrue(AuditLog.objects.filter(pk=item.pk).exists())
        self.assertFalse(AuditBatch.objects.exists())

    def test_policy_dual_and_stale(self):
        with self.assertRaises(ValueError):
            r.change_policy("user", 1, 0, "Motivo", 0, "propose")
        r.change_policy("user", 1, 30, "Motivo", 0, "propose")
        for user, days, revision in ((1,30,1), (2,31,1), (2,30,0)):
            with self.assertRaises(ValueError):
                r.change_policy("user", user, days, "Prueba", revision, "approve")
        self.assertEqual(r.archive("user"), 0)

    def test_boundary_no_double_entry(self):
        approve()
        with patch("django.utils.timezone.now", return_value=timezone.now()):
            for age in (29,30,31,90):
                event(age, detail={"age":age})
            self.assertEqual(cleanup_audit_log_task.run(0)["archived"], 2)
            self.assertEqual(r.cycle()["archived"], 0)
            self.assertEqual(AuditLog.objects.count(), 4)
            self.assertEqual([x.payload["detail"]["age"] for x in r.read_batch(AuditBatch.objects.get())], [31,90])

    def test_broker_independent_and_never_retired(self):
        ev = broker_audit.record_event(event_type="test", severity="INFO", category="RISK",
                                       actor_type="SYSTEM", description="Prueba", correlation_id=uuid.uuid4())
        BrokerAuditEvent.objects.filter(pk=ev.pk).update(timestamp=timezone.now()-timedelta(days=50))
        approve()
        self.assertEqual(r.cycle()["archived"],0)
        approve("broker")
        self.assertEqual(r.cycle()["archived"],1)
        batch = AuditBatch.objects.get()
        with self.assertRaises(AuditBatch.DoesNotExist):
            authorize(batch)
        self.assertEqual(r.read_batch(batch)[0].payload["event_id"], str(ev.event_id))

    def test_write_failure_never_rotates(self):
        approve()
        event()
        with patch.object(AuditSnapshot.objects, "bulk_create", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                cleanup_audit_log_task.run()
        self.assertEqual(AuditLog.objects.count(), 1)
        self.assertFalse(AuditBatch.objects.exists())
        self.assertEqual(r.health()["last"].error, "OSError")
        self.assertEqual(r.cycle()["archived"], 1)

    def test_hold_and_two_independent_signatures(self):
        b = archive()
        row = AuditLog.objects.get()
        token = r.export_batch(b)
        with self.assertRaises(ValueError):
            r.retire(token)
        r.authorize_retirement(b.pk,1,"Caso 1",False)
        with self.assertRaises(ValueError):
            r.authorize_retirement(b.pk,1,"Caso 1",True)
        r.authorize_retirement(b.pk,2,"Caso 1",True)
        r.hold("user",row.pk,1,"Reserva")
        with self.assertRaises(ValueError):
            r.retire(token)
        with self.assertRaises(ValueError):
            r.hold("user",row.pk,1,"Soltar",True)
        r.hold("user",row.pk,2,"Soltar",True)
        self.assertEqual(r.retire(token), 1)
        self.assertEqual(AuditSnapshot.objects.count(),1)
        with self.assertRaises(ValueError):
            r.retire(token)

    def test_changed_source_aborts_rotation(self):
        b = archive()
        authorize(b)
        AuditLog.objects.update(action="different")
        with self.assertRaises(ValueError):
            r.retire(r.export_batch(b))
        self.assertEqual(AuditLog.objects.count(),1)

    def test_changed_policy_invalidates_authorization(self):
        b = archive()
        authorize(b)
        r.change_policy("user", 2, 0, "Pausar", 2, "pause")
        with self.assertRaises(ValueError):
            r.retire(r.export_batch(b))

    def test_restore_is_idempotent_and_does_not_recreate_source(self):
        b = archive()
        token = r.export_batch(b)
        authorize(b)
        r.retire(token)
        AuditSnapshot.objects.all().delete()
        with self.assertRaises(ValueError):
            r.read_batch(b)
        r.restore(token)
        r.restore(token)
        self.assertEqual(AuditSnapshot.objects.count(),1)
        self.assertEqual(AuditLog.objects.count(),0)
        self.assertTrue(AuditBatch.objects.get().retired)

    def test_corruption_stops_reads(self):
        b = archive()
        token = r.export_batch(b)
        AuditSnapshot.objects.update(payload={})
        with self.assertRaises(ValueError):
            r.export_batch(b)
        r.restore(token)
        self.assertEqual(r.read_batch(b)[0].payload["action"], "test only")

    def test_signed_file_and_truncation(self):
        b = archive()
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp).resolve()/"lote"
            def cmd(op):
                call_command("audit_archive",op, "--file",str(file),"--batch",str(b.pk),
                             "--confirm",str(b.pk),stdout=StringIO())
            cmd("export")
            cmd("verify")
            with self.assertRaises(CommandError):
                cmd("export")
            AuditSnapshot.objects.all().delete()
            cmd("restore")
            self.assertEqual(AuditSnapshot.objects.count(),1)
            file.write_text(file.read_text()[:-6])
            with self.assertRaises(CommandError):
                cmd("restore")
            self.assertEqual(AuditLog.objects.count(),1)

    def test_retry_only_writes_log(self):
        u=make_user()
        req=RequestFactory().get("/test/")
        req.user=u
        with patch.object(AuditLog.objects,"create",side_effect=RuntimeError("test only")):
            audit.log_audit(req,"test","acción",detail={"n":4})
        created=AuditRetry.objects.get().created
        self.assertEqual(r.recover(),1)
        self.assertEqual(r.recover(),0)
        item=AuditLog.objects.get()
        self.assertEqual((item.user_id,item.created_at,item.detail),(u.pk,created,{"n":4}))

    def test_failed_transaction_cannot_replay_rolled_back_action(self):
        with self.assertRaises(ValueError):
            with transaction.atomic():
                with patch.object(AuditLog.objects,"create",side_effect=RuntimeError("test only")):
                    audit.log_audit(None,"test","acción")
                raise ValueError()
        self.assertFalse(AuditRetry.objects.exists())

    def test_broker_retry_preserves_timestamp_and_reference(self):
        ref=uuid.uuid4()
        with patch.object(BrokerAuditEvent.objects,"create",side_effect=RuntimeError("test only")):
            broker_audit.record_event(event_type="test", severity="INFO", category="ADMIN",
                                      actor_type="STAFF",description="Prueba",correlation_id=ref)
        ticket=AuditRetry.objects.get()
        self.assertEqual(r.recover(),1)
        ev=BrokerAuditEvent.objects.get()
        self.assertEqual((ev.timestamp,ev.correlation_id),(ticket.created,ref))

    def test_retry_limit(self):
        AuditRetry.objects.create(stream="user",attempts=4,payload={"bad":True},error="offline")
        self.assertEqual(r.recover(),0)
        self.assertEqual(r.health()["failed"],1)
        self.assertEqual(r.recover(),0)


@override_settings(STAFF_ACCESS_ENFORCED=True)
class Panel(TestCase):
    def setUp(self):
        self.url=reverse("admin:simulator_audit_center")
        self.viewer=employee("view_auditlog","view_brokerauditevent")
        self.admin=make_user(is_superuser=True,is_staff=True)
        _make_totp_device(self.admin)

    def login(self, user):
        self.client.force_login(user)
        _set_2fa_verified(self.client)

    def test_admin_navigation(self):
        self.login(self.admin)
        self.assertContains(self.client.get(reverse("admin:index")),self.url)
        for name in ("auditlog","brokerauditevent"):
            response=self.client.get(reverse("admin:simulator_"+name+"_changelist"))
            self.assertContains(response,self.url)
            self.assertNotContains(response,"delete_selected")
        self.assertContains(self.client.get(self.url),"Historial de operaciones")

    def test_auditlog_not_deletable(self):
        self.login(self.admin)
        item=event()
        self.assertEqual(self.client.post(reverse("admin:simulator_auditlog_delete",args=[item.pk]),
                                          {"post":"yes"}).status_code,403)
        self.assertTrue(AuditLog.objects.filter(pk=item.pk).exists())

    def test_dual_permissions_and_totp(self):
        self.assertEqual(self.client.get(self.url).status_code,302)
        self.login(employee("view_auditlog"))
        self.assertEqual(self.client.get(self.url).status_code,403)
        self.client.logout()
        self.client.force_login(self.viewer)
        self.assertIn(self.client.get(self.url).status_code,(302,403))
        _set_2fa_verified(self.client)
        self.assertEqual(self.client.get(self.url).status_code,200)
        for op in ("hold","propose","csv","retry"):
            self.assertEqual(self.client.post(self.url, {"action":op}).status_code,403)

    def test_scopes_and_links(self):
        self.login(self.viewer)
        for kind in ("ECN","DEMO","CHALLENGE",None):
            event(account=make_account(account_type=kind) if kind else None, request_id="r-"+str(kind))
        for scope,ref in (("real","ECN"),("demo","DEMO"),("prop","CHALLENGE"),("general","None")):
            out=self.client.get(self.url,{"scope":scope})
            self.assertEqual([row["request_id"] for row in out.context["rows"]],["r-"+ref])
        self.assertEqual(self.client.get(self.url,{"scope":"invalid"}).status_code,400)

    def test_signed_archive_search_and_csv(self):
        self.login(self.admin)
        approve()
        event(detail={"withdrawal_id":23,"secret":"should-never-show"},request_id="=formula")
        r.cycle()
        for section in ("","archive","active"):
            out=self.client.get(self.url,{"ref":"retiro:23","section":section})
            self.assertEqual(len(out.context["rows"]),1)
            self.assertNotContains(out,"should-never-show")
        out=self.client.post(self.url+"?ref=retiro:23",{"action":"csv"})
        self.assertContains(out,"'=formula")
        self.assertNotContains(out,"should-never-show")
        self.assertTrue(AuditActivity.objects.filter(action="csv",actor=self.admin.pk).exists())
        b=AuditBatch.objects.get()
        authorize(b)
        r.retire(r.export_batch(b))
        self.assertEqual(len(self.client.get(self.url,{"ref":"retiro:23"}).context["rows"]),1)

    def test_ops_summary(self):
        from django.template import Template, RequestContext
        tpl=Template("{% load retention_tags %}{% audit_health as a %}{{ a.active }}")
        for route in ("ops_panel","crm_metrics"):
            req=RequestFactory().get(reverse("simulator:"+route))
            req.user=self.viewer
            req.session={"2fa_verified":True}
            self.assertEqual(tpl.render(RequestContext(req)),"0")
            req.user=employee()
            self.assertEqual(tpl.render(RequestContext(req)),"")

    def test_proposal_through_admin(self):
        self.login(self.admin)
        data=dict(stream="user",action="propose",revision=0,days=30,reason="Prueba 36")
        self.assertEqual(self.client.post(self.url,data).status_code,302)
        data.update(action="approve",revision=1)
        self.assertEqual(self.client.post(self.url,data).status_code,400)
        other=employee("view_auditlog","view_brokerauditevent","manage_audit_center")
        self.login(other)
        self.assertEqual(self.client.post(self.url,data).status_code,302)
        self.assertEqual(r.health()["active"],1)



class TwoWorkers(TransactionTestCase):
    def test_same_batch_and_retry_under_concurrency(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connection, connections
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL row locks")
        approve()
        event()
        r.AuditRetry.objects.create(stream="user",payload={"event_type":"mock","action":"test"},error="test")
        def run(fn):
            barrier=Barrier(2)
            def worker():
                try:
                    barrier.wait(timeout=8)
                    return fn()
                finally:
                    connections.close_all()
            with ThreadPoolExecutor(max_workers=2) as pool:
                return sorted(f.result(timeout=20) for f in [pool.submit(worker),pool.submit(worker)])
        self.assertEqual(run(lambda:r.archive("user")), [0,1])
        self.assertEqual(run(r.recover), [0,1])
        self.assertEqual(AuditLog.objects.filter(event_type="mock").count(),1)
        self.assertEqual(AuditSnapshot.objects.count(),1)


class PreservedLinks(TestCase):
    def test_no_rotation_of_active_risk_evidence(self):
        approve()
        event()
        AuditLog.objects.update(event_type="risk.panel.review")
        r.archive("user")
        b=AuditBatch.objects.get()
        authorize(b)
        with self.assertRaises(ValueError):
            r.retire(r.export_batch(b))
        self.assertEqual(AuditLog.objects.count(),1)

    def test_direct_write_retry(self):
        with patch.object(AuditLog, "save", side_effect=RuntimeError("test only")):
            with self.assertRaises(RuntimeError):
                event()
        self.assertEqual(AuditRetry.objects.count(),1)
        self.assertEqual(r.recover(),1)

    @override_settings(STAFF_ACCESS_ENFORCED=True)
    def test_signature_stays_pending_and_separate_from_payment(self):
        from decimal import Decimal
        from simulator.tests import test_staff_access as f
        actor=f.employee(f.policy.FIRST)
        customer=make_user()
        wallet=f.make_wallet(customer,initial_balance=Decimal("3000"))
        wr=f._make_pending_wr(customer,wallet,"1500")
        self.client.force_login(actor)
        _set_2fa_verified(self.client)
        with patch("simulator.luma_withdrawals.requests.post") as send:
            self.client.post(reverse("admin:simulator_withdrawalrequest_changelist"),
                {"action":"first_approve_withdrawals","_selected_action":[wr.pk],"index":"0"})
            send.assert_not_called()
        row=AuditLog.objects.get(event_type=audit.EV_WITHDRAW_FIRST_APPROVED)
        approve()
        with patch("django.utils.timezone.now",return_value=row.created_at+timedelta(days=31)):
            r.cycle()
        snapshot=AuditSnapshot.objects.get(source_id=row.pk,stream="user")
        self.assertEqual(r.checked(snapshot)["detail"]["withdrawal_id"],wr.pk)
        wr.refresh_from_db()
        self.assertEqual(wr.first_approved_by_id,actor.pk)
        self.assertIsNone(wr.second_approved_by_id)
        self.assertEqual(wr.status,f.WithdrawalRequest.STATUS_PENDING)
        self.assertFalse(f.PayoutAttempt.objects.filter(withdrawal_request=wr).exists())
