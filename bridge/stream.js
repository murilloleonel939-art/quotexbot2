'use strict';

/**
 * Bridge de datos: mantiene el WebSocket de Quotex **dentro** de una página ya
 * validada por Cloudflare y lo expone a Python por un WS local en localhost.
 *
 * Por qué así (qx/QX_ACCESO.md §2): el WS directo desde Python devuelve 403
 * (fingerprint TLS/headers). Abierto desde el contexto de una página real,
 * funciona. Por eso hay Chromium headful, aunque el bridge sólo lea datos.
 *
 * Protocolo local (JSON por frame):
 *
 *   → {"id":1,"cmd":"chart","asset":"USDEGP_otc","period":60}
 *   ← {"id":1,"event":"chart","asset":"USDEGP_otc","payload":{candles:[...],history:[...]}}
 *   → {"id":2,"cmd":"instruments"}
 *   ← {"id":2,"event":"instruments","instruments":[[...],...]}
 *   → {"id":3,"cmd":"status"}   ← {"id":3,"event":"status","authorized":true,...}
 *   → {"id":4,"cmd":"subscribe","assets":["A_otc"]}
 *   → {"id":5,"cmd":"ping"}     ← {"id":5,"event":"pong"}
 *
 * Tramas binarias de Quotex: primer byte 0x04 y el resto JSON UTF-8 (NO msgpack).
 *
 * Chrome es **sólo** para el WebSocket: la sesión la obtiene el login HTTP
 * (`bridge/login_http.py`, `curl_cffi`), que deja en `ssid.json` el token, las
 * cookies y el user_agent. Aquí se inyectan antes de navegar; si con ellas
 * Cloudflare cede, nadie escribe credenciales en el navegador.
 *
 * El WS directo desde Node con cookies del perfil (`cf_clearance`) se probó y
 * Cloudflare lo rechazaba siempre con HTTP 403, así que se retiró en vez de
 * dejarlo como rama muerta.
 *
 * Códigos de salida (contrato con engine/supervisor.py):
 *   0 = cierre limpio (SIGTERM) · 3 = autorización fallida (rehacer login)
 *   4 = navegador/Cloudflare no disponible
 *
 * Este proceso **sólo lee datos**: no existe ningún camino de código que envíe
 * órdenes al broker.
 */

const path = require('path');
const fs = require('fs');
const { load, chromiumPath, parseArgs, sleep } = require('./lib/deps');
const { killChromiumForProfile } = require('./lib/procs');
const { releaseProfileLocks } = require('./lib/profile');

const CHALLENGE = /just a moment|verification|attention required|checking your browser/i;
const DEFAULT_UA =
  'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36';
const WS_URL = process.env.QB_WS_URL || 'wss://ws2.quotex.com/socket.io/?EIO=3&transport=websocket';

const EXIT_AUTH_FAILED = 3;
const EXIT_BROWSER_FAILED = 4;
// Challenge de Cloudflare sin ceder: el perfil puede estar contaminado.
const EXIT_CLOUDFLARE = 5;

const cfg = parseArgs(process.argv);
// UA del login HTTP: si Chromium presenta otro distinto, la cookie
// `cf_clearance` no vale y vuelve el challenge. Se puede forzar por entorno.
const UA = cfg.userAgent || process.env.QB_USER_AGENT || DEFAULT_UA;
// Cookies que dejó el login HTTP (`bridge/login_http.py`). Con ellas Chromium
// entra directo al WS sin que nadie escriba usuario y contraseña.
const COOKIES = Array.isArray(cfg.cookies) ? cfg.cookies : [];
const SSID = cfg.ssid || process.env.SSID || '';
const PORT = Number(cfg.port || process.env.QB_BRIDGE_PORT || 8899);
const HOST = cfg.host || '127.0.0.1';
const IS_DEMO = Number(cfg.isDemo === undefined ? process.env.QB_IS_DEMO || 0 : cfg.isDemo);
const PROXY = cfg.proxy || process.env.QB_PROXY || '';
const PROXY_USER = cfg.proxyUser || process.env.QB_PROXY_USER || '';
const PROXY_PASS = cfg.proxyPass || process.env.QB_PROXY_PASS || '';
const PROFILE_ROOT = cfg.profileRoot || path.join(process.cwd(), 'data', 'profiles');
const DEFAULT_PERIOD = Number(cfg.period || 60);
const AUTH_TIMEOUT_MS = Number(cfg.authTimeout || 60000);
const CHART_TIMEOUT_MS = Number(cfg.chartTimeout || 20000);

