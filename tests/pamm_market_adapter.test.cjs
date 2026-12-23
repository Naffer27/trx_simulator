const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('pamm_wallet/static/pamm_wallet/terminal.js', 'utf8');

function setup(massive) {
  const calls = [];
  const state = {massive, minute: 15000, period: 1, quotes: [
    {sym: 'XAUUSD', tape: [2300, 2302, 2303], tradable: true, bid: null, ask: null},
    {sym: 'BTCUSD', tape: [70000, 70002, 70003], tradable: false, bid: 70000, ask: 70001},
  ]};
  const context = {
    document: {
      querySelector: () => ({dataset: {endpoint: '/ensayo/'}, value: 'csrf-test'}),
      body: {classList: {add() {}}}
    },
    window: {},
    async fetch(url, options) {
      assert.equal(url, '/ensayo/');
      if (!options.body) return {ok: true, json: async () => state};
      const body = JSON.parse(options.body);
      calls.push(body);
      assert.equal(body.action, 'history');
      assert.equal(options.headers['X-CSRFToken'], 'csrf-test');
      const value = body.s === 'BTCUSD' ? 70000 : 2300;
      return {ok: true, json: async () => ({bars: [{time: 81000, open: value,
        high: value+10, low: value-5, close: value+1, volume: 125}]})};
    }
  };
  vm.runInNewContext(source, context);
  return {api: context.window.MB_API, calls};
}

test('PAMM distingue el símbolo y el intervalo al pedir historial', async () => {
  const {api, calls} = setup(true);
  const [gold, btc] = await Promise.all([
    api.getCandles('XAUUSD', '4H'), api.getPanelCandles('BTCUSD', '4H')
  ]);
  assert.equal(gold[0].c, 2301);
  assert.equal(btc[0].c, 70001);
  await api.getCandles('XAUUSD', '1D');
  assert.deepEqual(calls.map(x => [x.s,x.tf]), [['XAUUSD','4h'],['BTCUSD','4h'],['XAUUSD','1d']]);
});

test('PAMM bloquea la orden sin precio o de solo consulta antes de enviarla', async () => {
  const {api, calls} = setup(true);
  await assert.rejects(api.placeOrder({sym:'XAUUSD'}), /Sin cotización/);
  await assert.rejects(api.placeOrder({sym:'BTCUSD'}), /consulta/);
  assert.equal(calls.length, 0);
});

test('El simulador de práctica mantiene una serie por símbolo sin proveedor', async () => {
  const {api, calls} = setup(false);
  const gold = await api.getCandles('XAUUSD', '1m', 3);
  const btc = await api.getCandles('BTCUSD', '1m', 3);
  assert.equal(gold.length, 3);
  assert.equal(gold[2].c, 2300);
  assert.equal(btc[2].c, 70000);
  assert.equal(calls.length, 0);
});
