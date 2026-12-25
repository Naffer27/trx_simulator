from decimal import Decimal
from django.test import TransactionTestCase,override_settings
from simulator.tests.test_book06i_canary_preconditions_e2e import _seed_price,_clear_price,_provider,_consumer,_first_error,_run,make_account
from simulator.models import DealingDeskDecision,RoutingDecision,Position,LiquidityDecision,TraderScore
from simulator.broker_risk import _resolve_broker_exposure_for_validation
from simulator.ops_book_flow import build_book_flow
from itertools import product

class Tramos(TransactionTestCase):
    pass

def caso(merge,primero,segundo):
    @override_settings(ROUTING_ENGINE_ENABLED=True,LIQUIDITY_ENGINE_ENABLED=True,DEALING_DESK_EXPOSURE_ENABLED=False)
    def probar(self):
        a=make_account(account_type="DEMO",tier=None,balance=Decimal("100000"),netting_mode=merge)
        _provider()
        _seed_price("BTCUSD",63000.0)
        self.addCleanup(_clear_price,'BTCUSD')
        s=TraderScore.objects.create(account=a,routing_profile="INTERNAL")
        c=_consumer(a.pk,netting_mode=merge)
        c.account["account_type"]="DEMO"
        for qty,flag in ((0.2,primero),(0.1,segundo)):
            s.routing_profile="HEDGE_CANDIDATE" if flag else "INTERNAL"
            s.save(update_fields=['routing_profile'])
            _run(c._order_new({"symbol":"BTCUSD","side":"buy","qty":qty}))
            self.assertIsNone(_first_error(c))
        base=_resolve_broker_exposure_for_validation(a.pk,risk_scope='demo')
        with override_settings(DEALING_DESK_EXPOSURE_ENABLED=True,DEALING_DESK_EXPOSURE_ACCOUNT_IDS=frozenset({a.pk})):
            ajustada=_resolve_broker_exposure_for_validation(a.pk,risk_scope='demo')
        self.assertEqual(base.gross_quantity,Decimal("0.30"))
        self.assertEqual(Position.objects.count(),1 if merge else 2)
        self.assertEqual(list(DealingDeskDecision.objects.order_by('pk').values_list('is_simulated_hedge',flat=True)),[primero,segundo])
        self.assertTrue(all(x.book=="INTERNAL" and not x.external_reference for x in RoutingDecision.objects.all()))
        f=build_book_flow([a.pk])
        self.assertEqual(f["decisions_b"],2)
        residual=(0 if primero else 2)+(0 if segundo else 1)
        correcto=Decimal(residual)/10
        self.assertEqual(ajustada.gross_quantity,correcto)
        self.assertEqual(f['hedges_simulated'],int(primero)+int(segundo))
        self.assertEqual(f['liquidity']['evaluations'],2)
        self.assertEqual(_resolve_broker_exposure_for_validation(a.pk,risk_scope='demo').gross_quantity,
                         Decimal("0.30"))
    return probar
for args in product((False,True),repeat=3):
    setattr(Tramos,"test_"+"".join(str(int(x)) for x in args),caso(*args))
