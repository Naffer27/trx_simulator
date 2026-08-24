/*
 * simulator/tests_frontend/test_o6d2_xauusd_frontend.test.js
 *
 * O.6d-2 — XAU/USD (Gold) frontend activation.
 *
 * XAU/USD was "metadata only" before this block (present in CONTRACT_SIZE/
 * QUOTE_CURRENCY/LOT_SPECS but never in SYMS/ALL_SYMBOLS/#mhdrSymSel/
 * #rcWatchlist, and priceFormatFor() had no branch for it — it fell
 * through to the 5-decimal forex default). This block:
 *   1. Made XAU/USD a real, selectable symbol (SYMS/ALL_SYMBOLS/selectors).
 *   2. Added a priceFormatFor() branch: precision 2 / minMove 0.01,
 *      matching what LOT_SPECS/CONTRACT_SIZE/the other 3 quote-formatting
 *      helpers already assumed.
 *
 * Same technique as test_o6c1x_cross_panel_pnl.test.js /
 * test_o6c_qty_precision_and_pending_lines.test.js throughout: the ACTUAL
 * source is extracted verbatim from dashboard.html via balanced-brace
 * matching (never reimplemented) into an isolated vm context. No new
 * dependency — node:test + node:vm only.
 *
 * Run with: node --test simulator/tests_frontend/
 */
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function extractBalancedBraces(content, startIdx) {
  const i = content.indexOf('{', startIdx);
  let depth = 0, j = i;
  while (j < content.length) {
    if (content[j] === '{') depth++;
    else if (content[j] === '}') {
      depth--;
      if (depth === 0) return content.slice(startIdx, j + 1);
    }
    j++;
  }
  throw new Error('unbalanced braces starting at ' + startIdx);
}

function extractStatement(content, marker) {
  const idx = content.indexOf(marker);
  if (idx === -1) throw new Error('marker not found: ' + marker);
  const braced = extractBalancedBraces(content, idx);
  return content.slice(idx, idx + braced.length + 1); // include trailing ';'
}

function extractFunction(content, marker) {
  const idx = content.indexOf(marker);
  if (idx === -1) throw new Error('marker not found: ' + marker);
  return content.slice(idx, idx + extractBalancedBraces(content, idx).length);
}

/* For statements that aren't `{...}`-delimited (a single arrow-function
   assignment, or an array literal like SYMS/ALL_SYMBOLS which uses `[...]`,
   not `{...}` — extractBalancedBraces only balances curly braces and would
   latch onto an unrelated `{` far later in the file) — grab up to the
   first top-level `;` after the marker instead. */
function extractToSemicolon(content, marker) {
  const idx = content.indexOf(marker);
  if (idx === -1) throw new Error('marker not found: ' + marker);
  const end = content.indexOf(';', idx);
  return content.slice(idx, end + 1);
}

function readDashboard() {
  const filePath = path.join(__dirname, '..', 'templates', 'simulator', 'dashboard.html');
  return fs.readFileSync(filePath, 'utf8');
}

function makeSandbox() {
  const content = readDashboard();
  const src = [
    extractToSemicolon(content, 'const priceFormatFor='),
    extractStatement(content, 'const LOT_SPECS = {'),
    extractFunction(content, 'function getLotDecimals(sym)'),
    extractStatement(content, 'const CONTRACT_SIZE = {'),
    extractFunction(content, 'function getContractSize(sym)'),
    extractStatement(content, 'const QUOTE_CURRENCY = {'),
    extractToSemicolon(content, 'const SYMS=['),
    extractToSemicolon(content, 'const ALL_SYMBOLS=['),
    // The block above is copied verbatim from dashboard.html and declares
    // everything with `const` — vm.runInContext() gives `const`/`let`
    // top-level bindings lexical scope only, never a property on the
    // sandbox global (unlike `var`/`function`, which do attach). This
    // thin accessor — not part of the real source, adds no logic of its
    // own — just exposes those same bindings to the test via closure so
    // assertions can reach them.
    'function __expose(){return {priceFormatFor, LOT_SPECS, CONTRACT_SIZE, QUOTE_CURRENCY, SYMS, ALL_SYMBOLS, getLotDecimals, getContractSize};}',
  ].join('\n');
  const sandbox = {};
  vm.createContext(sandbox);
  vm.runInContext(src, sandbox);
  return sandbox.__expose();
}