let page = null;
let browser = null;
let server = null;
let shuttingDown = false;
let authorized = false;
let everAuthorized = false;
let consecutiveFailures = 0;
let instruments = null;
let instrumentsWaiters = [];
const pendingCharts = new Map(); // asset -> {id, resolve, reject, timer}
const seenFrames = { text: 0, bin: 0, ticks: 0 };
// Buffer de ticks en vivo por activo. Los ticks llegan en tiempo real (~1 s),
// mientras que las velas del servidor van 3-5 min por detrás: sin esto, cerrar
// una operación obliga a esperar minutos.
const liveTicks = new Map(); // asset -> [[ts, price], ...]
const TICK_WINDOW_S = 900;
const TICK_MAX = 20000;
let profileInUse = '';

function log(message) {
  console.log(`[stream] ${message}`);
}

process.on('exit', () => {
  // Ningún Chromium del perfil debe sobrevivir al bridge.
  if (profileInUse) killChromiumForProfile(profileInUse, { sync: true });
});

function sendToClients(payload) {
  if (!server) return;
  const text = JSON.stringify(payload);
  server.clients.forEach((client) => {
    if (client.readyState === 1) {
      try {
        client.send(text);
      } catch (error) {
        /* cliente roto */
      }
    }
  });
}

async function shutdown(code, reason) {
  if (shuttingDown) return;
  shuttingDown = true;
  if (reason) log(`cerrando: ${reason}`);
  if (server) {
    try {
      server.close();
    } catch (error) {
      /* noop */
    }
  }
  for (const [, entry] of pendingCharts) {
    clearTimeout(entry.timer);
    try {
      entry.reject(new Error('bridge cerrándose'));
    } catch (error) {
      /* noop */
    }
  }
  pendingCharts.clear();
  if (browser) {
    try {
      await browser.close();
    } catch (error) {
      /* noop */
    }
  }
  if (profileInUse) {
    const muertos = killChromiumForProfile(profileInUse);
    if (muertos) log(`navegador cerrado (${muertos} proceso(s) del perfil)`);
  }
  process.exit(code);
}

// --- procesado de mensajes que llegan de la página -----------------------
function handleTextFrame(data) {
  seenFrames.text += 1;
  if (data.indexOf('s_authorization') !== -1) {
    if (!authorized) {
      authorized = true;
      everAuthorized = true;
      consecutiveFailures = 0;
      log('autorizado contra Quotex (s_authorization)');
      sendToClients({ event: 'auth', ok: true });
      if (instrumentsWaiters.length) {
        const waiters = instrumentsWaiters;
        instrumentsWaiters = [];
        waiters.forEach((waiter) => waiter(instruments));
      }
      if (instruments) sendToClients({ event: 'instruments', count: instruments.length });
    }
    return;
  }
  if (data.indexOf('unauthorized') !== -1) {
    log(`autorización rechazada: ${data.slice(0, 160)}`);
    sendToClients({ event: 'auth', ok: false, message: 'unauthorized' });
    shutdown(EXIT_AUTH_FAILED, 'SSID inválido o caducado');
  }
}

function looksLikeInstruments(payload) {
  return (
    Array.isArray(payload) &&
    payload.length > 0 &&
    Array.isArray(payload[0]) &&
    typeof payload[0][1] === 'string' &&
    payload[0].length >= 6
  );
}

