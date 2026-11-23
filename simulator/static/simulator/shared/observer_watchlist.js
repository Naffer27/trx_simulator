(function () {
  'use strict';
  const symbols = ['SOLUSD','LTCUSD','XRPUSD','ADAUSD','DOGEUSD','BCHUSD'];
  function fresh(q, now) {
    return !!(q && q.fresh && q.readonly && Number.isFinite(q.timestamp) && now-q.timestamp>=0 && now-q.timestamp<=15);
  }
  if (typeof module !== 'undefined' && module.exports) module.exports = {fresh:fresh};
  if (typeof document === 'undefined') return;
  document.querySelectorAll('[data-observer-url]').forEach(function (box) {
    if (box.dataset.started) return;
    box.dataset.started = '1';
    const rows = new Map(); let quotes = new Map(); let active = false;
    symbols.forEach(function (s) {
      const row=document.createElement('div');row.className='money-observer-row';
      const name=document.createElement('b');name.textContent=s;
      const values=document.createElement('div');values.className='money-observer-values';
      row.append(name,values);box.querySelector('.money-observer-list').append(row);
      rows.set(s,{row:row,values:values});
    });
    function render() {
      const input=document.getElementById('mobMarketSearch');
      const search=input ? input.value.trim().toUpperCase().replace(/[^A-Z0-9]/g,'') : '';
      const chip=document.querySelector('#mobMarketChips [aria-pressed="true"]');
      const category=chip ? chip.dataset.category : 'ALL';
      const categoryOK=category==='ALL'||category==='crypto';
      let visible=0;
      rows.forEach(function (entry,s) {
        entry.row.hidden=!categoryOK || (search && !s.includes(search));
        if (!entry.row.hidden) visible++;
        const q=quotes.get(s);const value=entry.values;value.replaceChildren();
        if (!fresh(q,Date.now()/1000)) {value.textContent='Sin precio reciente';return;}
        const bid=document.createElement('span');bid.className='money-observer-bid';bid.textContent=q.bid;
        const ask=document.createElement('span');ask.className='money-observer-ask';ask.textContent=q.ask;
        const detail=document.createElement('small');detail.textContent='Spread '+q.spread+' USD · Solo consulta';
        value.append(bid,document.createTextNode(' / '),ask,detail);
      });
      box.hidden=!active || !visible;
    }
    async function poll() {
      if (!document.hidden) {
        try {
          const response=await fetch(box.dataset.observerUrl,{credentials:'same-origin',cache:'no-store',headers:{Accept:'application/json'},signal:AbortSignal.timeout(5000)});
          if (!response.ok) throw new Error('quote_unavailable');
          const data=await response.json();active=data.enabled===true;
          quotes=new Map((data.quotes||[]).filter(q=>symbols.includes(q.symbol)).map(q=>[q.symbol,q]));
        } catch (_) {quotes.clear();}
        render();
      }
      setTimeout(poll,3000);
    }
    const search=document.getElementById('mobMarketSearch');if(search) search.addEventListener('input',render);
    const chips=document.getElementById('mobMarketChips');if(chips) chips.addEventListener('click',()=>setTimeout(render,0));
    setInterval(render,1000);
    poll();
  });
})();
