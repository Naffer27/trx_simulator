from threading import Barrier, Thread
from cryptography.fernet import Fernet
from django.db import connection
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from simulator.models import KYCProfile
from simulator.aml_models import ComplianceAlert, DueDiligence, ComplianceEntry
from simulator.tests.factories import make_user
from simulator.tests.test_aml import declaration, staff_login


@override_settings(APP_ENV="development", RESIDENCE_TEST_KEY=Fernet.generate_key())
class ConcurrentChecks(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL row locks")
        self.owner = make_user()
        self.profile = KYCProfile.objects.create(user=self.owner,status="approved",country="ES")

    def race(self, clients, url, fields):
        barrier = Barrier(2)
        results = []

        def send(client):
            try:
                barrier.wait(timeout=10)
                results.append(client.post(url, fields).status_code)
            except Exception as err:
                results.append(type(err).__name__)
            finally:
                connection.close()

        threads = [Thread(target=send,args=(client,)) for client in clients]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        return results

    def test_double_submission(self):
        clients = [Client(),Client()]
        for client in clients:
            client.force_login(self.owner)
        url = reverse("simulator:kyc")+"?paso=cumplimiento"
        self.assertEqual(self.race(clients,url,declaration(pep="yes")),[302,302])
        self.assertEqual(DueDiligence.objects.count(),1)
        self.assertEqual(ComplianceAlert.objects.count(),1)

    def test_concurrent_reviewers(self):
        alert = ComplianceAlert.objects.create(user=self.owner,rule="pep",source="test")
        clients = [Client(),Client()]
        for client in clients:
            staff_login(client,make_user(is_staff=True))
        url = reverse("admin:simulator_compliancealert_change",args=[alert.pk])
        result = self.race(clients,url,dict(revision=0,reason="Revisión ficticia",state="check"))
        self.assertCountEqual(result,[302,409])
        self.assertEqual(ComplianceEntry.objects.count(),1)