function isTickRow(row) {
  return (
    Array.isArray(row) &&
    row.length >= 3 &&
    typeof row[0] === 'string' &&
    typeof row[1] === 'number' &&
    typeof row[2] === 'number'
  );
}

function rememberTicks(asset, rows) {
  if (!asset || !Array.isArray(rows) || !rows.length) return;
  let buffer = liveTicks.get(asset);
  if (!buffer) {
    buffer = [];
    liveTicks.set(asset, buffer);
  }
  let added = 0;
  for (const row of rows) {
    if (!Array.isArray(row) || row.length < 2) continue;
    // El layout se decide por el tipo de row[0], no por row[1]: en el formato
    // real ["EURUSD_otc", ts, price, dir] el precio también es un número, así
    // que mirar row[1] guardaba [ts, ts] (el timestamp como precio) y corrompía
    // la resolución de señales de engine/scanner.py.
    const offset = typeof row[0] === 'number' ? 0 : 1;
    const ts = row[offset];
    const price = row[offset + 1];
    if (!Number.isFinite(ts) || !Number.isFinite(price)) continue;
    buffer.push([ts, price]);
    added += 1;
  }
  if (!added) return;
  seenFrames.ticks += added;
  const cutoff = Date.now() / 1000 - TICK_WINDOW_S;
  while (buffer.length && buffer[0][0] < cutoff) buffer.shift();
  if (buffer.length > TICK_MAX) buffer.splice(0, buffer.length - TICK_MAX);
}

function handleBinaryFrame(body) {
  seenFrames.bin += 1;
  let payload = null;
  try {
    payload = JSON.parse(body);
  } catch (error) {
    return;
  }
  if (Array.isArray(payload) && payload.length && isTickRow(payload[0])) {
    rememberTicks(payload[0][0], payload);
    sendToClients({ event: 'ticks', asset: payload[0][0], count: payload.length });
    return;
  }
  if (looksLikeInstruments(payload)) {
    instruments = payload;
    log(`instruments/list: ${payload.length} instrumentos`);
    if (instrumentsWaiters.length) {
      const waiters = instrumentsWaiters;
      instrumentsWaiters = [];
      waiters.forEach((waiter) => waiter(instruments));
    }
    sendToClients({ event: 'instruments', count: payload.length });
    return;
  }
  if (payload && typeof payload === 'object' && !Array.isArray(payload) && Array.isArray(payload.candles)) {
    const asset = payload.asset;
    if (Array.isArray(payload.history)) rememberTicks(asset, payload.history);
    const entry = pendingCharts.get(asset);
    if (entry) {
      clearTimeout(entry.timer);
      pendingCharts.delete(asset);
      entry.resolve({ id: entry.id, event: 'chart', asset, payload });
    }
    return;
  }
  if (Array.isArray(payload)) {
    seenFrames.ticks += 1;
  }
}

function handlePageMessage(message) {
  if (!message || typeof message !== 'object') return;
  switch (message.t) {
    case 'open':
      log('socket.io: open');
      break;
    case 'close':
      authorized = false;
      consecutiveFailures += 1;
      log(`socket.io: close (code ${message.code}), fallo consecutivo ${consecutiveFailures}`);
      sendToClients({ event: 'socket', state: 'closed', code: message.code });
      // Si ya se autorizó una vez y la reconexión no prospera, es más rápido que
      // Python rehaga login a seguir insistiendo con un SSID que el servidor cierra.
      if (everAuthorized && consecutiveFailures >= 5) {
        log('la reconexión no prospera: pido login nuevo');
        sendToClients({ event: 'auth', ok: false, message: 'reconnect_failed' });
        shutdown(EXIT_AUTH_FAILED, 'reconexión fallida');
      }
      // Nunca se autorizó y el socket se cierra una y otra vez: el SSID no vale.
      // Se pide login en segundos en vez de esperar 60 s al watchdog.
      if (!everAuthorized && consecutiveFailures >= 3) {
        log('3 cierres sin autorizar: SSID inválido, pido login nuevo');
        sendToClients({ event: 'auth', ok: false, message: 'auth_failed' });
        shutdown(EXIT_AUTH_FAILED, 'sin autorización');
      }
      break;
    case 'error':
      log('socket.io: error');
      break;
    case 'text':
      handleTextFrame(String(message.data));
      break;
    case 'frame':
      if (message.kind === 'bin') handleBinaryFrame(String(message.body));
      break;
    case 'log':
      log(String(message.message));
      break;
    default:
      break;
  }
}

