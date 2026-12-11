'use strict';

/**
 * Liberar el perfil de Chromium cuando queda bloqueado por un proceso muerto.
 *
 * Qué pasó en producción: al reconstruir el contenedor, el Chromium viejo murió
 * sin borrar `SingletonLock` del volumen `data/profiles/<perfil>`. El contenedor
 * nuevo tiene otro hostname, así que Chromium lee el lock como de "otra
 * computadora" y se niega a arrancar:
 *
 *   ERROR:chrome/browser/process_singleton_posix.cc:367] The profile appears to
 *   be in use by another Chromium process (9632) on another computer (...).
 *   ...delete the files SingletonLock, SingletonCookie, SingletonSocket...
 *
 * El `SingletonLock` es un symlink cuyo destino es `"<hostname>-<pid>"`. Este
 * módulo lo lee y sólo borra los tres archivos cuando el lock no puede ser de un
 * Chromium vivo **de este host**; si lo es, no se toca nada y se devuelve el
 * error para que el llamador abra otro perfil.
 *
 * Sin `ps` ni `pgrep` (la imagen no los trae): la vida del PID se comprueba en
 * `/proc/<pid>`, igual que en `lib/procs.js`.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');

// Los tres archivos que Chromium deja en el perfil y que impiden reabrirlo.
const LOCK_FILES = ['SingletonLock', 'SingletonCookie', 'SingletonSocket'];

/**
 * ¿El PID sigue vivo? Se lee `/proc/<pid>/stat`; un proceso zombie (Z) ya no
 * cuenta como vivo aunque su entrada en /proc exista.
 */
function pidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  let raw = null;
  try {
    raw = fs.readFileSync(path.join('/proc', String(pid), 'stat'), 'utf8');
  } catch (error) {
    return false;
  }
  const close = raw.lastIndexOf(')');
  if (close === -1) return true;
  const state = raw.slice(close + 1).trim().charAt(0);
  return state !== 'Z' && state !== 'X';
}

/** Destino del `SingletonLock` (o su contenido si fuera un archivo normal). */
function readLockTarget(userDataDir) {
  const lockPath = path.join(userDataDir, 'SingletonLock');
  let stats = null;
  try {
    stats = fs.lstatSync(lockPath);
  } catch (error) {
    return null; // no hay lock
  }
  try {
    if (stats.isSymbolicLink()) return fs.readlinkSync(lockPath);
    return fs.readFileSync(lockPath, 'utf8').trim();
  } catch (error) {
    return '';
  }
}

/**
 * `"<hostname>-<pid>"` → `{ hostname, pid }`. El hostname puede llevar guiones,
 * así que el PID se separa por el ÚLTIMO guion.
 */
function parseLockTarget(target) {
  if (typeof target !== 'string') return { hostname: '', pid: 0 };
  const cut = target.lastIndexOf('-');
  if (cut <= 0) return { hostname: target, pid: 0 };
  const pid = Number(target.slice(cut + 1));
  return {
    hostname: target.slice(0, cut),
    pid: Number.isInteger(pid) && pid > 0 ? pid : 0
  };
}

/** Borra los tres archivos de lock; devuelve los que existían. */
function removeLockFiles(userDataDir) {
  const removed = [];
  for (const name of LOCK_FILES) {
    try {
      fs.unlinkSync(path.join(userDataDir, name));
      removed.push(name);
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
  }
  return removed;
}

/**
 * Libera el perfil antes de un `puppeteer.launch`.
 *
 * Devuelve `{ released, inUseBy, error }`:
 *   - sin lock            → `{ released: [], inUseBy: null, error: null }`
 *   - lock liberado       → `released` con los archivos borrados
 *   - perfil en uso real  → `error: "perfil en uso por PID N"` (no se borra nada)
 */
function releaseProfileLocks(userDataDir, options) {
  const opts = options || {};
  const log = typeof opts.log === 'function' ? opts.log : () => {};
  const result = { released: [], inUseBy: null, error: null };
  if (!userDataDir) {
    result.error = 'perfil no indicado';
    return result;
  }

  const target = readLockTarget(userDataDir);
  if (target === null) return result; // sin lock: nada que hacer

  const lock = parseLockTarget(target);
  const host = os.hostname();
  if (lock.hostname === host && pidAlive(lock.pid)) {
    // Lock de este host con el proceso todavía vivo: el perfil se está usando.
    result.inUseBy = lock.pid;
    result.error = `perfil en uso por PID ${lock.pid}`;
    return result;
  }

  const motivo = lock.hostname === host
    ? `el PID ${lock.pid} ya no vive`
    : `el lock es de otro host (${lock.hostname || 'desconocido'})`;
  try {
    result.released = removeLockFiles(userDataDir);
  } catch (error) {
    result.error = `no se pudo liberar el perfil: ${error.message || error}`;
    return result;
  }
  if (result.released.length) {
    log(`perfil liberado (${motivo}): ${result.released.join(', ')}`);
  }
  return result;
}

module.exports = {
  releaseProfileLocks,
  pidAlive,
  parseLockTarget,
  LOCK_FILES
};
