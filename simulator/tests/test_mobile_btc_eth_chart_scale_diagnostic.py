# simulator/tests/test_mobile_btc_eth_chart_scale_diagnostic.py
"""
FIX DIRIGIDO — BTCUSD/ETHUSD CHART SIN VELAS (Fase 1, diagnóstico, solo
lectura). Reproduce, contra la LIBRERÍA REAL de Lightweight Charts
(fixture vendorizado, no el FakeLWC determinista de otros tests) y las
fuentes reales de mobile_chart.js/mobile_session.js/mobile.html, qué
escala de precio resulta de aplicar velas con la FORMA/MAGNITUD real de
BTCUSD (~82563) y ETHUSD (~2480) tal como las devuelve
generate_history()/fetch_massive_crypto_history() (campos open/high/low/
close ya como floats reales — ver market_data/feeds.py líneas 1572-1584).

Mide el rango de precio visible leyendo coordinateToPrice(0) (borde
superior) y coordinateToPrice(containerHeight) (borde inferior) de la
MISMA candleSeries real tras setData() — exactamente la métrica que el
usuario describe visualmente como "el eje queda entre -2.5 y 4.5".
"""
from django.test import TestCase

from simulator.tests.test_mobile_close_position_isolated_bug import (
    CHROME_PATH,
    REAL_LWC_SOURCE,
    _dump_mobile_html,
    _driver_wrap,
    _inject_fake_ws_and_hooks,
    _inline_real_sources,
    _run_driver_and_extract,
)


def _bars_js(symbol_js_name, base, n=60, seed=7):
    return (
        "function " + symbol_js_name + "(){ const bars=[]; const now=Math.floor(Date.now()/1000); const tf=900;"
        " let seed=" + str(seed) + "; let price=" + str(base) + ";"
        " function rnd(){ seed=(seed*16807)%2147483647; return seed/2147483647; }"
        " for(let i=0;i<" + str(n) + ";i++){"
        "   const o=price, c=o+(rnd()-0.5)*(price*0.002);"
        "   const hi=Math.max(o,c)+rnd()*(price*0.0008), lo=Math.min(o,c)-rnd()*(price*0.0008);"
        "   bars.push({time: now-(" + str(n) + "-i)*tf, open:o, high:hi, low:lo, close:c, volume: 5+rnd()*20});"
        "   price=c;"
        " }"
        " return bars; }"
    )


