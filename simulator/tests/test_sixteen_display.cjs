const assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const symbols=['SOLUSD','LTCUSD','XRPUSD','ADAUSD','DOGEUSD','BCHUSD'];
const precision=[3,2,5,4,5,3];
const context={window:{MB_CRYPTO_ORDER_SPECS:Object.fromEntries(symbols.map(s=>[s,{min:.01,step:.01,dec:2}]))}};
vm.createContext(context);
vm.runInContext(fs.readFileSync(path.join(__dirname,'../static/simulator/trade/trading_core.js'),'utf8'),context);
symbols.forEach((s,i)=>{
 assert.equal(vm.runInContext(`priceFormatFor('${s}').precision`,context),precision[i]);
 assert.equal(vm.runInContext(`normalizeLot('${s}',.01)`,context),.01);
});
for(const s of ['BTCUSD','ETHUSD','XAU/USD']) assert.equal(vm.runInContext(`priceFormatFor('${s}').precision`,context),2);
assert.equal(vm.runInContext("priceFormatFor('EUR/JPY').precision",context),3);
assert.equal(vm.runInContext("priceFormatFor('EUR/GBP').precision",context),5);
assert.equal(vm.runInContext("computePositionPnL({symbol:'EUR/JPY',pnl:6.25},171)",context),6.25);
assert.ok(Number.isNaN(vm.runInContext("computeRawPnL('EUR/JPY','buy',170,.01,171,100000)",context)));
assert.equal(vm.runInContext("computeRawPnL('SOLUSD','buy',100,.01,101,1000)",context),10);
console.log('PASS: prices, minimum lots and backend P&L display for expansion');
