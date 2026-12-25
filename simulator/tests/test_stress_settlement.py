from decimal import Decimal as D
from unittest.mock import patch
from django.db import connection
from django.test import TestCase
from simulator.tests.factories import make_account,make_position
from simulator.tests.test_daemon_scan import _scan
from simulator.models import TradingAccount,Position,Trade,BrokerLedger,LedgerEntry
from simulator.broker_exposure import calculate_broker_exposure
from simulator.broker_pnl import calculate_broker_pnl
from simulator.book_b_reporting import ledger_trace
from simulator.financial_stress import Case, evaluate


class Salto(TestCase):
    def ensayo(self,compras,bid,ask,winners,gain,loss,feed=False):
        self.assertIn(connection.vendor, ('sqlite', 'postgresql'))
        self.assertFalse(TradingAccount.objects.exists())
        self.assertFalse(BrokerLedger.objects.exists())
        for i in range(10):
            a=make_account(account_type='DEMO',balance=D(100),stopout_level_snapshot=50,margin_call_level_snapshot=100)
            TradingAccount.objects.filter(pk=a.pk).update(leverage=500)
            make_position(a,side='BUY' if i<compras else 'SELL',qty=D('.10'),avg_price=D('1.1000'),tp=D('1.1150' if i<compras else '1.0850'))
        def snap(px):
            price=(D(px),'FRESH') if px else (None,'UNAVAILABLE')
            with patch('simulator.broker_exposure._resolve_symbol_prices',return_value={'EUR/USD':price}):
                return calculate_broker_exposure(risk_scope='demo')
        def scan(b,a):
            with patch('simulator.tasks._read_cached_price',return_value=(b,a)):return _scan()
        base=snap('1.1000')
        self.assertEqual(base.gross_notional,110000)
        self.assertEqual(base.trader_unrealized_pnl,0)
        self.assertEqual(base.margin_used,220)
        self.assertEqual(scan(1.1,1.1)['closed'],0)
        if feed:
            self.assertEqual(snap(None).pricing_coverage_pct,0)
            no=scan(None,None)
            self.assertEqual(no['closed'],0)
            self.assertEqual(Position.objects.count(),10)
            self.assertFalse(Trade.objects.exists())
            self.assertFalse(BrokerLedger.objects.exists())
        book=snap((D(bid)+D(ask))/2)
        self.assertEqual(book.pricing_coverage_pct,100)
        self.assertEqual(scan(float(bid),float(ask))['closed'],10)
        self.assertEqual(scan(float(bid),float(ask))['closed'],0)
        self.assertEqual(Position.objects.count(),0)
        self.assertEqual(Trade.objects.count(),10)
        pnl=calculate_broker_pnl(account_scope='demo')
        self.assertEqual(pnl.counterpart_entry_count,10)
        self.assertEqual(pnl.missing_counterpart_count,0)
        outcomes=list(Trade.objects.values_list('profit_loss',flat=True))
        win=sum(x for x in outcomes if x>0)
        lost=-sum(x for x in outcomes if x<0)
        self.assertEqual(win,winners*gain)
        self.assertEqual(lost,(10-winners)*loss)
        protect=-sum(BrokerLedger.objects.filter(revenue_type=BrokerLedger.REV_ADJUSTMENT).values_list('amount',flat=True))
        self.assertEqual(protect,(10-winners)*max(loss-100,0))
        self.assertEqual(pnl.broker_net_pnl,lost-win-protect)
        balances=list(TradingAccount.objects.values_list('balance',flat=True))
        self.assertGreaterEqual(min(balances),0)
        self.assertEqual(sum(balances)+pnl.broker_net_pnl,1000)
        self.assertEqual(LedgerEntry.objects.filter(meta__reason='daemon_stopout').count(),10-winners)
        for account in TradingAccount.objects.all():
            self.assertEqual(ledger_trace('demo',account.pk)['final_difference'],0)
        # Match the laboratory against the independent DEMO settlement path,
        # including spread, each client's loss floor and the broker's ledger.
        mid = (D(bid) + D(ask)) / 2
        width = (D(ask) - D(bid)) * 10000 / mid
        shock = (mid / D("1.1") - 1) * 100
        case = Case("Paridad", (shock, 0, 0), spread=width)
        config = dict(symbol="EUR/USD", accounts=10, buys=compras, lots=D(".1"),
                      balance=D(100), leverage=500, stop=50, call=100,
                      limit=D(1000), withdrawals=50, capital=D(5000), cash=D(10000))
        projection = evaluate(case, config)
        self.assertEqual(projection["broker"], pnl.broker_net_pnl)
        self.assertEqual(projection["adjustment"], protect)
        self.assertEqual(projection["balance"], sum(balances))
        self.assertEqual(projection["stopouts"], 10 - winners)

    def test_sin_precio_y_reapertura(self):self.ensayo(5,'1.08','1.08',5,200,200,True)
    def test_spread_amplio(self):self.ensayo(5,'1.119','1.121',5,190,210)
    def test_spread_sin_cambio_medio(self):self.ensayo(5,'1.09','1.11',0,0,100)

def escenario(c,sube):
    def run(self):
        px='1.12' if sube else '1.08'
        self.ensayo(c,px,px,c if sube else 10-c,200,200)
    return run
for n in range(11):
    for alza in (True,False):
        setattr(Salto,'test_' + ('subida_' if alza else 'bajada_')+str(n).zfill(2),escenario(n,alza))