// --- canal de comandos hacia la página -----------------------------------
async function pageSend(command) {
  if (!page) return { ok: false, error: 'página no disponible' };
  try {
    return await page.evaluate((cmd) => window.__qxSend(cmd), command);
  } catch (error) {
    return { ok: false, error: String(error && error.message ? error.message : error) };
  }
}

async function subscribe(asset, period) {
  if (!asset) return { ok: false, error: 'asset requerido' };
  const result = await pageSend({ op: 'raw', data: `42["instruments/update",${JSON.stringify({ asset, period: period || DEFAULT_PERIOD })}]` });
  return result;
}

function waitForInstruments(timeoutMs) {
  if (instruments) return Promise.resolve(instruments);
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      instrumentsWaiters = instrumentsWaiters.filter((waiter) => waiter !== onReady);
      reject(new Error('instruments/list no llegó a tiempo'));
    }, timeoutMs);
    const onReady = (value) => {
      clearTimeout(timer);
      resolve(value || []);
    };
    instrumentsWaiters.push(onReady);
  });
}

function requestChart(id, asset, period) {
  if (!asset) {
    return Promise.resolve({ id, event: 'error', code: 'bad_request', message: 'asset requerido' });
  }
  if (pendingCharts.has(asset)) {
    return Promise.resolve({ id, event: 'error', code: 'busy', message: `petición en curso para ${asset}` });
  }
  return new Promise((resolve) => {
    const finish = (payload) => {
      const entry = pendingCharts.get(asset);
      if (entry) clearTimeout(entry.timer);
      pendingCharts.delete(asset);
      resolve(Object.assign({ id }, payload));
    };
    const timer = setTimeout(
      () => finish({ event: 'error', code: 'timeout', message: `sin chart para ${asset} en ${CHART_TIMEOUT_MS} ms` }),
      CHART_TIMEOUT_MS
    );
    pendingCharts.set(asset, {
      id,
      resolve: (value) => finish(value),
      reject: (error) => finish({ event: 'error', code: 'closed', message: String(error && error.message) }),
      timer
    });

    subscribe(asset, period || DEFAULT_PERIOD)
      .then(() =>
        pageSend({
          op: 'raw',
          data: `42["chart_notification/get",${JSON.stringify({ asset, version: '1.0.0' })}]`
        })
      )
      .then((sent) => {
        if (!sent || sent.ok === false) {
          finish({ event: 'error', code: 'send_failed', message: (sent && sent.error) || 'no se pudo enviar' });
        }
      })
      .catch((error) => {
        finish({ event: 'error', code: 'send_failed', message: String(error && error.message ? error.message : error) });
      });
  });
}

