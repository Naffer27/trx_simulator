# simulator/tests/test_mobile_graph_reload_diagnostic.py
"""
DIAGNÓSTICO DIRIGIDO (Fase 1, solo lectura/reproducción) — "MOBILE
GRÁFICO — FIX DIRIGIDO POST-COMMIT". Reproduce, contra el flujo real de
arranque (sin enviar ninguna orden BUY/SELL), los dos defectos
reportados:

  1. RELOAD / POSICIONES — una posición preexistente desaparece del
     Gráfico tras una recarga completa, hasta que se abre otra
     operación.
  2. DISPONIBILIDAD SL/TP — tras confirmarse una posición, SL/TP queda
     bloqueado aunque el gráfico ya tenga información visible.

Reutiliza el harness real-execution establecido (FakeWebSocket + dump
real de mobile.html/mobile_chart.js/mobile_session.js/trading_core.js en
Chrome headless, FAKE_LWC determinista) de
test_mobile_close_position_isolated_bug.py. No se modifica NINGÚN
archivo de producción en este archivo — es exclusivamente diagnóstico.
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

# ──────────────────────────────────────────────────────────────────────
# Escenario 1 — RELOAD: posición preexistente, reload completo, SIN
# jamás llamar a session.selectSymbol() (exactamente el flujo real: el
# único lugar que llama a selectSymbol() es el handler de click del
# watchlist — nada se autoselecciona en el arranque). El backend ya
# tiene una posición abierta y la empuja como snapshot 'positions' justo
# después de connect() (comportamiento real confirmado en consumers.py:
# send_positions_snapshot() en connect()).
# ──────────────────────────────────────────────────────────────────────
RELOAD_BODY = r"""
  await waitFor(function(){ return !!window.__TEST_HOOKS__ && !!window.__LAST_FAKE_WS__; }, 3000);
  const hooks = window.__TEST_HOOKS__;
  function ws(){ return window.__LAST_FAKE_WS__; }
  await waitFor(function(){ return ws() && ws().readyState === 1; }, 3000);

  results.push({label:'A. session.currentSymbol tras connect(), SIN ninguna selección previa: ' + JSON.stringify(hooks.session.currentSymbol), pass:true});

  const B1 = { id: 'B1', symbol: 'BTCUSD', side: 'buy', avg: 63000, sl: 62000, tp: 64000, qty: 0.01, pnl: 1.23 };
  ws().emit({ type: 'positions', items: [B1] });
  await sleep(40);

  // A — el snapshot inicial llega correctamente.
  const sentAfterPositions = ws().sent.map(function(s){ return JSON.parse(s); });
  results.push({label:'A. positions snapshot recibido, sent[] tras el snapshot: ' + JSON.stringify(sentAfterPositions.map(function(m){return m.action;})), pass:true});

  // B — el store canónico realmente se actualizó.
  const canonicalHasB1 = hooks.session && typeof getCanonicalPositions === 'function'
    ? getCanonicalPositions().some(function(p){ return String(p.id)==='B1'; })
    : null;
  results.push({label:'B. store canónico contiene B1 tras el snapshot: ' + canonicalHasB1, pass:true});

  // Resultado principal del Caso 1 (POST-FIX) — el snapshot canónico
  // real, por sí solo, debe autoseleccionar BTCUSD y dibujar B1, sin
  // haber llamado jamás a selectSymbol() manualmente ni enviado
  // ninguna operación nueva.
  const hasEntryLineForB1 = !!(hooks.mobileChart._entryLines && hooks.mobileChart._entryLines['B1']);
  const selectedId = hooks.mobileChart._selectedId;
  results.push({label:'RELOAD (post-fix): session.currentSymbol autoseleccionado desde el snapshot canónico: ' + JSON.stringify(hooks.session.currentSymbol), pass:true});
  results.push({label:'RELOAD (post-fix): B1 tiene línea de Entry dibujada en el chart (sin ninguna operación nueva): ' + hasEntryLineForB1, pass:true});
  results.push({label:'RELOAD (post-fix): selectedId del chart tras el snapshot: ' + JSON.stringify(selectedId), pass:true});
  assertEqual(hooks.session.currentSymbol, 'BTCUSD', 'RELOAD (post-fix): currentSymbol se autoselecciona desde el snapshot canónico, sin ningún tap manual');
  assert(hasEntryLineForB1, 'RELOAD (post-fix): B1 se dibuja automáticamente, sin ninguna operación nueva ni tap de watchlist');
  assertEqual(selectedId, 'B1', 'RELOAD (post-fix): B1 queda seleccionado automáticamente (única posición abierta)');

  // sent[] debe reflejar el mismo change_symbol/load_history real que
  // un tap de watchlist habría enviado — nunca un mensaje nuevo.
  const sentActions = ws().sent.map(function(s){ return JSON.parse(s).action; });
  results.push({label:'RELOAD (post-fix): acciones enviadas tras el autoselect: ' + JSON.stringify(sentActions), pass:true});
  assert(sentActions.indexOf('change_symbol') !== -1, 'RELOAD (post-fix): se envía el mismo change_symbol real que selectSymbol() ya enviaba');

  // La historia real todavía debe llegar (vía el mecanismo normal) para
  // que SL/TP se habilite — el autoselect NO debe fingir que ya hay
  // escala válida.
  const editableBeforeHistory = hooks.mobileChart.isSlTpEditableFor('BTCUSD');
  results.push({label:'RELOAD (post-fix): isSlTpEditableFor ANTES de que llegue history: ' + editableBeforeHistory, pass:true});
  assertEqual(editableBeforeHistory, false, 'RELOAD (post-fix): SL/TP sigue bloqueado hasta que llegue history real — el autoselect no inventa una escala');

  ws().emit({ type: 'history', symbol: 'BTCUSD', timeframe: hooks.session.currentTF, phase: 'initial', data: (function(){
    const bars=[]; const now=Math.floor(Date.now()/1000); const tf=900;
    for(let i=0;i<30;i++){ bars.push({time: now-(30-i)*tf, open:63000, high:63010, low:62990, close:63005, volume:10}); }
    return bars;
  })() });
  await sleep(30);
  const editableAfterHistory = hooks.mobileChart.isSlTpEditableFor('BTCUSD');
  results.push({label:'RELOAD (post-fix): isSlTpEditableFor tras history real: ' + editableAfterHistory, pass:true});
  assert(editableAfterHistory, 'RELOAD (post-fix): SL/TP se habilita con normalidad en cuanto llega history real');
