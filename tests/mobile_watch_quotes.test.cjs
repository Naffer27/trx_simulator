const {test}=require('node:test');const assert=require('node:assert/strict');const vm=require('node:vm');const fs=require('node:fs');
function setup(){let now=1700000000000;const sockets=[],changed=[],timers=[];
class WS{static OPEN=1;constructor(url){this.url=url;this.readyState=1;this.sent=[];sockets.push(this)}send(s){this.sent.push(JSON.parse(s))}close(){this.readyState=3;if(this.onclose)this.onclose({code:1000})}}
const ctx={window:{},URL,Map,Set,WebSocket:WS,Date:{now:()=>now},setInterval:()=>1,clearInterval(){},setTimeout:fn=>{timers.push(fn)},clearTimeout(){},applyPriceTickState:(old,b,a,source)=>source&&source!=='sim'&&a>b?{bid:b,ask:a}:null};vm.createContext(ctx);vm.runInContext(fs.readFileSync('simulator/static/simulator/trade/mobile_watch_quotes.js','utf8'),ctx);
const api=new ctx.window.MobileWatchQuotes({active:'ETHUSD',symbols:['BTCUSD','ETHUSD','EUR/USD'],url:()=> 'wss://example.test/ws/trading/1/',changed:s=>changed.push(s)});
const tick=(socket,symbol,source='massive')=>socket.onmessage({data:JSON.stringify({type:'tick',symbol,bid:100,ask:101,source,time:1700000000})});return {api,sockets,tick,advance:()=>now+=60001};}
test('one display-only socket receives multiple instruments',()=>{
 const f=setup();
 assert.equal(f.sockets.length,1);
 const reader=f.sockets[0];
 assert.equal(new URL(reader.url).pathname,'/ws/watchlist/1/');
 reader.onopen();
 f.tick(reader,'BTCUSD'); f.tick(reader,'EUR/USD','sim');
 assert.equal(f.api.get('BTCUSD').bid,100);
 assert.equal(f.api.get('EUR/USD'),null);
 f.tick(reader,'EUR/USD');
 assert.equal(f.api.get('EUR/USD').ask,101);
 assert.ok(reader.sent.every(m=>m.action==='ping'));
});
test('stale and disconnected quotes are removed',()=>{
 const f=setup(), reader=f.sockets[0];
 f.tick(reader,'BTCUSD'); f.tick(reader,'EUR/USD');
 f.advance();
 assert.equal(f.api.get('EUR/USD'),null);
 const g=setup();
 g.tick(g.sockets[0],'BTCUSD');
 g.sockets[0].close();
 assert.equal(g.api.get('BTCUSD'),null);
});
test('switching active symbol and pause/resume do not duplicate readers',()=>{
 const f=setup();
 f.api.setActive('BTCUSD'); f.api.setActive('BTCUSD');
 assert.equal(f.sockets.length,1);
 f.api.pause();
 assert.ok(f.sockets.every(s=>s.readyState===3));
 f.api.resume(); f.api.resume();
 assert.equal(f.sockets.filter(s=>s.readyState===1).length,1);
 f.api.destroy(); f.api.resume();
 assert.ok(f.sockets.every(s=>s.readyState===3));
});
