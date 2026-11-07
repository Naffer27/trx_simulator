# simulator/tests/test_mobile_sltp_stale_history_ordering.py
"""
COMPROBACIÓN DIRIGIDA — respuestas históricas stale del MISMO símbolo
(diagnóstico, no corrección — ver el informe entregado junto a este
archivo). Empirically demonstrates, against the REAL unmodified
mobile_chart.js/mobile_session.js/mobile.html, whether a stale 'history'
response for an EARLIER request of the same symbol (Case A) or an
earlier timeframe (Case B) can be wrongly accepted as current.

Reuses the established FakeWebSocket + real-source-dump harness from
test_mobile_close_position_isolated_bug.py. No network, no real
account, no server. Read-only diagnostic — asserts the OBSERVED
behavior (which may legitimately differ between Case A and Case B);
does not itself constitute a fix.
"""
from django.test import TestCase

from simulator.tests.test_mobile_close_position_isolated_bug import (
    CHROME_PATH,
    FAKE_LWC,
    _dump_mobile_html,
    _driver_wrap,
    _inject_fake_ws_and_hooks,
    _inline_real_sources,
    _run_driver_and_extract,
)

BODY = r"""
  await waitFor(function(){ return !!window.__TEST_HOOKS__ && !!window.__LAST_FAKE_WS__; }, 3000);
  const hooks = window.__TEST_HOOKS__;
  function ws(){ return window.__LAST_FAKE_WS__; }
  await waitFor(function(){ return ws() && ws().readyState === 1; }, 3000);

  const BTC = 'BTCUSD', EUR = 'EUR/USD';

  function switchSymbol(sym){
    hooks.mobileChart.clear();
    hooks.session.selectSymbol(sym);
    hooks.refreshPositionLines();
  }
  function switchTimeframe(tf){
    hooks.mobileChart.clear();
    hooks.session.selectTimeframe(tf);
  }
  function scaleBars(base, n, tag){
    const bars = [];
    let seed = tag, price = base;
    function rnd(){ seed = (seed*16807) % 2147483647; return seed/2147483647; }
    const now = Math.floor(Date.now()/1000);
    const tf = 900;
    const start = Math.floor(now/tf)*tf - n*tf;
    for (let i = 0; i < n; i++) {
      const o = price, c = o + (rnd()-0.5)*(base*0.001);
      const hi = Math.max(o,c) + rnd()*(base*0.0004), lo = Math.min(o,c) - rnd()*(base*0.0004);
      bars.push({ time: start + i*tf, open:o, high:hi, low:lo, close:c, volume: 10+rnd()*40 });
      price = c;
    }
    return bars;
  }
  function emitHistoryRaw(symbol, timeframe, bars, phase){
    ws().emit({ type: 'history', symbol: symbol, timeframe: timeframe, phase: phase || 'complete', data: bars });
  }
  function addAffordance(field){ return document.querySelector('.mbgc-add-' + field); }
  function loadingPill(){
    const els = Array.from(document.querySelectorAll('.mbgc-pill.mbgc-add'));
    return els.find(function(el){ return el.textContent.indexOf('Cargando') !== -1; }) || null;
  }

  const B1 = { id: 'B1', symbol: BTC, side: 'buy', avg: 63000, sl: null, tp: null, qty: 0.01, pnl: 0 };
  const E1 = { id: 'E1', symbol: EUR, side: 'buy', avg: 1.1200, sl: null, tp: null, qty: 0.01, pnl: 0 };
  ws().emit({ type: 'positions', items: [B1, E1] });
  await sleep(20);

  // ───────────────────────────────────────────────────────────────
  // CASO A — BTC req#1 -> EUR -> BTC req#2 -> llega tarde la
  // respuesta de BTC req#1 (mismo symbol+timeframe que req#2).
  // ───────────────────────────────────────────────────────────────
  {
    switchSymbol(BTC);
    const tf = hooks.session.currentTF;
    // req#1's response never arrives yet — switch away before it does.
    switchSymbol(EUR);
    // req for EUR never answered either — switch back to BTC: this is
    // "req#2" (same symbol+timeframe as req#1, nothing besides
    // currentSymbol/currentTF distinguishes them).
    switchSymbol(BTC);
    await sleep(10);
    assert(!addAffordance('tp'), 'A: not ready yet (req#2 unanswered) — sanity check before delivering the stale response');

    const req1Bars = scaleBars(63000, 40, 11); // tag=11 — "req#1's" own data
    emitHistoryRaw(BTC, tf, req1Bars, 'complete');
    await sleep(60);

    const acceptedStale = !!addAffordance('tp');
    results.push({label:'A: stale req#1 response (same symbol+timeframe as req#2) was ' + (acceptedStale ? 'ACCEPTED' : 'rejected') + ' as current', pass:true});
    if (acceptedStale) {
      assertEqual(hooks.mobileChart._historySymbol, BTC, 'A: stale response set _historySymbol to BTCUSD anyway (same instrument, so this alone is not cross-scale)');
      assertEqual(JSON.stringify(hooks.mobileChart.bars.slice(-1)[0]), JSON.stringify(req1Bars.slice(-1)[0]), "A: the VISIBLE candles are req#1's stale bars, not req#2's (which never arrived)");
      // Demonstrate the practical consequence: a default SL/TP price
      // computed right now is anchored to req#1's stale candle range,
      // not to whatever req#2 (the actually-current request) would
      // have returned.
      realClick(addAffordance('tp'));
      await sleep(20);
      const confirmBox = document.querySelector('.mbgc-edit-input');
      results.push({label:'A: a default TP computed from the STALE req#1 data right now = ' + (confirmBox ? confirmBox.value : 'n/a'), pass:true});
      // Cancel — this diagnostic must not actually send anything.
      const cancelBtn = document.querySelector('.mbgc-edit-cancel');
      if (cancelBtn) realClick(cancelBtn);
      await sleep(10);
    }

    // Now req#2's OWN (real, distinct) response finally lands.
    const req2Bars = scaleBars(63000, 40, 22); // tag=22 — "req#2's" own data
    emitHistoryRaw(BTC, tf, req2Bars, 'complete');
    await sleep(60);
    assert(!!addAffordance('tp'), "A: ready again once req#2's own response lands");
    assertEqual(JSON.stringify(hooks.mobileChart.bars.slice(-1)[0]), JSON.stringify(req2Bars.slice(-1)[0]), "A: final state correctly reflects req#2's own bars (overwritten, not merged with the stale ones)");
  }

  // ───────────────────────────────────────────────────────────────
  // CASO B — BTC/15m req#1 -> BTC/1H req#2 -> llega tarde la
  // respuesta de BTC/15m req#1 (mismo symbol, timeframe DISTINTO del
  // vigente).
  // ───────────────────────────────────────────────────────────────
  {
    switchSymbol(BTC);
    const tf15 = hooks.session.currentTF; // '15m' by default
    const bars15 = scaleBars(64000, 40, 33);
    emitHistoryRaw(BTC, tf15, bars15, 'complete');
    await sleep(60);
    assert(!!addAffordance('sl'), 'B: ready for BTCUSD/15m (req#1 answered normally)');

    switchTimeframe('1h'); // req#2, a DIFFERENT timeframe, same symbol
    await sleep(10);
    // Checked on INTERNAL state directly (bars/_historySymbol), not via
    // the DOM button — clear() never itself re-renders the SL/TP
    // section (only setPositions()/applyHistory() do), so a STALE "+
    // SL" button left over from BEFORE the switch can still be present
    // in the DOM at this exact moment even though the chart's own data
    // has genuinely been invalidated underneath it. That is a SEPARATE
    // finding (reported on its own below), kept apart from whether
    // mobile_session.js's transport-layer guard itself accepted or
    // rejected the stale response.
    assertEqual(hooks.mobileChart.bars.length, 0, 'B: clear() emptied bars right after switching to 1h');
    assertEqual(hooks.mobileChart._historySymbol, null, 'B: _historySymbol invalidated right after switching to 1h');
    const staleButtonStillInDom = !!addAffordance('sl');
    results.push({label:'B: the OLD "+ SL" DOM button from before the timeframe switch is still present/clickable at this exact moment: ' + staleButtonStillInDom, pass:true});

    // req#1's (15m) response finally arrives, LATE, while currentTF is
    // now '1h' — mobile_session.js's own existing, unmodified guard
    // (msg.timeframe !== this.currentTF) must drop it before it ever
    // reaches onHistory()/applyHistory(). Checked directly: did bars
    // actually get populated from this message, or not?
    emitHistoryRaw(BTC, tf15, scaleBars(64000, 40, 44), 'complete');
    await sleep(40);
    const staleApplied = hooks.mobileChart.bars.length > 0;
    results.push({label:'B: stale req#1 (15m) response, while currentTF=1h, was ' + (staleApplied ? 'APPLIED to bars (transport guard did NOT drop it)' : 'correctly dropped before reaching applyHistory()'), pass:true});
    assertEqual(hooks.mobileChart.bars.length, 0, 'B: transport-layer guard (msg.timeframe !== currentTF) must keep bars empty — the 15m response must never apply while currentTF=1h');
    assertEqual(hooks.mobileChart._historySymbol, null, 'B: _historySymbol must stay invalidated — the mismatched-timeframe stale response must not set it');

    const bars1h = scaleBars(64000, 40, 55);
    emitHistoryRaw(BTC, '1h', bars1h, 'complete');
    await sleep(60);
    assert(!!addAffordance('sl'), 'B: ready once the REAL 1h response (req#2) actually lands');
    assertEqual(JSON.stringify(hooks.mobileChart.bars.slice(-1)[0]), JSON.stringify(bars1h.slice(-1)[0]), 'B: final state reflects the real 1h bars, never the stale 15m ones');
  }
"""


class StaleHistoryOrderingDiagnosticTests(TestCase):
    def setUp(self):
        if not CHROME_PATH:
            self.skipTest("no Chrome-family browser found")

    def test_stale_same_symbol_history_ordering(self):
        html = _dump_mobile_html(self)
        html = _inline_real_sources(html, FAKE_LWC)
        html = _inject_fake_ws_and_hooks(html, self)
        driver = _driver_wrap(BODY, "stale_results")
        data = _run_driver_and_extract(
            self, html, driver, window_size="390,844", virtual_time_budget=15000, result_id="stale_results",
        )
        for r in data["results"]:
            print("RESULT:", r)
