/* MB Charts adapter for the fund's isolated, synthetic market simulator. */
(() => {
  'use strict';
  const url = document.querySelector('#pamm-terminal').dataset.endpoint;
  const pendingKey = 'pamm-pending:' + url;
  let state;
  let mutations = 0;
  const series = new Map();
  async function read() {
    const response = await fetch(url, {cache: 'no-store'});
    if (!response.ok) throw Error('La cuenta de pruebas está desconectada.');
    return await response.json();
  }
  const ready = read().then(data => { state = data; }).catch(error => {
    document.body.classList.add('v2-offline');
    throw error;
  });
  async function send(body) {
    await ready;
    const token = document.querySelector('[name=csrfmiddlewaretoken]').value;
    const reply = await fetch(url, {method: 'POST', headers: {'Content-Type':'application/json','X-CSRFToken':token},
      body: JSON.stringify(body)});
    const result = await reply.json();
    if (!reply.ok) {
      const error = Error(result.error || 'No se confirmó la orden.');
      error.definitive = result.status === 'rejected' || reply.status === 400;
      throw error;
    }
    mutations++;
    state = result.state;
    return result;
  }
  const quote = sym => state.quotes.find(q => q.sym === sym);
  const access = name => ready.then(() => state[name]);
  const tfMinutes = {'1m':1,'5m':5,'15m':15,'30m':30,'1H':60,'4H':240,'1D':1440,'1W':10080,'1M':43200};
  function buildBars(sym, tf, count) {
    const q = quote(sym);
    if (!q) return [];
    const step = tfMinutes[tf] || 1;
    const minute = state.minute;
    const bucket = minute - minute % step;
    const tape = q.tape;
    function bid(t) { return tape[t % tape.length]; }
    return Array.from({length:count}, (_, i) => {
      const start = bucket - (count-1-i)*step;
      const last = Math.min(minute,start+step-1);
      const samples = Array.from({length:Math.min(last-start+1,tape.length)}, (_,j)=>bid(start+j));
      return {t:start*60000,o:bid(start),h:Math.max(...samples),l:Math.min(...samples),c:bid(last),v:0};
    });
  }
  function candles(sym, tf, count=220) {
    return ready.then(() => {
      const key = [sym,tf,count].join('|');
      if (!series.has(key)) series.set(key,{sym,tf,count,bars:buildBars(sym,tf,count)});
      return series.get(key).bars;
    });
  }
  async function placeOrder(order) {
    await ready;
    const signature = JSON.stringify([state.period,order.sym,order.side,order.type,order.lots,order.sl,order.tp]);
    let pending = JSON.parse(sessionStorage.getItem(pendingKey) || 'null');
    if (pending && pending.signature !== signature)
      throw Error('Primero reintenta la orden anterior con el mismo instrumento, lado y volumen.');
    if (!pending) {
      pending = {signature, key:crypto.randomUUID()};
      sessionStorage.setItem(pendingKey, JSON.stringify(pending));
    }
    try {
      const result = await send({...order, action:'open', period:state.period, key:pending.key});
      sessionStorage.removeItem(pendingKey);
      return {kind:'position',item:{entry:result.entry}};
    } catch (error) {
      if (error.definitive) sessionStorage.removeItem(pendingKey);
      throw error;
    }
  }
  window.MB_API = {
    getAccount:()=>access('account'),getQuotes:()=>access('quotes'),getPositions:()=>access('positions'),
    getHistory:()=>access('history'),getOrders:async()=>[],getCandles:candles,getPanelCandles:candles,
    marginFor:(s,l)=>quote(s).ask*quote(s).contract*l/state.account.leverage,
    notionalFor:(s,l)=>quote(s).ask*quote(s).contract*l,
    pnl:(p,q)=>q ? (p.side==='buy' ? q.bid-p.entry : p.entry-q.ask)*q.contract*p.lots : 0,
    placeOrder, closePosition:id=>send({action:'close',id,period:state.period}),
    onTick:callback=>{let busy=false; setInterval(async()=>{
      if (busy || document.hidden) return;
      busy=true;
      try {
        const generation = mutations;
        const snapshot = await read();
        if (generation !== mutations) return;
        const moved = snapshot.minute !== state.minute;
        state = snapshot;
        if (moved) for (const {sym,tf,count,bars} of series.values()) {
          bars.splice(0,bars.length,...buildBars(sym,tf,count));
        }
        document.body.classList.remove('v2-offline');
        callback(state.quotes);
        if (window.MB_V2_REFRESH) await window.MB_V2_REFRESH();
      }
      catch { document.body.classList.add('v2-offline'); }
      finally { busy=false; }
    },5000);}
  };
})();