"""


# ──────────────────────────────────────────────────────────────────────
# Escenario 2 — ¿qué pasa si 'positions' (o 'history') llega mientras
# el chart todavía no tiene candleSeries listo (initialize() en vuelo)?
# ¿algo vuelve a consumir las posiciones ya almacenadas una vez el chart
# queda listo, o se pierden silenciosamente? Simulado forzando
# candleSeries/chart a null tras la construcción real (reproduce
# fielmente el estado real durante la ventana async de initialize(),
# sin depender de temporización de carga de script).
# ──────────────────────────────────────────────────────────────────────
CHART_SLOW_BODY = r"""
  await waitFor(function(){ return !!window.__TEST_HOOKS__ && !!window.__LAST_FAKE_WS__; }, 3000);
  const hooks = window.__TEST_HOOKS__;
  function ws(){ return window.__LAST_FAKE_WS__; }
  await waitFor(function(){ return ws() && ws().readyState === 1; }, 3000);

  // Simula "chart lento": candleSeries aún no existe cuando llega la
  // primera verdad canónica — mismo estado real que durante la ventana
  // async de initialize() (await del <script> CDN) en un dispositivo/
  // red lenta. La página real ya llamó a initialize() una vez (se
  // resuelve sincrónicamente en este harness porque FAKE_LWC ya existe
  // de antemano) — se anula aquí deliberadamente para reproducir el
  // estado real de "todavía no listo", y más abajo se vuelve a invocar
  // initialize() para reproducir fielmente el momento en que esa
  // promesa real finalmente se resuelve.
  hooks.mobileChart.chart = null;
  hooks.mobileChart.candleSeries = null;
  hooks.mobileChart.volumeSeries = null;

  hooks.session.selectSymbol('BTCUSD');
  await sleep(10);

  const B1 = { id: 'B1', symbol: 'BTCUSD', side: 'buy', avg: 63000, sl: 62000, tp: 64000, qty: 0.01, pnl: 1.23 };
  ws().emit({ type: 'positions', items: [B1] });
  await sleep(20);
  ws().emit({ type: 'history', symbol: 'BTCUSD', timeframe: hooks.session.currentTF, phase: 'complete', data: (function(){
    const bars=[]; const now=Math.floor(Date.now()/1000); const tf=900;
    for(let i=0;i<30;i++){ bars.push({time: now-(30-i)*tf, open:63000, high:63010, low:62990, close:63005, volume:10}); }
    return bars;
  })() });
  await sleep(20);

  results.push({label:'E (pre-ready). bars.length con chart no listo: ' + hooks.mobileChart.bars.length, pass:true});
  results.push({label:'E (pre-ready). _lastPositions con chart no listo: ' + JSON.stringify(hooks.mobileChart._lastPositions.map(function(p){return p.id;})), pass:true});

  // Ahora el chart "termina de cargar" — se vuelve a invocar
  // initialize(), exactamente la misma función que la promesa real
  // ejecuta al resolver (incluida su propia lógica de "reconstruir
  // desde bars/_lastPositions ya retenidos", bajo prueba aquí), SIN
  // enviar ningún evento nuevo.
  await hooks.mobileChart.initialize();
  await sleep(20);

  // E — ¿el chart, ya listo, vuelve a consumir por sí mismo lo que ya
  // estaba en _lastPositions/bars, sin que llegue NINGÚN evento nuevo?
  const hasEntryLineAfterReady = !!(hooks.mobileChart._entryLines && hooks.mobileChart._entryLines['B1']);
  const isEditableAfterReady = hooks.mobileChart.isSlTpEditableFor('BTCUSD');
  // B1 ya trae sl/tp reales (62000/64000) — una vez reconstruida, debe
  // verse el PILL real (confirmado), no el afforance "+ SL" (ese solo
  // aparece cuando el campo está vacío).
  const slPillVisibleAfterReady = !!document.querySelector('.mbgc-pill-sl');
  results.push({label:'E (post-ready, SIN nuevo evento). B1 Entry dibujada automáticamente al quedar el chart listo: ' + hasEntryLineAfterReady, pass:true});
  results.push({label:'E (post-ready, SIN nuevo evento). isSlTpEditableFor(BTCUSD): ' + isEditableAfterReady, pass:true});
  results.push({label:'E (post-ready, SIN nuevo evento). pill real de SL (62000) disponible: ' + slPillVisibleAfterReady, pass:true});
  assert(hasEntryLineAfterReady, 'E: la posición ya recibida debe reconstruirse en cuanto el chart queda listo, sin ningún evento nuevo');
  assert(isEditableAfterReady, 'E: isSlTpEditableFor debe seguir siendo verdadero');
  assert(slPillVisibleAfterReady, 'E: el pill real de SL debe estar disponible de inmediato tras la reconstrucción, sin ningún evento nuevo');
