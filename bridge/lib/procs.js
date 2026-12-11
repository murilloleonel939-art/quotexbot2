'use strict';

/**
 * Localizar y matar procesos del navegador.
 *
 * Regla del dueño: **cuando se obtiene el SSID no debe quedar ningún Chromium
 * vivo**; a partir de ahí sólo se pide por WebSocket. El navegador sólo se abre
 * otra vez si el SSID vence (para renovarlo).
 *
 * Aquí no hay ps ni pgrep (la imagen no los trae): se lee el cmdline de cada
 * proceso en /proc, que sí
 * existe en Linux y no depende de binarios externos. Sólo se tocan procesos cuyo
 * `--user-data-dir=` cae dentro del perfil indicado, así que jamás se mata un
 * navegador ajeno.
 */

const fs = require('fs');
const path = require('path');

function procCmdlines() {
  let entries = [];
  try {
    entries = fs.readdirSync('/proc');
  } catch (error) {
    return [];
  }
  const out = [];
  for (const name of entries) {
    if (!/^\d+$/.test(name)) continue;
    let raw = null;
    try {
      raw = fs.readFileSync(path.join('/proc', name, 'cmdline'));
    } catch (error) {
      continue;
    }
    if (!raw || raw.length === 0) continue;
    const argv = raw.toString('utf8').split('\0').filter(Boolean);
    if (argv.length) out.push({ pid: Number(name), argv });
  }
  return out;
}

function resolveSafe(target) {
  try {
    return path.resolve(target);
  } catch (error) {
    return String(target);
  }
}

function isInside(target, root) {
  const resolved = resolveSafe(target);
  return resolved === root || resolved.startsWith(root + path.sep);
}

/** PIDs de Chromium/Chrome cuyo perfil vive bajo `profileDir`. */
function chromiumPidsForProfile(profileDir) {
  if (!profileDir) return [];
  const root = resolveSafe(profileDir);
  const pids = [];
  for (const { pid, argv } of procCmdlines()) {
    if (pid === process.pid) continue;
    if (!path.basename(argv[0] || '').toLowerCase().includes('chrom')) continue;
    for (const argument of argv) {
      if (!argument.startsWith('--user-data-dir=')) continue;
      if (isInside(argument.slice('--user-data-dir='.length), root)) {
        pids.push(pid);
        break;
      }
    }
  }
  return pids;
}

/**
 * Mata los Chromium del perfil. `sync=true` no espera (para `process.on('exit')`,
 * donde no se pueden usar temporizadores) y va directo a SIGKILL.
 */
function killChromiumForProfile(profileDir, options) {
  const opts = options || {};
  const pids = chromiumPidsForProfile(profileDir);
  if (!pids.length) return 0;
  for (const pid of pids) {
    try {
      process.kill(pid, opts.sync ? 'SIGKILL' : 'SIGTERM');
    } catch (error) {
      /* ya murió */
    }
  }
  if (opts.sync) return pids.length;
  const deadline = Date.now() + 1500;
  const alive = () => pids.filter((pid) => {
    try {
      process.kill(pid, 0);
      return true;
    } catch (error) {
      return false;
    }
  });
  while (Date.now() < deadline && alive().length) {
    sleepSync(100);
  }
  for (const pid of alive()) {
    try {
      process.kill(pid, 'SIGKILL');
    } catch (error) {
      /* ya murió */
    }
  }
  return pids.length;
}

/** Dormir sin `await`: en Node sí se permite `Atomics.wait` en el hilo principal. */
function sleepSync(ms) {
  try {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
  } catch (error) {
    const until = Date.now() + ms;
    while (Date.now() < until) {
      /* último recurso */
    }
  }
}

module.exports = { procCmdlines, chromiumPidsForProfile, killChromiumForProfile };