async function handleCommand(socket, raw) {
  let command = null;
  try {
    command = JSON.parse(String(raw));
  } catch (error) {
    socket.send(JSON.stringify({ event: 'error', code: 'bad_json', message: 'comando no es JSON' }));
    return;
  }
  const id = command.id === undefined ? null : command.id;
  const reply = (payload) => {
    try {
      socket.send(JSON.stringify(Object.assign({ id }, payload)));
    } catch (error) {
      /* socket cerrado */
    }
  };

  switch (command.cmd) {
    case 'ping':
      reply({ event: 'pong', ts: Date.now() / 1000 });
      return;
    case 'status':
      reply({
        event: 'status',
        authorized,
        has_instruments: Boolean(instruments),
        instruments: instruments ? instruments.length : 0,
        pending: pendingCharts.size,
        frames: seenFrames,
        period: DEFAULT_PERIOD
      });
      return;
    case 'instruments':
      try {
        const list = await waitForInstruments(30000);
        reply({ event: 'instruments', instruments: list });
      } catch (error) {
        reply({ event: 'error', code: 'no_instruments', message: String(error.message || error) });
      }
      return;
    case 'subscribe': {
      const assets = Array.isArray(command.assets) ? command.assets : [command.asset].filter(Boolean);
      const results = [];
      for (const asset of assets) {
        results.push(await subscribe(asset, command.period));
      }
      reply({ event: 'subscribed', assets, results });
      return;
    }
    case 'ticks': {
      const asset = String(command.asset || '');
      const buffer = liveTicks.get(asset) || [];
      reply({ event: 'ticks', asset, ticks: buffer, count: buffer.length });
      return;
    }
    case 'chart': {
      const response = await requestChart(id, command.asset, command.period);
      try {
        socket.send(JSON.stringify(response));
      } catch (error) {
        /* socket cerrado */
      }
      return;
    }
    default:
      reply({ event: 'error', code: 'unknown_cmd', message: `comando desconocido: ${command.cmd}` });
  }
}

// --- arranque -------------------------------------------------------------
const PAGE_BOOTSTRAP = function bootstrap(config) {
  const state = { ws: null, attempts: 0, closed: false };
  const emit = (message) => {
    try {
      window.__qxEmit(message);
    } catch (error) {
      /* el puente todavía no está */
    }
  };

  function connect() {
    if (state.closed) return;
    let ws;
    try {
      ws = new WebSocket(config.url);
    } catch (error) {
      emit({ t: 'log', message: `no se pudo crear el WebSocket: ${error}` });
      return;
    }
    ws.binaryType = 'arraybuffer';
    state.ws = ws;
    state.authSent = false;

    // Heartbeat Engine.IO v3: el CLIENTE envía `2` (ping) cada pingInterval y el
    // servidor responde `3` (pong). Sin esto el servidor cierra el socket a los
    // ~30 s (pingInterval 25 s + pingTimeout 5 s) con close 1005 "clean".
    if (!state.heartbeat) {
      state.heartbeat = setInterval(() => {
        const socket = state.ws;
        if (socket && socket.readyState === 1) {
          try { socket.send('2'); } catch (error) { /* socket cerrándose */ }
        }
      }, 20000);
    }

    ws.onopen = () => {
      emit({ t: 'open' });
      ws.send('40');
    };
    ws.onclose = (event) => {
      state.authSent = false;
      // El contador NO se reinicia al abrir: si el servidor cierra enseguida,
      // el backoff crece en vez de martillear cada 2 s.
      state.attempts += 1;
      emit({ t: 'close', code: event.code });
      const delay = Math.min(30000, 1500 * Math.pow(2, Math.min(4, state.attempts - 1)));
      setTimeout(connect, delay);
    };
    ws.onerror = () => emit({ t: 'error' });
    ws.onmessage = (event) => {
      if (typeof event.data === 'string') {
        if (event.data === '2') {
          // Servidor que usa el otro sentido del heartbeat: se contesta igual.
          ws.send('3');
          return;
        }
        if (event.data === '3') {
          return; // pong de nuestro ping
        }
        if (event.data === '40') {
          // El servidor aceptó la conexión: aquí sí se reinicia el backoff.
          state.attempts = 0;
          if (!state.authSent) {
            state.authSent = true;
            ws.send(
              '42["authorization",' +
                JSON.stringify({ session: config.ssid, isDemo: config.isDemo, tournamentId: 0 }) +
                ']'
            );
          }
          return;
        }
        if (event.data.startsWith('0')) return; // handshake engine.io
        emit({ t: 'text', data: event.data });
        return;
      }
      const buffer = new Uint8Array(event.data);
      if (buffer.length < 2) return;
      // Tramas binarias: primer byte 0x04 y el resto JSON UTF-8 (no msgpack).
      if (buffer[0] !== 0x04) {
        emit({ t: 'log', message: `trama binaria con prefijo inesperado: ${buffer[0]}` });
        return;
      }
      let body = '';
      try {
        body = new TextDecoder('utf-8').decode(buffer.subarray(1));
      } catch (error) {
        return;
      }
      emit({ t: 'frame', kind: 'bin', body });
    };
  }

  window.__qxSend = (command) => {
    const ws = state.ws;
    if (!ws || ws.readyState !== 1) return { ok: false, error: 'socket no abierto' };
    if (command.op === 'raw') {
      ws.send(command.data);
      return { ok: true, len: command.data.length };
    }
    return { ok: false, error: 'operación desconocida' };
  };

  connect();
};