"""


# ──────────────────────────────────────────────────────────────────────
# Escenario 5 (bug #2) — gráfico YA listo (historial real aplicado,
# isSlTpEditableFor ya verdadero) para el símbolo vigente -> llega una
# posición RECIÉN CONFIRMADA (snapshot 'positions', sin ninguna orden
# real enviada por este test — se simula únicamente la llegada del
# mensaje que el backend envía tras un order:new real) -> ¿SL/TP queda
# disponible de inmediato o hay alguna espera/evento adicional
# necesario?
# ──────────────────────────────────────────────────────────────────────
NEW_POSITION_BODY = r"""
  await waitFor(function(){ return !!window.__TEST_HOOKS__ && !!window.__LAST_FAKE_WS__; }, 3000);
  const hooks = window.__TEST_HOOKS__;
  function ws(){ return window.__LAST_FAKE_WS__; }
  await waitFor(function(){ return ws() && ws().readyState === 1; }, 3000);

  hooks.mobileChart.clear();
  hooks.session.selectSymbol('BTCUSD');
  await sleep(10);
  ws().emit({ type: 'history', symbol: 'BTCUSD', timeframe: hooks.session.currentTF, phase: 'initial', data: (function(){
    const bars=[]; const now=Math.floor(Date.now()/1000); const tf=900;
    for(let i=0;i<30;i++){ bars.push({time: now-(30-i)*tf, open:63000, high:63010, low:62990, close:63005, volume:10}); }
    return bars;
  })() });
  await sleep(20);

  const readyBeforeNewPosition = hooks.mobileChart.isSlTpEditableFor('BTCUSD');
  results.push({label:'5. chart listo (isSlTpEditableFor) ANTES de que exista ninguna posición: ' + readyBeforeNewPosition, pass:true});
  assert(readyBeforeNewPosition, '5: precondición del escenario — el chart debe estar listo (solo con phase initial) antes de la posición');

  // Nada se envía desde este test: solo se simula la llegada del
  // snapshot que el backend real empuja tras un order:new ya resuelto.
  const B1 = { id: 'B1', symbol: 'BTCUSD', side: 'buy', avg: 63000, sl: null, tp: null, qty: 0.01, pnl: 0 };
  ws().emit({ type: 'positions', items: [B1] });
  await sleep(20);

  const hasEntryLine = !!(hooks.mobileChart._entryLines && hooks.mobileChart._entryLines['B1']);
  const stillEditable = hooks.mobileChart.isSlTpEditableFor('BTCUSD');
  const addTpVisible = !!document.querySelector('.mbgc-add-tp');
  results.push({label:'5. tras el snapshot "positions" (posición recién confirmada), Entry dibujada: ' + hasEntryLine, pass:true});
  results.push({label:'5. isSlTpEditableFor(BTCUSD) tras la nueva posición: ' + stillEditable, pass:true});
  results.push({label:'5. "+ TP" visible de inmediato (sin ningún otro evento): ' + addTpVisible, pass:true});
  assert(hasEntryLine, '5: la nueva posición confirmada debe dibujarse de inmediato');
  assert(stillEditable, '5: el gate de SL/TP sigue siendo verdadero (nada lo invalidó)');
  assert(addTpVisible, '5: el afforance "+ TP" debe estar disponible de inmediato, sin esperar otro evento');
