// Run with node --test simulator/tests/sync_spreads.js
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const vm = require('node:vm');
const src = readFileSync(join(__dirname,'../static/simulator/desktop_v2/desktop-v2.js'), 'utf8');
const fn = src.match(/function spreadTxt\(q\) \{[\s\S]*?\n  \}/)[0];
const show = vm.runInNewContext('(' + fn + ')');
test('spread uses the declared unit without changing quotes', () => {
  const quote = Object.freeze({bid: 2300, ask: 2300.25, kind:'crypto', spreadUnit:'0.01'});
  assert.equal(show(quote),'25.0');
  assert.equal(show({bid:100, ask:101.5, spreadUnit:0.1}),'15.0');
});
test('legacy conventions for missing and invalid units', () => {
  for (const unit of [undefined, null, 0, -1, 'invalid', Infinity]) {
    assert.equal(show({bid:1,ask:1.00015,kind:'fx',spreadUnit:unit}),'1.5');
    assert.equal(show({bid:100,ask:100.02,kind:'jpy',spreadUnit:unit}),'2.0');
    assert.equal(show({bid:100,ask:100.25,kind:'crypto',spreadUnit:unit}),'0.25');
  }
  assert.equal(show({bid:null,ask:100,spreadUnit:1}),'—');
});