// Cookie de Cloudflare en el perfil persistente: si existe, el challenge debe
// ceder rápido y no tiene sentido esperar 45 s.
async function hasCfClearance(targetPage, domain) {
  try {
    const cookies = await targetPage.cookies(domain);
    return cookies.some((c) => c.name === 'cf_clearance' && c.value);
  } catch (error) {
    return false;
  }
}

/**
 * Inyecta en Chromium las cookies que dejó el login HTTP, antes de navegar.
 *
 * Ésas son `{name, value, domain}`; `path` y `url` se completan aquí porque
 * Puppeteer necesita que la cookie tenga ámbito. Si Cloudflare vuelve a
 * desafiar, el flujo de espera/reintento de `waitForChallenge` no cambia: esto
 * sólo evita que haya que abrir el formulario de login en el navegador.
 */
async function injectCookies(browserHandle, targetPage, cookies) {
  const list = (Array.isArray(cookies) ? cookies : [])
    .filter(
      (cookie) =>
        cookie && typeof cookie.name === 'string' && cookie.name && typeof cookie.value === 'string'
    )
    .map((cookie) => ({
      name: cookie.name,
      value: cookie.value,
      domain: cookie.domain || '.quotex.com',
      path: cookie.path || '/'
    }));
  if (!list.length) {
    log('sin cookies del login HTTP: se navega sin sesión previa');
    return 0;
  }
  // puppeteer-core >= 23 quitó `page.setCookie`: las cookies van por el
  // navegador (contexto por defecto). Con `page.setCookie` se detecta la
  // versión vieja en vez de fallar en silencio.
  const setCookie =
    browserHandle && typeof browserHandle.setCookie === 'function'
      ? browserHandle.setCookie.bind(browserHandle)
      : typeof targetPage.setCookie === 'function'
        ? targetPage.setCookie.bind(targetPage)
        : null;
  if (!setCookie) {
    log('esta versión de puppeteer no expone setCookie: se sigue sin cookies');
    return 0;
  }
  try {
    await setCookie(...list);
  } catch (error) {
    log(`no se pudieron inyectar las cookies: ${error.message || error}`);
    return 0;
  }
  log(`cookies del login HTTP inyectadas: ${list.length}`);
  return list.length;
}

async function waitForChallenge(targetPage, timeoutMs) {
  // Corta antes: una recarga a los 20 s y fin al agotar el tiempo (antes se
  // esperaban 180 s por intento y cada reintento costaba minutos).
  const start = Date.now();
  let reloaded = false;
  while (Date.now() - start < timeoutMs) {
    let title = '';
    try {
      title = await targetPage.title();
    } catch (error) {
      title = '';
    }
    if (title && !CHALLENGE.test(title)) return title;
    if (!reloaded && Date.now() - start > 15000) {
      reloaded = true;
      log('challenge sin ceder a los 20 s: recargando una vez');
      await targetPage
        .reload({ waitUntil: 'domcontentloaded', timeout: 30000 })
        .catch(() => {});
    }
    await sleep(1000);
  }
  return null;
}