"""


class MobileGraphReloadDiagnosticTests(TestCase):
    def setUp(self):
        if not CHROME_PATH:
            self.skipTest("no Chrome-family browser found")

    def _run(self, body, result_id):
        html = _dump_mobile_html(self)
        html = _inline_real_sources(html, FAKE_LWC)
        html = _inject_fake_ws_and_hooks(html, self)
        driver = _driver_wrap(body, result_id)
        return _run_driver_and_extract(
            self, html, driver, window_size="390,844", virtual_time_budget=15000, result_id=result_id,
        )

    def test_reload_no_symbol_ever_selected(self):
        data = self._run(RELOAD_BODY, "reload_results")
        for r in data["results"]:
            print("RESULT:", r)
        failures = [r for r in data["results"] if not r["pass"]]
        self.assertEqual(failures, [], f"{data['failCount']} failures: {failures}")

    def test_chart_not_ready_when_truth_arrives(self):
        data = self._run(CHART_SLOW_BODY, "slow_results")
        for r in data["results"]:
            print("RESULT:", r)
        failures = [r for r in data["results"] if not r["pass"]]
        self.assertEqual(failures, [], f"{data['failCount']} failures: {failures}")

    def test_new_confirmed_position_while_chart_already_ready(self):
        data = self._run(NEW_POSITION_BODY, "newpos_results")
        for r in data["results"]:
            print("RESULT:", r)
        failures = [r for r in data["results"] if not r["pass"]]
        self.assertEqual(failures, [], f"{data['failCount']} failures: {failures}")
