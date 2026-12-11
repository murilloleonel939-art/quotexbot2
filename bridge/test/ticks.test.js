'use strict';

/**
 * Prueba de `rememberTicks()` (bridge/stream.js).
 *
 * Campos por frame que llegan de Quotex:
 *   ["EURUSD_otc", 1796770213.2, 1.0765, 0]   ← formato real (asset primero)
 *   [1796770213.2, 1.0765, 0]                 ← formato corto (sin asset)
 *
 * El bug: se elegía el layout mirando el tipo de `row[1]`, así que en el formato
 * real se guardaba `[ts, ts]` (el timestamp como precio).
 *
 * Ojo con la ventana: `rememberTicks` recorta todo lo anterior a
 * `Date.now()/1000 - 900`, así que las filas de prueba usan un ts reciente para
 * poder observar el buffer.
 *
 * Ejecutar: node --test bridge/test/ticks.test.js
 */

const test = require('node:test');
const assert = require('node:assert');
const path = require('path');

const stream = require(path.join(__dirname, '..', 'stream.js'));
const { rememberTicks, liveTicks } = stream;

function reset(asset) {
  liveTicks.delete(asset);
}

test('formato real [asset, ts, price, dir] guarda ts y price, no ts dos veces', () => {
  const ts = Math.floor(Date.now() / 1000) - 2;
  const price = 1.2345;
  reset('ASSET_otc');
  rememberTicks('ASSET_otc', [['ASSET_otc', ts, price, 0]]);
  assert.deepStrictEqual(liveTicks.get('ASSET_otc'), [[ts, price]]);
});

test('formato corto [ts, price, dir] guarda los mismos valores', () => {
  const ts = Math.floor(Date.now() / 1000) - 2;
  const price = 1.2345;
  reset('CORTO');
  rememberTicks('CORTO', [[ts, price, 0]]);
  assert.deepStrictEqual(liveTicks.get('CORTO'), [[ts, price]]);
});

test('fila inválida ["X", "no-num", null] se descarta sin lanzar', () => {
  reset('MALA');
  assert.doesNotThrow(() => rememberTicks('MALA', [['X', 'no-num', null]]));
  assert.deepStrictEqual(liveTicks.get('MALA'), []);
});

test('fila con ts/price no finitos (NaN, null, undefined) se descarta', () => {
  const malas = [
    ['A_otc', NaN, 1.2, 0],
    ['A_otc', Math.floor(Date.now() / 1000), null, 0],
    ['A_otc', Math.floor(Date.now() / 1000), Infinity, 0],
    [Math.floor(Date.now() / 1000), NaN],
    [Math.floor(Date.now() / 1000)],
    [],
    null,
    'no-es-fila'
  ];
  reset('RARAS');
  assert.doesNotThrow(() => rememberTicks('RARAS', malas));
  assert.deepStrictEqual(liveTicks.get('RARAS'), []);
});

test('la ventana de 900 s sigue recortando ticks viejos', () => {
  reset('VIEJA');
  rememberTicks('VIEJA', [['VIEJA_otc', 1700000000, 1.2345, 0]]);
  assert.deepStrictEqual(liveTicks.get('VIEJA'), []);
});
