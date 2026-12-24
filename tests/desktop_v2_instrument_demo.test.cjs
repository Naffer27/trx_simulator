const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const read = file => fs.readFileSync('simulator/static/simulator/' + file + '.js','utf8');
const rule = {demo:true, revision:19, min:0.02, max:1, step:0.02, dec:2, mode:'trade'};
test('DEMO desktop applies min, max, increment and selected symbol', () => {
  const js = read('desktop_v2/desktop-v2');
  const ctx = {window:{MB_CRYPTO_ORDER_SPECS:{'EUR/USD':rule}}, S:{sym:'EURUSD'}};
  vm.runInNewContext(js.slice(js.indexOf('  function demoLot()'), js.indexOf('  function fieldVolume()')), ctx);
  assert.equal(ctx.parseLot('0,04'),0.04);
  assert.equal(ctx.parseLot(1),1);
  for (const q of ['0.01',0.03,1.02,Infinity,'0x10','1e-1']) assert.equal(ctx.parseLot(q),null);
  ctx.changeDemoLot(9);
  assert.equal(ctx.S.lot,1);
  ctx.S.sym = 'BTCUSD';
  assert.equal(ctx.parseLot(0.01),0.01);
  assert.equal(ctx.demoLot(),null);
});
test('mobile sends the version only on a configured demo symbol', () => {
  const ctx = {localStorage:{getItem:()=>null},window:{MB_CRYPTO_ORDER_SPECS:{ETHUSD:rule}}, WebSocket:{OPEN:1}};
  vm.runInNewContext(read('trade/mobile_session')+'\nthis.Session = MobileTradingSession;',ctx);
  for (const symbol of ['ETHUSD','BTCUSD']) {
    const sent = [];
    const instance = Object.assign(Object.create(ctx.Session.prototype),
      {currentSymbol:symbol,ws:{readyState:1,send:raw=>sent.push(JSON.parse(raw))}});
    instance.submitOrder({side:'buy',qty:0.04});
    assert.equal(sent.length,1);
    assert.equal(sent[0].demo_revision,symbol==='ETHUSD'?19:undefined);
    assert.equal(sent[0].symbol,symbol);
    assert.equal(sent[0].contract_size,undefined);
    assert.equal(sent[0].leverage,undefined);
  }
});