BODY = r"""
  await waitFor(function(){ return !!window.__TEST_HOOKS__ && !!window.__LAST_FAKE_WS__; }, 3000);
  const hooks = window.__TEST_HOOKS__;
  function ws(){ return window.__LAST_FAKE_WS__; }
  await waitFor(function(){ return ws() && ws().readyState === 1; }, 3000);

  """ + _bars_js("btcBars", 82563.0) + """
  """ + _bars_js("ethBars", 2480.0) + """

  function axisRange(){
    const cs = hooks.mobileChart.candleSeries;
    const h = hooks.mobileChart.containerEl.clientHeight || 300;
    const top = cs.coordinateToPrice(0);
    const bottom = cs.coordinateToPrice(h);
    return { top, bottom, containerHeight: h };
  }

  // ── Caso BTC: selectSymbol -> load_history -> 'history' -> onHistory
  // -> applyHistory -> setData ──────────────────────────────────────
  hooks.mobileChart.clear();
  hooks.session.selectSymbol('BTCUSD');
  await sleep(10);
  const btc = btcBars();
  ws().emit({ type: 'history', symbol: 'BTCUSD', timeframe: hooks.session.currentTF, phase: 'complete', data: btc });
  await sleep(60);

  results.push({label:'BTC: bars.length tras applyHistory: ' + hooks.mobileChart.bars.length, pass:true});
  results.push({label:'BTC: _historySymbol tras applyHistory: ' + JSON.stringify(hooks.mobileChart._historySymbol), pass:true});
  const firstBtcBar = hooks.mobileChart.bars[0];
  const lastBtcBar = hooks.mobileChart.bars[hooks.mobileChart.bars.length-1];
  results.push({label:'BTC: primer bar recibido/aplicado (open/high/low/close): ' + JSON.stringify(firstBtcBar), pass:true});
  results.push({label:'BTC: último bar recibido/aplicado (open/high/low/close): ' + JSON.stringify(lastBtcBar), pass:true});
  const rangeBtc = axisRange();
  results.push({label:'BTC: rango visible del eje de precio (top/bottom): ' + JSON.stringify(rangeBtc), pass:true});
  assert(hooks.mobileChart.bars.length === btc.length, 'BTC: TODAS las velas enviadas llegan a this.bars (ninguna se pierde/filtra)');
  assertEqual(JSON.stringify(firstBtcBar.open), JSON.stringify(btc[0].open), 'BTC: open del primer bar NO se transforma/corrompe entre el mensaje y this.bars');
  assert(rangeBtc.top > 70000 && rangeBtc.bottom < 95000 && rangeBtc.bottom > 70000, 'BTC: el eje de precio real queda en una escala coherente con ~82563 (70000-95000), NO en -2.5..4.5');

  // ── Caso ETH (recarga/símbolo nuevo) ──────────────────────────────
  hooks.mobileChart.clear();
  hooks.session.selectSymbol('ETHUSD');
  await sleep(10);
  const eth = ethBars();
  ws().emit({ type: 'history', symbol: 'ETHUSD', timeframe: hooks.session.currentTF, phase: 'complete', data: eth });
  await sleep(60);

  results.push({label:'ETH: bars.length tras applyHistory: ' + hooks.mobileChart.bars.length, pass:true});
  results.push({label:'ETH: _historySymbol tras applyHistory: ' + JSON.stringify(hooks.mobileChart._historySymbol), pass:true});
  const lastEthBar = hooks.mobileChart.bars[hooks.mobileChart.bars.length-1];
  results.push({label:'ETH: último bar recibido/aplicado (open/high/low/close): ' + JSON.stringify(lastEthBar), pass:true});
  const rangeEth = axisRange();
  results.push({label:'ETH: rango visible del eje de precio (top/bottom): ' + JSON.stringify(rangeEth), pass:true});
  assert(hooks.mobileChart.bars.length === eth.length, 'ETH: TODAS las velas enviadas llegan a this.bars');
  assert(rangeEth.top > 2000 && rangeEth.bottom < 3000 && rangeEth.bottom > 2000, 'ETH: el eje de precio real queda en una escala coherente con ~2480 (2000-3000), NO en -2.5..4.5');

  // ── BTC -> ETH -> BTC dentro de la MISMA conexión (sin reload) ────
  hooks.mobileChart.clear();
  hooks.session.selectSymbol('BTCUSD');
  await sleep(10);
  const btc2 = btcBars();
  ws().emit({ type: 'history', symbol: 'BTCUSD', timeframe: hooks.session.currentTF, phase: 'complete', data: btc2 });
  await sleep(60);
  const rangeBtcAfterRoundTrip = axisRange();
  results.push({label:'BTC (tras BTC->ETH->BTC): rango visible del eje: ' + JSON.stringify(rangeBtcAfterRoundTrip), pass:true});
  assert(rangeBtcAfterRoundTrip.top > 70000 && rangeBtcAfterRoundTrip.bottom < 95000, 'BTC tras ida-y-vuelta por ETH: el eje sigue coherente con ~82563');
  assert(hooks.mobileChart.isSlTpEditableFor('BTCUSD'), 'BTC tras ida-y-vuelta: isSlTpEditableFor sigue siendo verdadero (protecciones SL/TP intactas)');

  // ── cambio de timeframe sobre BTC (misma escala, sin reload) ──────
  hooks.session.selectTimeframe('1h');
  await sleep(10);
  const btc3 = btcBars();
  ws().emit({ type: 'history', symbol: 'BTCUSD', timeframe: '1h', phase: 'complete', data: btc3 });
  await sleep(60);
  const rangeBtcAfterTf = axisRange();
  results.push({label:'BTC (tras cambio de timeframe a 1h): rango visible del eje: ' + JSON.stringify(rangeBtcAfterTf), pass:true});
  assert(rangeBtcAfterTf.top > 70000 && rangeBtcAfterTf.bottom < 95000, 'BTC tras cambio de timeframe: el eje sigue coherente con ~82563');
"""


class BtcEthChartScaleDiagnosticTests(TestCase):
    def setUp(self):
        if not CHROME_PATH:
            self.skipTest("no Chrome-family browser found")
        if not REAL_LWC_SOURCE:
            self.skipTest("real Lightweight Charts fixture not found")

    def test_real_lwc_axis_scale_for_btc_and_eth(self):
        html = _dump_mobile_html(self)
        html = _inline_real_sources(html, REAL_LWC_SOURCE)
        html = _inject_fake_ws_and_hooks(html, self)
        driver = _driver_wrap(BODY, "scale_results")
        data = _run_driver_and_extract(
            self, html, driver, window_size="390,844", virtual_time_budget=20000, result_id="scale_results",
        )
        for r in data["results"]:
            print("RESULT:", r)
        failures = [r for r in data["results"] if not r["pass"]]
        self.assertEqual(failures, [], f"{data['failCount']} of {len(data['results'])} assertions failed: {failures}")
