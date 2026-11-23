const {test}=require('node:test');
const assert=require('node:assert/strict');
const {select,createRunner}=require('../static/simulator/shared/bulk_close.js');
const items=[{id:1,side:'BUY',symbol:'EURUSD'},{id:2,side:'sell',symbol:'BTCUSD'},{id:3,side:'buy',symbol:'ETHUSD'}];
test('filters by side across all symbols without duplicate ids',()=>{
 assert.deepEqual(select(items,'buy'),['1','3']);assert.deepEqual(select(items,'sell'),['2']);
 assert.deepEqual(select(items.concat(items),'all'),['1','2','3']);assert.throws(()=>select(items,'bad'));
});
test('cancellation and empty side never send',async()=>{
 let calls=0;let r=createRunner();await r.run(items,'all',()=>false,()=>calls++);
 await r.run([], 'all',()=>{throw Error('unexpected confirmation')},()=>calls++);assert.equal(calls,0);
});
test('freezes confirmed ids, serializes sends, blocks duplicate batch',async()=>{
 let sent=[],release;const r=createRunner();const positions=items.slice();
 const pending=r.run(positions,'buy',()=>true,id=>{sent.push(id);return new Promise(res=>release=res)});
 positions.push({id:4,side:'buy'});assert.deepEqual(sent,['1']);
 await assert.rejects(r.run(items,'all',()=>true,()=>{}),/en curso/);
 release({pnl:1});await new Promise(setImmediate);assert.deepEqual(sent,['1','3']);release({pnl:2});
 assert.deepEqual(await pending,{count:2,total:2,pnl:3});
});
test('rejection stops queue and reports partial confirmation',async()=>{
 const sent=[];await assert.rejects(createRunner().run(items,'all',()=>true,async id=>{
 sent.push(id);if(id==='2')throw Error('Sin precio');return {};
 }),/1 de 3 confirmadas.*Sin precio/);assert.deepEqual(sent,['1','2']);
});
const fs=require('node:fs'),vm=require('node:vm');
function mobileHarness(){
 const html=fs.readFileSync(require('node:path').join(__dirname,'../templates/simulator/trade/mobile.html'),'utf8');
 const block=html.slice(html.indexOf('  let closeInFlight=false;'),html.indexOf('  // ISOLATED BUG FIX',html.indexOf('  let closeInFlight=false;')));
 const callbacks=html.slice(html.indexOf('  function onOrderClose(msg){'),html.indexOf('  // MOBILE-FIX-NOV26',html.indexOf('  function onOrderClose(msg){')));
 const sent=[],buttons=[{}, {}, {}],status={},menu={};let click,timer;
 const bar={addEventListener:(type,fn)=>click=fn,querySelector:()=>menu,querySelectorAll:()=>buttons};
 const ctx={MoneyBulkClose:{createRunner},window:{confirm:()=>true},document:{getElementById:id=>id.endsWith('status')?status:bar},
 getCanonicalPositions:()=>items, pendingSlTp:null,session:{closePosition:id=>{sent.push(id);return true}},
 elPositionsList:{querySelectorAll:()=>[]},setTimeout:fn=>{timer=fn;return 1},clearTimeout:()=>{},
 clearPendingClose:()=>{throw Error('individual close touched')},console};
 vm.createContext(ctx);vm.runInContext(block+callbacks,ctx);
 return {ctx,sent,status,buttons,timeout:()=>timer(),start:()=>click({target:{closest:()=>({dataset:{bulkSide:'buy'}})}})};
}
test('mobile waits for matching server acknowledgement and reports confirmed closures',async()=>{
 const h=mobileHarness(),done=h.start();assert.deepEqual(h.sent,['1']);assert.ok(h.buttons.every(b=>b.disabled));
 h.ctx.onOrderClose({id:99});await new Promise(setImmediate);assert.deepEqual(h.sent,['1']);
 h.ctx.onOrderClose({id:1});await new Promise(setImmediate);assert.deepEqual(h.sent,['1','3']);
 h.ctx.onOrderClose({id:3});await done;assert.equal(h.status.textContent,'2 posiciones cerradas');assert.ok(h.buttons.every(b=>!b.disabled));
});
test('mobile timeout stops without retry or fabricated success',async()=>{
 const h=mobileHarness(),done=h.start();h.timeout();await done;
 assert.deepEqual(h.sent,['1']);assert.match(h.status.textContent,/0 de 2 confirmadas/);
});
test('mobile rejection stops remaining positions',async()=>{
 const h=mobileHarness(),done=h.start();h.ctx.onCloseError({code:'price_unavailable'});await done;
 assert.deepEqual(h.sent,['1']);assert.match(h.status.textContent,/price_unavailable/);
});
