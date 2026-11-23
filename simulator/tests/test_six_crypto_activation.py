from unittest.mock import patch
from django.test import TestCase, override_settings
from market_data.expansion_catalog import CRYPTO_ADDITIONS, FX_CROSSES
from market_data.symbol_specs import allowed_symbols
from simulator.tests import test_sixteen_instruments as batch
from simulator import crypto_runtime

@override_settings(WATCHLIST_SIXTEEN_ENABLED=False, CRYPTO_SIX_ENABLED=True)
class SixCryptoActivationTests(TestCase):
    open=batch.SixteenIntegrationTests.open
    close=batch.SixteenIntegrationTests.close
    total=batch.SixteenIntegrationTests.total
    quote=batch.SixteenIntegrationTests.quote
    def setUp(self):
        batch.SixteenIntegrationTests.setUp(self)
        p=patch.object(batch,'cases',return_value=[(s,v[5],v[2]*2) for s,v in CRYPTO_ADDITIONS.items()])
        p.start();self.addCleanup(p.stop)
    test_buy_sell_open_close_and_accounting=batch.SixteenIntegrationTests.test_buy_sell_open_close_and_accounting_for_every_symbol
    test_margin_and_no_overdraft=batch.SixteenIntegrationTests.test_margin_available_with_small_balance_and_no_overdraft
    test_pending_orders_once=batch.SixteenIntegrationTests.test_pending_orders_once_for_all_symbols
    test_dynamic_and_stale=batch.SixteenIntegrationTests.test_dynamic_width_and_stale_quotes_for_all_symbols
    test_old_sol_unchanged=batch.SixteenIntegrationTests.test_old_sol_keeps_contract_and_no_closing_fee
    def test_selective_terms_and_observer_hidden(self):
        from simulator.observer_quotes import enabled, consultation_only
        with patch.dict('os.environ',{'MONEY_CRYPTO_QUOTE_OBSERVER':'1'}):
            self.assertFalse(enabled());self.assertFalse(consultation_only('SOLUSD'))
        for s,v in CRYPTO_ADDITIONS.items():
            terms=crypto_runtime.opening_terms(self.account,s)
            self.assertEqual(terms.version,6)
            spec=crypto_runtime.order_spec(self.account,s)
            self.assertEqual(spec.contract_size,v[0]);self.assertEqual(spec.max_leverage,v[1])
        for s in FX_CROSSES:self.assertIsNone(crypto_runtime.opening_terms(self.account,s))

    def test_mobile_desktop_normal_catalog(self):
        import json
        from django.urls import reverse
        from .test_pre_vps_polish_03c2_3_mobile_symbol_selector import IPHONE_UA
        self.client.force_login(self.account.user)
        for route,ua in [('dashboard_account',IPHONE_UA),('dashboard_v2_account','Desktop')]:
            response=self.client.get(reverse('simulator:'+route,args=[self.account.pk]),HTTP_USER_AGENT=ua)
            self.assertEqual(response.status_code,200)
            contracts=json.loads(response.context['contract_size_json'])
            for s,v in CRYPTO_ADDITIONS.items(): self.assertEqual(contracts[s],v[0])
            self.assertNotContains(response,'data-observer-url')
