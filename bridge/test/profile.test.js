'use strict';

/**
 * Prueba de `releaseProfileLocks()` (bridge/lib/profile.js).
 *
 * Casos de la regla 22:
 *   1. Lock con hostname distinto            → se borran los tres archivos.
 *   2. Lock con hostname propio y PID muerto → se borran.
 *   3. Lock con hostname propio y PID vivo   → NO se borra y devuelve error.
 *   4. Sin lock                              → no hace nada, no lanza.
 *
 * Cada caso trabaja en un perfil temporal; nunca se toca data/profiles.
 *
 * Ejecutar: node --test bridge/test/profile.test.js
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync } = require('child_process');

const { releaseProfileLocks, LOCK_FILES } = require(path.join(__dirname, '..', 'lib', 'profile.js'));

function tempProfile() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'qx-profile-'));
}

/** Deja los tres archivos de Chromium en el perfil. */
function writeLocks(dir, hostname, pid) {
  fs.symlinkSync(`${hostname}-${pid}`, path.join(dir, 'SingletonLock'));
  fs.symlinkSync('singleton-cookie', path.join(dir, 'SingletonCookie'));
  fs.symlinkSync('singleton-socket', path.join(dir, 'SingletonSocket'));
}

function exists(dir, name) {
  try {
    fs.lstatSync(path.join(dir, name));
    return true;
  } catch (error) {
    return false;
  }
}

function remaining(dir) {
  return LOCK_FILES.filter((name) => exists(dir, name));
}

/** PID que ya existió y murió: se lanza un hijo y se espera a que termine. */
function deadPid() {
  const child = spawnSync(process.execPath, ['-e', ''], { stdio: 'ignore' });
  assert.ok(child.pid, 'el hijo de prueba debió dejar un PID');
  assert.ok(!fs.existsSync(`/proc/${child.pid}`), 'el PID del hijo ya no debe existir');
  return child.pid;
}

test('1) lock con hostname distinto: se borran SingletonLock, SingletonCookie y SingletonSocket', () => {
  const dir = tempProfile();
  writeLocks(dir, 'otro-host', 9632);
  const lineas = [];

  const res = releaseProfileLocks(dir, { log: (m) => lineas.push(m) });

  assert.deepStrictEqual(res.released.sort(), [...LOCK_FILES].sort());
  assert.deepStrictEqual(remaining(dir), []);
  assert.strictEqual(res.error, null);
  assert.strictEqual(lineas.length, 1, 'el borrado queda registrado en el log');
});

test('2) lock con hostname propio y PID inexistente: se borran los tres', () => {
  const dir = tempProfile();
  writeLocks(dir, os.hostname(), deadPid());
  const lineas = [];

  const res = releaseProfileLocks(dir, { log: (m) => lineas.push(m) });

  assert.deepStrictEqual(res.released.sort(), [...LOCK_FILES].sort());
  assert.deepStrictEqual(remaining(dir), []);
  assert.strictEqual(res.error, null);
  assert.match(lineas[0], /ya no vive/);
});

test('3) lock con hostname propio y PID vivo: NO se borra y devuelve error', () => {
  const dir = tempProfile();
  writeLocks(dir, os.hostname(), process.pid);

  const res = releaseProfileLocks(dir, { log: () => {} });

  assert.deepStrictEqual(res.released, []);
  assert.strictEqual(res.inUseBy, process.pid);
  assert.strictEqual(res.error, `perfil en uso por PID ${process.pid}`);
  assert.deepStrictEqual(remaining(dir).sort(), [...LOCK_FILES].sort(), 'los tres siguen ahí');
});

test('4) sin lock: no hace nada y no lanza', () => {
  const dir = tempProfile();
  const lineas = [];

  let res = null;
  assert.doesNotThrow(() => {
    res = releaseProfileLocks(dir, { log: (m) => lineas.push(m) });
  });
  assert.deepStrictEqual(res.released, []);
  assert.strictEqual(res.error, null);
  assert.deepStrictEqual(lineas, []);
  assert.deepStrictEqual(fs.readdirSync(dir), [], 'el perfil queda intacto');
});
