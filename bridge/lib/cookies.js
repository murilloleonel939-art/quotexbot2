'use strict';

/**
 * Lectura de las cookies del perfil de Chromium, sin abrir el navegador.
 *
 * El intento de WebSocket directo (`stream.js`) necesita `cf_clearance` del
 * perfil que dejó el login. Chromium guarda las cookies en
 * `<perfil>/Default/Cookies` (SQLite) y cifra el valor: en Linux, sin llavero,
 * con AES-128-CBC, clave PBKDF2("peanuts", "saltysalt", 1 iteración) e IV de 16
 * espacios, y prefijo `v10`. Eso se descifra aquí con `crypto`, sin dependencias.
 *
 * Se usa `node:sqlite` (Node ≥ 22.5). Si no está, se devuelve cadena vacía y el
 * llamante sigue sin cookies: degradar no rompe el camino que hoy funciona.
 */

const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');

function cookieDbPath(profileDir) {
  const candidates = [
    path.join(profileDir, 'Default', 'Cookies'),
    path.join(profileDir, 'Cookies')
  ];
  for (const candidate of candidates) {
    try {
      if (fs.statSync(candidate).isFile()) return candidate;
    } catch (error) {
      /* siguiente */
    }
  }
  return '';
}

function decryptValue(raw, host) {
  const buffer = Buffer.from(raw);
  if (buffer.length === 0) return '';
  const prefix = buffer.subarray(0, 3).toString('utf8');
  if (prefix !== 'v10' && prefix !== 'v11') {
    return buffer.toString('utf8');
  }
  try {
    const key = crypto.pbkdf2Sync('peanuts', 'saltysalt', 1, 16, 'sha1');
    const iv = Buffer.alloc(16, ' ');
    const decipher = crypto.createDecipheriv('aes-128-cbc', key, iv);
    const clear = Buffer.concat([decipher.update(buffer.subarray(3)), decipher.final()]);
    // Chromium moderno antepone SHA256(host_key) (32 bytes) al valor real.
    if (host && clear.length > 32) {
      const digest = crypto.createHash('sha256').update(String(host)).digest();
      if (clear.subarray(0, 32).equals(digest)) {
        return clear.subarray(32).toString('utf8');
      }
    }
    return clear.toString('utf8');
  } catch (error) {
    return '';
  }
}

/**
 * Cookies vigentes del perfil: `[{ host, name, value }]`.
 * Nunca lanza: un perfil sin cookies devuelve lista vacía.
 */
function readCookies(profileDir) {
  if (!profileDir) return [];
  const file = cookieDbPath(profileDir);
  if (!file) return [];
  // Copia a temporal: sqlite puede estar bloqueado por el propio navegador.
  const temp = path.join(
    os.tmpdir(),
    `qb-cookies-${process.pid}-${Date.now()}-${Math.random().toString(36).slice(2)}.db`
  );
  let DatabaseSync = null;
  try {
    ({ DatabaseSync } = require('node:sqlite'));
  } catch (error) {
    return [];
  }
  let rows = [];
  try {
    fs.copyFileSync(file, temp);
    const db = new DatabaseSync(temp, { readOnly: true });
    rows = db
      .prepare(
        // `expires_utc` es int64 en microsegundos: como número desborda el
        // entero seguro de JavaScript y `node:sqlite` lanza. Se pide como texto.
        'SELECT host_key, name, value, encrypted_value, ' +
          'CAST(expires_utc AS TEXT) AS expires_utc FROM cookies'
      )
      .all();
    db.close();
  } catch (error) {
    return [];
  } finally {
    try {
      fs.unlinkSync(temp);
    } catch (error) {
      /* limpieza best-effort */
    }
  }

  const nowSeconds = Date.now() / 1000;
  // `expires_utc` va en microsegundos desde 1601-01-01.
  const unixEpochOffset = 11644473600;
  const out = [];
  for (const row of rows) {
    let value = row.value || '';
    if (!value) value = decryptValue(row.encrypted_value || '', row.host_key);
    if (!value) continue;
    const expires = Number(row.expires_utc) || 0;
    if (expires > 0 && expires / 1e6 - unixEpochOffset < nowSeconds) continue;
    out.push({ host: String(row.host_key || ''), name: String(row.name || ''), value });
  }
  return out;
}

/** `Cookie: ...` con las cookies pedidas (más `laravel_session`) para Quotex. */
function readCookieHeader(profileDir, names) {
  const wanted = new Set(names || []);
  const cookies = readCookies(profileDir).filter(
    (cookie) =>
      /(^|\.)quotex\.com$/.test(cookie.host) &&
      (wanted.size === 0 || wanted.has(cookie.name) || cookie.name === 'laravel_session')
  );
  return cookies.map((cookie) => `${cookie.name}=${cookie.value}`).join('; ');
}

module.exports = { readCookies, readCookieHeader, decryptValue };
