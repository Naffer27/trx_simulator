/* Account-scoped MB Charts adapter for the fictitious PAMM venue. */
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
  // Enable the existing MB Charts ticket and position editor only after the fund API
  // confirms that its server is monitoring protection levels.
  function enableProtection() {
    document.body.classList.add('pamm-protected');
    const ticket = document.querySelector('#v2-ticket');
    ticket?.addEventListener('input', event => {
      const input = event.target;
      if (input.matches('#v2-sl,#v2-tp')) {
        input.setCustomValidity('');
        if (/^\d*,\d*$/.test(input.value)) input.value = input.value.replace(',', '.');
      }
    }, true);
    ticket?.addEventListener('click', event => {
      if (!event.target.closest('[data-act="send"],[data-act="submit"]')) return;
      for (const field of ticket.querySelectorAll('#v2-sl,#v2-tp')) {
        const value = field.value.trim();
        if (value && (!/^(?:\d+\.?\d*|\.\d+)$/.test(value) || !(Number(value) > 0))) {
          event.stopImmediatePropagation();
          event.preventDefault();
          field.setCustomValidity('Introduce un precio positivo.');
          field.reportValidity();
          return;
        }
      }
    }, true);
  }
  const ready = read().then(data => {
    state = data;
    if (data.position_protection) enableProtection();
  }).catch(error => {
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
  function legacyCandles(sym, tf, count=220) {
    return ready.then(() => {
      const key = [sym,tf,count].join('|');
      if (!series.has(key)) series.set(key,{sym,tf,count,bars:buildBars(sym,tf,count)});
      return series.get(key).bars;
    });
  }
  async function candles(sym, tf, count=220) {
    await ready;
    return state.massive ? marketCandles(sym,tf,count) : legacyCandles(sym,tf,count);
  }
  const dailyChange = new Map();
  function applyChanges(rows) {
    rows.forEach(q => {
      const reference = dailyChange.get(q.sym);
      if (reference && q.bid !== null) q.chg = (q.bid / reference - 1) * 100;
    });
    return rows;
  }
  async function fetchBars(sym, tf, count) {
    const token = document.querySelector('[name=csrfmiddlewaretoken]').value;
    const reply = await fetch(url, {method:'POST', cache:'no-store',
      headers:{'Content-Type':'application/json','X-CSRFToken':token},
      body:JSON.stringify({action:'history',s:sym,tf:tf.toLowerCase(),n:String(count)})});
    if (!reply.ok) throw Error('Sin historial de Massive para este gráfico.');
    const result = await reply.json();
    return (Array.isArray(result) ? result : result.bars).map(r => ({t:r.time*1000,o:r.open,h:r.high,l:r.low,c:r.close,v:r.volume}));
  }
  function remember(sym, bars) {
    if (!bars.length) return;
    const target = bars[bars.length-1].t - 86400000;
    const prev = bars.slice().reverse().find(r => r.t <= target);
    if (prev) dailyChange.set(sym,prev.c);
  }
  let active = new Set();
  function marketCandles(sym,tf,count=220) {
    const id=sym+'|'+tf;
    if (count<100) return Promise.resolve(series.get(id)?.bars.slice(-count) || []);
    active.delete(id);
    active.add(id);
    let item=series.get(id);
    if (!item) {
      item={sym,tf,bars:[],updated:0};
      series.set(id,item);
    }
    if (!item.loading && Date.now()-item.updated>4000) {
      item.loading=fetchBars(sym,tf,220).then(rows=>{
        item.bars.splice(0,item.bars.length,...rows);
        item.updated=Date.now();
        remember(sym,rows);
      }).catch(()=>{ document.body.classList.add('v2-offline'); })
      .finally(()=>{item.loading=null;});
    }
    return Promise.resolve(item.loading).then(()=>item.bars);
  }
  async function syncCharts() {
    const current=[...document.querySelectorAll('.v2-panel-head .sym')].map(el=>el.textContent.trim());
    const selected=document.querySelector('#v2-symbol-select, select[data-select="sym"], select[data-act="sym"]');
    if(selected) current.push(selected.value);
    const visible=[...active].filter(id=>!current.length || current.includes(id.split('|')[0]));
    await Promise.all(visible.slice(-4).map(async id=>{
      const item=series.get(id);
      if(!item || item.loading) return;
      const rows=await fetchBars(item.sym,item.tf,item.bars.length?3:220);
      rows.forEach(row=>{
        const previous=item.bars.findIndex(b=>b.t===row.t);
        if(previous>=0) item.bars[previous]=row;
        else if(!item.bars.length || row.t>item.bars[item.bars.length-1].t) item.bars.push(row);
      });
      while(item.bars.length>220) item.bars.shift();
      item.updated=Date.now();
      remember(item.sym,item.bars);
    }));
  }
  async function placeOrder(order) {
    await ready;
    if (state.massive && quote(order.sym)?.tradable && !Number.isFinite(quote(order.sym).bid)) throw Error('Sin cotización vigente para operar.');
    if (state.massive && !quote(order.sym)?.tradable) throw Error('Instrumento de consulta. La oferta define los instrumentos que puedes operar.');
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
    pnl:(p,q)=>q && Number.isFinite(q.bid) && Number.isFinite(q.ask) ? (p.side==='buy' ? q.bid-p.entry : p.entry-q.ask)*q.contract*p.lots : null,
    placeOrder, closePosition:id=>send({action:'close',id,period:state.period}),
    modifyPosition:(id,sl,tp)=>{
      const position = state.positions.find(p => p.id === id);
      if (!position) return Promise.reject(Error('Esta posición ya no está abierta.'));
      return send({action:'modify', id, sl, tp, previous_sl:position.sl, previous_tp:position.tp, period:state.period});
    },
    onTick:callback=>{
      if (state.massive) {
        const first = state.quotes.find(q => q.tradable);
        const select = document.querySelector('#v2-symbol-select');
        if (select && first && !quote(select.value)?.tradable) {
          select.value = first.sym;
          select.dispatchEvent(new Event('change',{bubbles:true}));
        }
        const label = document.querySelector('#v2-clock')?.previousElementSibling?.querySelector('.live');
        if (label) label.textContent = 'PAMM · Demo · Massive';
        const ticket = document.querySelector('#v2-ticket');
        const notice = document.createElement('p');
        notice.setAttribute('role', 'status');
        notice.hidden = true;
        ticket?.after(notice);
        const updateTicket = () => {
          const q = quote(select?.value);
          const tradable = q?.tradable && Number.isFinite(q.bid) && Number.isFinite(q.ask);
          const last = q?.last_observed;
          notice.hidden = !q || Number.isFinite(q.bid);
          notice.textContent = notice.hidden ? '' : last
            ? q.name + ' · Última cotización de Massive: ' + last.bid + ' / ' + last.ask + ' · ' + new Date(last.stamp*1000).toLocaleString() + '. Esperando precio para operar.'
            : q.name + ' · Esperando cotización para operar.';
          for (const button of ticket?.querySelectorAll('[data-act="send"],[data-act="submit"]') || []) {
            button.disabled = !tradable;
            button.title = tradable ? '' : q?.tradable ? 'Sin precio reciente' : 'Instrumento de consulta';
          }
          for (const node of document.querySelectorAll('.v2-watch-row .spr')) {
            const row = quote(node.closest('[data-sym]').dataset.sym);
            if (row?.spreadUnit && Number.isFinite(row.bid) && Number.isFinite(row.ask)) {
              node.textContent = ((row.ask - row.bid) / row.spreadUnit).toFixed(1);
            }
          }
        };
        if (ticket) new MutationObserver(updateTicket).observe(ticket,{childList:true});
        document.addEventListener('change',updateTicket);
        const redraw = callback;
        callback = quotes => { redraw(quotes); updateTicket(); };
        updateTicket();
      }
      let busy=false; setInterval(async()=>{
      if (busy || document.hidden) return;
      busy=true;
      try {
        const generation = mutations;
        const snapshot = await read();
        if (generation !== mutations) return;
        const moved = snapshot.minute !== state.minute;
        state = snapshot;
        if (state.massive) {
          applyChanges(snapshot.quotes);
          await syncCharts().catch(() => {});
        } else if (moved) {
          for (const {sym,tf,count,bars} of series.values()) {
            bars.splice(0,bars.length,...buildBars(sym,tf,count));
          }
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