function startLocalServer(WebSocketServer) {
  server = new WebSocketServer({
    host: HOST,
    port: PORT,
    // El motor Python puede tardar en contestar si está calculando; sin esto,
    // `ws` cierra la conexión local por falta de pong.
    perMessageDeflate: false
  });
  server.on('connection', (socket) => {
    log('cliente local conectado');
    socket.on('message', (raw) => {
      handleCommand(socket, raw).catch((error) => log(`comando falló: ${error}`));
    });
    socket.on('error', () => {});
  });
  server.on('error', (error) => {
    log(`servidor local falló: ${error.message || error}`);
    shutdown(EXIT_BROWSER_FAILED, 'puerto ocupado');
  });
  log(`bridge escuchando en ws://${HOST}:${PORT}`);

  // Watchdog sólo para el arranque: si nunca se autorizó, el SSID no vale y
  // conviene que Python rehaga login. Si ya se autorizó una vez, las caídas las
  // gestiona el contador de fallos consecutivos (no se mata el bridge sano).
  setTimeout(() => {
    if (!everAuthorized && !shuttingDown) {
      log(`sin autorización tras ${AUTH_TIMEOUT_MS} ms: SSID inválido o caducado`);
      shutdown(EXIT_AUTH_FAILED, 'auth timeout');
    }
  }, AUTH_TIMEOUT_MS);
}

