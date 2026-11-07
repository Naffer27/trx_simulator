/* =========================================================
   Money Broker — comportamiento compartido
   - Tema día/noche: ?tema=dia en la URL, o MB.setTheme('dia'|'noche').
     Se recuerda en localStorage.
   - Formatos de dinero/precio.
   ========================================================= */
(function () {
  var KEY = 'mb-tema';

  function readSaved() {
    try { return localStorage.getItem(KEY); } catch (e) { return null; }
  }

  function setTheme(t) {
    if (t !== 'dia' && t !== 'noche') return;
    document.documentElement.setAttribute('data-theme', t);
    try { localStorage.setItem(KEY, t); } catch (e) {}
  }

  var fromUrl = new URLSearchParams(location.search).get('tema');
  setTheme(fromUrl || readSaved() || 'noche');

  function fmt(v, d) {
    d = d === undefined ? 2 : d;
    return v.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  }
  function money(v) {
    return (v < 0 ? '−$' : '+$') + fmt(Math.abs(v));
  }

  // Botones tipo "seg"/chips: marca el seleccionado dentro de un grupo
  function group(container, attr, onChange) {
    container.addEventListener('click', function (e) {
      var b = e.target.closest('button');
      if (!b || !container.contains(b)) return;
      container.querySelectorAll('button').forEach(function (x) { x.setAttribute(attr, 'false'); });
      b.setAttribute(attr, 'true');
      if (onChange) onChange(b);
    });
  }

  window.MB = { setTheme: setTheme, fmt: fmt, money: money, group: group };
})();
