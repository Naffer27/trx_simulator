"""Traffic reporting tests use synthetic counters and staff fixtures only."""
from pathlib import Path
import json
import tempfile
import time
from unittest.mock import patch
from django.test import TestCase, SimpleTestCase, override_settings
from django.urls import reverse
from simulator import ddos
from simulator.models import OwnerRoot
from simulator.ratelimit import rate_peek
from .test_staff_access import employee
from .test_staff_2fa_enforcement import _set_2fa_verified


def synthetic():
    stamp = int(time.time())
    return dict(schema=1, updated=stamp, started=stamp-30, last=stamp,
                minutes={str(stamp//60):dict(total=28, money=14, charts=14, api=20,
                         auth=8, observe=3, errors=5, money_edge=12, charts_edge=14)})


class Traffic(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/'summary.json'
        m = patch.object(ddos, 'SUMMARY', self.path)
        m.start()
        self.addCleanup(m.stop)

    def test_missing_not_false_zero(self):
        self.assertEqual(ddos.snapshot()['state'],'waiting')
        self.assertNotIn('counters', ddos.snapshot())

    def test_malformed(self):
        for raw in ('','null','[]','{}','{','!'*18000):
            self.path.write_text(raw)
            self.assertEqual(ddos.snapshot()['state'],'invalid')

    def test_stale(self):
        data=synthetic()
        for key in ('started','last','updated'):
            data[key]-=35
        self.path.write_text(json.dumps(data))
        self.assertEqual(ddos.snapshot()['state'],'stale')

    def test_unexpected_values(self):
        for key,value in [('ip',1),('auth',100),('web',-2),('errors',{}),('charts_edge',18)]:
            data=synthetic()
            next(iter(data['minutes'].values()))[key]=value
            self.path.write_text(json.dumps(data))
            self.assertEqual(ddos.snapshot()['state'],'invalid')

    def test_aggregate(self):
        self.path.write_text(json.dumps(synthetic()))
        out=ddos.snapshot()
        self.assertEqual(out['state'],'attention')
        self.assertEqual(out['counters']['total'],28)
        self.assertEqual(len(out['issues']),2)
        self.assertEqual(len(out['trend']),15)
        self.assertEqual(out['sites'][0]['status'],'Origen mixto')
        self.assertEqual(out['sites'][1]['edge'],14)

    def test_empty(self):
        data=synthetic()
        data.update(last=None,minutes={})
        self.path.write_text(json.dumps(data))
        self.assertEqual(ddos.snapshot()['state'],'empty')


@override_settings(STAFF_ACCESS_ENFORCED=True)
class SurfaceTests(TestCase):
    def setUp(self):
        self.panel=reverse('admin:money_ddos_center')

    def login(self, user):
        self.client.force_login(user)
        _set_2fa_verified(self.client)

    def test_anonymous(self):
        self.assertEqual(self.client.get(self.panel).status_code,302)

    def test_staff_without_ops(self):
        self.login(employee())
        with patch.object(ddos,'snapshot') as fn:
            self.assertEqual(self.client.get(self.panel).status_code,403)
            fn.assert_not_called()

    def test_challenge(self):
        self.client.force_login(employee('can_view_ops'))
        self.assertRedirects(self.client.get(self.panel), reverse("simulator:totp_verify"),
                             fetch_redirect_response=False)

    def test_no_post(self):
        self.login(employee('can_view_ops'))
        self.assertEqual(self.client.post(self.panel).status_code,405)

    def test_index_and_center(self):
        self.login(employee('can_view_ops'))
        self.assertContains(self.client.get(reverse('admin:index')), self.panel)
        with patch.object(ddos,'snapshot',return_value=ddos._report(synthetic(),int(time.time()))):
            r=self.client.get(self.panel)
        self.assertContains(r,'Centro de Protección DDoS')
        self.assertContains(r,'Origen mixto')
        self.assertIn('no-store',r.get('Cache-Control',''))

    def test_ops(self):
        self.login(employee('can_view_ops'))
        with patch.object(ddos,'snapshot',return_value={'state':'waiting','label':'Sin conexión al monitor'}):
            r=self.client.get(reverse("simulator:ops_panel"))
        self.assertContains(r,self.panel)
        self.assertContains(r,'Sin conexión al monitor')

    def test_metrics(self):
        u=employee()
        OwnerRoot.objects.create(user=u,established_by='test-ddos')
        self.login(u)
        with patch.object(ddos,'snapshot',return_value=ddos._report(synthetic(),int(time.time()))):
            r=self.client.get(reverse("simulator:crm_metrics"))
            self.assertContains(r,self.panel)
            self.assertContains(r,'Solicitudes por grupo')
            self.assertNotContains(self.client.get(reverse("simulator:crm_metrics")+'?format=csv'),self.panel)

    def test_form_and_health_independent(self):
        from uuid import uuid4
        address="2001:db8::"+uuid4().hex[:4]
        self.assertEqual(self.client.get('/login/',REMOTE_ADDR=address).status_code,200)
        self.assertEqual(self.client.get('/api/health/',REMOTE_ADDR=address).status_code,200)
        self.assertEqual(rate_peek("login:"+address),0)
        self.assertEqual(rate_peek("login_form:"+address),1)
