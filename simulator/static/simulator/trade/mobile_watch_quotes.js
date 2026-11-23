/* One display-only stream; never creates a trading connection or sends orders. */
window.MobileWatchQuotes = function(options) {
  'use strict';
  const quotes=new Map(), symbols=new Set(options.symbols);
  let socket=null, retry=null, heartbeat=null, paused=false, destroyed=false;
  function clearQuotes(){const old=Array.from(quotes.keys());quotes.clear();old.forEach(s=>options.changed(s));}
  function open(){
    if(paused||destroyed||socket)return;
    const url=new URL(options.url());
    if(!/^\/ws\/trading\/\d+\/$/.test(url.pathname))return;
    url.pathname=url.pathname.replace('/ws/trading/','/ws/watchlist/');url.search='';
    const current=new WebSocket(url.toString());socket=current;
    current.onopen=()=>{if(socket!==current)return;heartbeat=setInterval(()=>{if(current.readyState===WebSocket.OPEN)current.send(JSON.stringify({action:'ping'}));},15000);};
    current.onmessage=(event)=>{
      if(socket!==current)return;
      let m;try{m=JSON.parse(event.data);}catch(_){return;}
      if(m.type!=='tick'||!symbols.has(m.symbol))return;
      const bid=Number(m.bid),ask=Number(m.ask),at=Number(m.time)*1000,age=Date.now()-at;
      if(m.bid==null||m.ask==null||!Number.isFinite(bid)||!Number.isFinite(ask)||bid<=0||ask<bid||!Number.isFinite(at)||age>15000||age< -5000||m.source==='sim')return;
      quotes.set(m.symbol,{bid,ask,at});options.changed(m.symbol);
    };
    current.onclose=(event)=>{if(socket!==current)return;socket=null;clearInterval(heartbeat);clearQuotes();if(!paused&&!destroyed&&![4401,4403].includes(event.code))retry=setTimeout(open,3000);};
  }
  function pause(){paused=true;clearTimeout(retry);clearInterval(heartbeat);const old=socket;socket=null;if(old)old.close();clearQuotes();}
  const expiry=setInterval(()=>{quotes.forEach((q,s)=>{if(Date.now()-q.at>15000){quotes.delete(s);options.changed(s);}});},1000);
  open();
  return {get(s){const q=quotes.get(s);return q&&Date.now()-q.at<=15000?q:null;},setActive(){},pause,
    resume(){if(destroyed)return;paused=false;open();},destroy(){destroyed=true;pause();clearInterval(expiry);}};
};