async function main() {
  if (!SSID) {
    log('falta el SSID: hace falta un login previo');
    process.exit(EXIT_AUTH_FAILED);
  }
  const wsModule = load('ws');
  const WebSocketServer = wsModule.WebSocketServer || wsModule.Server;

  fs.mkdirSync(PROFILE_ROOT, { recursive: true });
  // Mismo perfil que usó el login: hereda las cookies de Cloudflare y evita
  // repetir el challenge (antes cada proceso abría un Chromium nuevo).
  // Con `profile` vacío se usa un perfil NUEVO por proceso: es el modo en el
  // que Cloudflare cede (un perfil con cf_clearance caducada lo bloquea).
  let userDataDir = cfg.profile || path.join(PROFILE_ROOT, `stream-${Date.now()}`);
  profileInUse = userDataDir;

  // Nada de Chromium huérfanos del perfil antes de abrir el nuevo.
  const huerfanos = killChromiumForProfile(userDataDir);
  if (huerfanos) log(`cerrados ${huerfanos} proceso(s) Chromium huérfano(s)`);

  const puppeteer = load('puppeteer-core');
  const launchArgs = [
    '--no-sandbox',
    '--disable-dev-shm-usage',
    '--disable-blink-features=AutomationControlled',
    '--lang=en-US'
  ];
  if (PROXY) launchArgs.push(`--proxy-server=${PROXY}`);

  log('lanzando Chromium headful (necesario para pasar Cloudflare)');
  try {
    const nuevoPerfil = () => path.join(PROFILE_ROOT, `stream-${Date.now()}`);
    const launch = (dir) =>
      puppeteer.launch({
        executablePath: chromiumPath(),
        headless: false,
        userDataDir: dir,
        args: launchArgs,
        defaultViewport: null
      });
    // Al reconstruir el contenedor, el Chromium viejo deja `SingletonLock` en el
    // volumen del perfil y el contenedor nuevo (otro hostname) lo lee como de
    // "otra computadora": Code 21 y el stream moría con exit 4. Se libera antes
    // de cada launch; si el lock es de este host y su PID vive, otro perfil.
    const intentar = async () => {
      const locks = releaseProfileLocks(userDataDir, { log });
      if (locks.error) {
        log(`${locks.error}: se usa un perfil nuevo`);
        userDataDir = nuevoPerfil();
        profileInUse = userDataDir;
      }
      browser = await launch(userDataDir);
    };
    try {
      await intentar();
    } catch (error) {
      const msg = String((error && error.message) || error);
      if (/ERR_INVALID_AUTH_CREDENTIALS|auth/i.test(msg)) {
        log('perfil incompatible con el proxy: se recrea');
        try { fs.rmSync(userDataDir, { recursive: true, force: true }); } catch (e) {}
        await intentar();
      } else {
        // Sigue fallando tras liberar los locks: perfil nuevo (mismo patrón que
        // el caso del proxy) en vez de morir con exit 4.
        log(`el perfil no arranca (${msg.split('\n')[0]}): se usa un perfil nuevo`);
        userDataDir = nuevoPerfil();
        profileInUse = userDataDir;
        browser = await launch(userDataDir);
      }
    }
  } catch (error) {
    log(`no se pudo lanzar Chromium: ${error.message || error}`);
    process.exit(EXIT_BROWSER_FAILED);
  }

  const pages = await browser.pages();
  page = pages[0] || (await browser.newPage());
  if (PROXY && PROXY_USER) {
    await page.authenticate({ username: PROXY_USER, password: PROXY_PASS });
  }
  await page.setUserAgent(UA);
  await page.evaluateOnNewDocument(() => {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
  });
  await page.exposeFunction('__qxEmit', (message) => {
    try {
      handlePageMessage(message);
    } catch (error) {
      log(`error procesando mensaje de la página: ${error}`);
    }
  });

  page.on('error', (error) => {
    log(`la página crasheó: ${error.message || error}`);
    shutdown(EXIT_BROWSER_FAILED, 'página crasheada');
  });
  page.on('close', () => {
    if (!shuttingDown) shutdown(EXIT_BROWSER_FAILED, 'página cerrada');
  });

  // Chrome sólo para el WS: la sesión viene del login HTTP, no de rellenar el
  // formulario en el navegador.
  await injectCookies(browser, page, COOKIES);
  log('abriendo quotex.com para pasar Cloudflare');
  try {
    const ipRes = await page.evaluate(async () => {
      try {
        const r = await fetch('https://api.ipify.org?format=json');
        return await r.text();
      } catch (e) {
        return 'no disponible';
      }
    });
    log(`IP de salida: ${String(ipRes).slice(0, 60)}`);
  } catch (error) {
    log('no se pudo leer la IP de salida');
  }
  await page.goto('https://quotex.com/en/', { waitUntil: 'domcontentloaded', timeout: 120000 });
  const clearance = await hasCfClearance(page, 'https://quotex.com');
  if (clearance) log('cf_clearance presente en el perfil');
  const title = await waitForChallenge(page, 45000);
  if (!title) {
    log('Cloudflare no cedió: no se abre el WS');
    shutdown(EXIT_CLOUDFLARE, 'cloudflare');
    return;
  }
  log(`página lista: "${title}"`);

  await page.evaluate(PAGE_BOOTSTRAP, { ssid: SSID, isDemo: IS_DEMO, url: WS_URL });

  startLocalServer(WebSocketServer);
}

// El proceso se arranca siempre como `node bridge/stream.js` (engine/supervisor.py);
// el `main()` sólo corre en ese caso, para que las pruebas puedan requerir el
// archivo y usar `rememberTicks` sin levantar Chromium.
if (require.main === module) {
  process.on('SIGTERM', () => shutdown(0, 'SIGTERM'));
  process.on('SIGINT', () => shutdown(0, 'SIGINT'));
  process.on('uncaughtException', (error) => {
    log(`excepción no capturada: ${error && error.stack ? error.stack : error}`);
    shutdown(EXIT_BROWSER_FAILED, 'uncaughtException');
  });

  main().catch((error) => {
    log(`error fatal: ${error && error.stack ? error.stack : error}`);
    shutdown(EXIT_BROWSER_FAILED, 'fatal');
  });
}

module.exports = { rememberTicks, liveTicks, TICK_WINDOW_S, TICK_MAX };
