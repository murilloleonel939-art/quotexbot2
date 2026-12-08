'use strict';

/**
 * Resolución de dependencias sin `npm install`.
 *
 * En este entorno `puppeteer-core` y `ws` viven en la instalación global de Node
 * (`/root/.npm-global/lib/node_modules`, con `ws` anidado dentro de
 * `puppeteer-core/node_modules`). Probamos: el `require` normal, `QB_NODE_MODULES`,
 * `npm root -g` y las rutas globales habituales.
 */

const path = require('path');
const { execSync } = require('child_process');

const cache = new Map();

function candidateRoots() {
  const roots = [];
  if (process.env.QB_NODE_MODULES) roots.push(process.env.QB_NODE_MODULES);
  try {
    const globalRoot = execSync('npm root -g', { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim();
    if (globalRoot) roots.push(globalRoot);
  } catch (error) {
    /* npm puede no estar disponible: seguimos con las rutas fijas */
  }
  roots.push(
    '/root/.npm-global/lib/node_modules',
    '/usr/local/lib/node_modules',
    '/usr/lib/node_modules'
  );
  return Array.from(new Set(roots.filter(Boolean)));
}

function load(name) {
  if (cache.has(name)) return cache.get(name);
  try {
    const mod = require(name);
    cache.set(name, mod);
    return mod;
  } catch (error) {
    /* seguimos probando */
  }
  for (const root of candidateRoots()) {
    const candidates = [
      path.join(root, name),
      path.join(root, 'puppeteer-core', 'node_modules', name),
      path.join(root, '@puppeteer', 'browsers', 'node_modules', name)
    ];
    for (const candidate of candidates) {
      try {
        const mod = require(candidate);
        cache.set(name, mod);
        return mod;
      } catch (error) {
        /* siguiente candidato */
      }
    }
  }
  throw new Error(
    `módulo "${name}" no encontrado. Probado: require(${name}) y ${candidateRoots().join(', ')}. ` +
      'Define QB_NODE_MODULES si está en otra ruta.'
  );
}

function chromiumPath() {
  return (
    process.env.QB_CHROME ||
    '/root/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome'
  );
}

/**
 * Normaliza claves snake_case a camelCase.
 *
 * Python envía el payload con nombres `snake_case` (`proxy_user`, `is_demo`,
 * `profile_root`…). Si no se normalizan, `args.proxyUser` queda `undefined`, no
 * se llama a `page.authenticate()` y Chromium falla con
 * `net::ERR_INVALID_AUTH_CREDENTIALS` contra el proxy.
 */
function toCamel(key) {
  return String(key).replace(/_([a-z0-9])/g, (match, char) => char.toUpperCase());
}

function normalizeKeys(object) {
  const out = {};
  for (const [key, value] of Object.entries(object || {})) {
    out[toCamel(key)] = value;
  }
  return out;
}

function parseArgs(argv) {
  const args = argv.slice(2);
  const out = {};
  for (let i = 0; i < args.length; i += 1) {
    const token = args[i];
    if (token === '--json' && i + 1 < args.length) {
      Object.assign(out, normalizeKeys(JSON.parse(args[i + 1])));
      i += 1;
    } else if (token.startsWith('--')) {
      const key = token.slice(2).replace(/-([a-z])/g, (m, c) => c.toUpperCase());
      const value = i + 1 < args.length && !args[i + 1].startsWith('--') ? args[i + 1] : 'true';
      out[key] = value;
      if (value !== 'true') i += 1;
    }
  }
  return out;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

module.exports = { load, chromiumPath, parseArgs, sleep, candidateRoots, normalizeKeys, toCamel };