/* ═══════════════════════════════════════════════════════════════════
   XAU/USD is a real, selectable symbol now
   ═══════════════════════════════════════════════════════════════════ */

test('O.6d-2 — XAU/USD is present in SYMS (desktop panel selector)', () => {
  const sb = makeSandbox();
  assert.ok(sb.SYMS.includes('XAU/USD'));
});

test('O.6d-2 — XAU/USD is present in ALL_SYMBOLS (quotes/watchlist source)', () => {
  const sb = makeSandbox();
  assert.ok(sb.ALL_SYMBOLS.includes('XAU/USD'));
});

test('O.6d-2 — dashboard.html renders XAU/USD in #mhdrSymSel and #rcWatchlist', () => {
  const html = readDashboard();
  const selStart = html.indexOf('id="mhdrSymSel"');
  const selEnd = html.indexOf('</select>', selStart);
  assert.ok(html.slice(selStart, selEnd).includes('value="XAU/USD"'));

  const wlStart = html.indexOf('id="rcWatchlist"');
  const wlEnd = html.indexOf('</div>', wlStart);
  assert.ok(html.slice(wlStart, wlEnd).includes('data-sym="XAU/USD"'));
});

/* ═══════════════════════════════════════════════════════════════════
   Price precision — the exact inconsistency this block fixed
   ═══════════════════════════════════════════════════════════════════ */

test('O.6d-2 — priceFormatFor(XAU/USD) is precision 2 / minMove 0.01, not the 5-decimal forex default', () => {
  const sb = makeSandbox();
  const fmt = sb.priceFormatFor('XAU/USD');
  assert.strictEqual(fmt.precision, 2);
  assert.strictEqual(fmt.minMove, 0.01);
});

test('O.6d-2 — priceFormatFor(XAG/USD) also gets the metals branch (same fix, symbol still disabled elsewhere)', () => {
  const sb = makeSandbox();
  const fmt = sb.priceFormatFor('XAG/USD');
  assert.strictEqual(fmt.precision, 2);
  assert.strictEqual(fmt.minMove, 0.01);
});

test('O.6d-2 — priceFormatFor(EUR/USD) is unaffected: still 5 decimals', () => {
  const sb = makeSandbox();
  const fmt = sb.priceFormatFor('EUR/USD');
  assert.strictEqual(fmt.precision, 5);
  assert.strictEqual(fmt.minMove, 0.00001);
});

test('O.6d-2 — priceFormatFor(BTCUSD) is unaffected: still 2 decimals / 0.01', () => {
  const sb = makeSandbox();
  const fmt = sb.priceFormatFor('BTCUSD');
  assert.strictEqual(fmt.precision, 2);
  assert.strictEqual(fmt.minMove, 0.01);
});

/* ═══════════════════════════════════════════════════════════════════
   Lot / contract / quote-currency metadata (pre-existing, reconfirmed)
   ═══════════════════════════════════════════════════════════════════ */

test('O.6d-2 — getLotDecimals(XAU/USD) is 2 (0.01 lot precision, not 3 like BTC)', () => {
  const sb = makeSandbox();
  assert.strictEqual(sb.getLotDecimals('XAU/USD'), 2);
  assert.strictEqual((0.01).toFixed(sb.getLotDecimals('XAU/USD')), '0.01');
  assert.strictEqual((0.10).toFixed(sb.getLotDecimals('XAU/USD')), '0.10');
  assert.strictEqual((1.00).toFixed(sb.getLotDecimals('XAU/USD')), '1.00');
});

test('O.6d-2 — BTCUSD keeps lot precision 3 (O.6c fix untouched by this block)', () => {
  const sb = makeSandbox();
  assert.strictEqual(sb.getLotDecimals('BTCUSD'), 3);
  assert.strictEqual((0.001).toFixed(sb.getLotDecimals('BTCUSD')), '0.001');
});

test('O.6d-2 — getContractSize(XAU/USD) is 100 (1 lot = 100 troy oz)', () => {
  const sb = makeSandbox();
  assert.strictEqual(sb.getContractSize('XAU/USD'), 100);
});

test('O.6d-2 — QUOTE_CURRENCY[XAU/USD] is USD (no conversion needed, no-op path in computeRawPnL)', () => {
  const sb = makeSandbox();
  assert.strictEqual(sb.QUOTE_CURRENCY['XAU/USD'], 'USD');
});
