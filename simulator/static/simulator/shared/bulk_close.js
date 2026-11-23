/* Only select existing positions. Execution remains on the authenticated trading connection. */
(function (root) {
  'use strict';
  function select(items, side) {
    if (['all', 'buy', 'sell'].indexOf(side) < 0) throw new Error('Selección inválida');
    var seen = new Set();
    return items.filter(function (p) {
      if (p.id == null || seen.has(String(p.id))) return false;
      if (side !== 'all' && String(p.side).toLowerCase() !== side) return false;
      seen.add(String(p.id)); return true;
    }).map(function (p) { return String(p.id); });
  }
  function createRunner() {
    var busy = false;
    return { run: async function (items, side, confirm, close) {
      if (busy) throw new Error('Ya hay un cierre en curso');
      var ids = select(items, side), count = 0, pnl = 0;
      if (!ids.length) return { count: 0, total: 0, pnl: 0 };
      var label = side === 'buy' ? 'las compras' : side === 'sell' ? 'las ventas' : 'todas las posiciones';
      if (!confirm('¿Cerrar ' + label + ' de esta cuenta (' + ids.length + ')? Incluye todos los instrumentos.')) return { cancelled: true, count: 0 };
      busy = true;
      try {
        for (var id of ids) {
          var result = await close(id);
          count++;
          if (result && typeof result.pnl === 'number') pnl += result.pnl;
        }
        return { count: count, total: ids.length, pnl: pnl };
      } catch (error) {
        throw new Error('Cierre detenido: ' + count + ' de ' + ids.length + ' confirmadas. ' + (error.message || 'Revisa Posiciones antes de reintentar.'));
      } finally { busy = false; }
    }};
  }
  root.MoneyBulkClose = { select: select, createRunner: createRunner };
  if (typeof module !== 'undefined') module.exports = root.MoneyBulkClose;
})(typeof window !== 'undefined' ? window : globalThis);
