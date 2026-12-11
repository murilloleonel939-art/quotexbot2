'use strict';

/**
 * Login headful en Quotex y extracción del SSID.
 *
 * Reglas que costó descubrir (qx/QX_ACCESO.md §2-3) y que este script respeta:
 *
 *  - Chromium **headful** bajo Xvfb. Headless muere en el desafío de Cloudflare.
 *  - Proxy con `page.authenticate()` (no credenciales inline en --proxy-server).
 *  - `--disable-blink-features=AutomationControlled`.
 *  - Perfil **nuevo** por corrida: reutilizarlo rompe el proxy con
 *    ERR_INVALID_AUTH_CREDENTIALS.
 *  - Rellenar con teclado real (`page.type`) y pulsar Enter. `form.submit()` y
 *    setear `.value` por JS no funcionan (Vue no registra el cambio).
 *  - El SSID sale del frame saliente `42["authorization",{"session":...}]` que
 *    emite la propia web al conectar su WebSocket autenticado.
 *
 * Uso:
 *   node login.js --json '{"email":"...","password":"...","out":"data/ssid.json"}'
 *
 * Salida: escribe `{"ssid": "...", "ts": ...}` en `out` y lo imprime en stdout.
 * Nunca imprime ni registra la contraseña.
 *
 * **Sin navegador colgado**: en cuanto hay SSID se cierra Chromium y se matan
 * los procesos que queden de su perfil (`finally`), también si falla. A partir
 * de ahí el stream pide por WebSocket; el navegador sólo vuelve si el SSID vence.
 */

const fs = require('fs');
const path = require('path');
const { load, chromiumPath, parseArgs, sleep } = require('./lib/deps');
const { killChromiumForProfile } = require('./lib/procs');
const { releaseProfileLocks } = require('./lib/profile');

const SIGN_IN_URL = process.env.QB_SIGNIN_URL || 'https://qxbroker.com/en/sign-in';
const CHALLENGE = /just a moment|verification|attention required|checking your browser/i;
const UA =
  process.env.QB_USER_AGENT ||
  'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36';

function log(message) {
  console.log(`[login] ${message}`);
}

// Código de salida que se aplicará al terminar (sin `process.exit`, que se
// saltaba el `finally` y dejaba Chromium vivo).
let exitCode = 0;
// Perfil en uso, para el seguro de última hora al salir del proceso.
let profileInUse = '';

process.on('exit', () => {
  // `process.exit()` en cualquier rama no puede dejar Chromium vivo.
  if (profileInUse) killChromiumForProfile(profileInUse, { sync: true });
});

async function waitForChallenge(page, timeoutMs) {
  // Corta antes: si a los 20 s no cedió, se recarga una vez; si tampoco, se
  // devuelve el título actual para fallar rápido. Antes se esperaban 180 s
  // por intento y cada reintento costaba minutos.
  const start = Date.now();
  let reloaded = false;
  while (Date.now() - start < timeoutMs) {
    const title = await page.title().catch(() => '');
    if (!CHALLENGE.test(title)) return title;
    if (!reloaded && Date.now() - start > 15000) {
      reloaded = true;
      log('challenge sin ceder a los 20 s: recargando una vez');
      await page.reload({ waitUntil: 'domcontentloaded', timeout: 30000 }).catch(() => {});
    }
    await sleep(1000);
  }
  return await page.title().catch(() => '');
}

function extractSession(text) {
  if (typeof text !== 'string' || text.indexOf('authorization') === -1) return null;
  const match = text.match(/"session"\s*:\s*"([^"]+)"/);
  return match ? match[1] : null;
}

async function main() {
  const args = parseArgs(process.argv);
  const email = args.email || process.env.QB_EMAIL;
  const password = args.password || process.env.QB_PASSWORD;
  const outPath = args.out || path.join(process.cwd(), 'data', 'ssid.json');
  const proxy = args.proxy || process.env.QB_PROXY || '';
  const proxyUser = args.proxyUser || process.env.QB_PROXY_USER || '';
  const proxyPass = args.proxyPass || process.env.QB_PROXY_PASS || '';
  const isDemo = Number(args.isDemo || process.env.QB_IS_DEMO || 0);
  const profileRoot = args.profileRoot || path.join(path.dirname(outPath), 'profiles');

  if (!email || !password) {
    console.error('faltan email/password del broker');
    process.exit(1);
  }

  const puppeteer = load('puppeteer-core');
  // Cookie de Cloudflare en el perfil persistente: si existe, no hay que
  // esperar 45 s al challenge.
  async function hasCfClearance(page, domain) {
    try {
      const cookies = await page.cookies(domain);
      return cookies.some((c) => c.name === 'cf_clearance' && c.value);
    } catch (error) {
      return false;
    }
  }
  fs.mkdirSync(profileRoot, { recursive: true });
  // Perfil PERSISTENTE: se reutiliza entre login y stream para que Cloudflare
  // só se pase una vez (antes cada proceso abría un Chromium nuevo y repetía
  // el challenge).
  // Perfil nuevo salvo que se pida uno concreto: un perfil con cookies
  // caducadas hace que Cloudflare no ceda nunca.
  let userDataDir = args.profile || path.join(profileRoot, `login-${Date.now()}`);
  profileInUse = userDataDir;
  const launchArgs = [
    '--no-sandbox',
    '--disable-dev-shm-usage',
    '--disable-blink-features=AutomationControlled',
    '--lang=en-US',
    '--disable-features=IsolateOrigins,site-per-process'
  ];
  if (proxy) launchArgs.push(`--proxy-server=${proxy}`);

  let browser = null;
  let ssid = null;
  try {
    // Perfil nuevo: sirve tanto para el reintento del proxy como para el perfil
    // que quedó bloqueado por un Chromium muerto.
    const nuevoPerfil = () => path.join(profileRoot, `login-${Date.now()}`);
    const launch = (dir) =>
      puppeteer.launch({
        executablePath: chromiumPath(),
        headless: false,
        userDataDir: dir,
        args: launchArgs,
        defaultViewport: null
      });
    // Un `SingletonLock` huérfano (contenedor reconstruido: otro hostname) hace
    // que Chromium se niegue a arrancar con "The profile appears to be in use".
    // Se libera justo antes de cada launch; si el lock es de este host y su PID
    // sigue vivo, se usa otro perfil.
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
        // Un perfil viejo puede romper la autenticación del proxy: se limpia y
        // se reintenta una sola vez con perfil nuevo.
        log('perfil incompatible con el proxy: se recrea');
        try { fs.rmSync(userDataDir, { recursive: true, force: true }); } catch (e) {}
        await intentar();
      } else {
        // Sigue sin arrancar tras liberar los locks: perfil nuevo en vez de
        // morir aquí sin haberlo intentado.
        log(`el perfil no arranca (${msg.split('\n')[0]}): se usa un perfil nuevo`);
        userDataDir = nuevoPerfil();
        profileInUse = userDataDir;
        browser = await launch(userDataDir);
      }
    }
    const pages = await browser.pages();
    const page = pages[0] || (await browser.newPage());
    if (proxy && proxyUser) {
      await page.authenticate({ username: proxyUser, password: proxyPass });
    }
    await page.setUserAgent(UA);
    await page.evaluateOnNewDocument(() => {
      Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
      // Envolvemos el WebSocket de la página para registrar los frames SALIENTES.
      // El SSID viaja en `42["authorization",{"session":...}]`, que emite la
      // propia web. Ni `page.on('websocket')` ni `Network.webSocketFrameSent`
      // (CDP) entregaron ese frame de forma fiable aquí, así que lo capturamos
      // en el contexto de la página.
      window.__qxSent = [];
      const NativeWebSocket = window.WebSocket;
      if (NativeWebSocket && !NativeWebSocket.__qxWrapped) {
        const Wrapped = function (url, protocols) {
          const socket = protocols === undefined ? new NativeWebSocket(url) : new NativeWebSocket(url, protocols);
          try {
            const nativeSend = socket.send.bind(socket);
            socket.send = function (data) {
              try {
                if (typeof data === 'string' && window.__qxSent.length < 200) {
                  window.__qxSent.push(data.slice(0, 4000));
                }
              } catch (error) {
                /* nunca romper la app por el espía */
              }
              return nativeSend(data);
            };
          } catch (error) {
            /* socket ya creado */
          }
          return socket;
        };
        Wrapped.prototype = NativeWebSocket.prototype;
        ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach((key) => {
          Object.defineProperty(Wrapped, key, { value: NativeWebSocket[key] });
        });
        Wrapped.__qxWrapped = true;
        window.WebSocket = Wrapped;
      }
    });
    // El SSID sale del frame `42["authorization",{"session":...}]` que emite la
    // propia web. En esta versión de Chromium/Puppeteer el evento
    // `page.on('websocket')` no siempre expone los frames del socket de la app,
    // así que usamos CDP (`Network.webSocketFrameSent`), que es lo que funcionó
    // en la captura original (qx/qxfull.js) — con fallback al evento de página.
    const capture = (payload) => {
      const found = extractSession(String(payload || ''));
      if (found && !ssid) {
        ssid = found;
        log(`SSID capturado del WebSocket (len=${found.length})`);
      }
    };
    try {
      const cdp = await page.createCDPSession();
      await cdp.send('Network.enable');
      cdp.on('Network.webSocketFrameSent', (event) => capture(event.response && event.response.payloadData));
    } catch (error) {
      log(`CDP no disponible (${error.message || error}); usando eventos de página`);
    }
    page.on('websocket', (ws) => {
      ws.on('framesent', (frame) => capture(frame.payload));
    });

    log(`navegando a ${SIGN_IN_URL}`);
    await page.goto(SIGN_IN_URL, { waitUntil: 'domcontentloaded', timeout: 120000 });

    const clearance = await hasCfClearance(page, 'https://quotex.com');
    if (clearance) log('cf_clearance presente en el perfil');
    const title = await waitForChallenge(page, 45000);
    if (!title) {
      log(`Cloudflare no cedió; título actual: ${await page.title()}`);
      exitCode = 4;
      return;
    }
    log(`página lista: "${title}"`);

    const emailSelector = 'form[action*="sign-in"] input[name=email]';
    const passwordSelector = 'form[action*="sign-in"] input[name=password]';
    await page.waitForSelector(emailSelector, { timeout: 45000 });
    await page.click(emailSelector);
    await page.type(emailSelector, email, { delay: 35 });
    await page.click(passwordSelector);
    await page.type(passwordSelector, password, { delay: 35 });
    await sleep(400);
    await page.keyboard.press('Enter');
    log('credenciales enviadas; esperando sesión…');

    // Esperamos el SSID (lo más fiable) o la navegación a /trade.
    const deadline = Date.now() + 120000;
    let reportedUrl = '';
    let challengeSince = null;
    let reloads = 0;
    while (Date.now() < deadline && !ssid) {
      await sleep(1000);
      let url = '';
      try {
        url = page.url();
      } catch (error) {
        url = '';
      }
      if (url && url !== reportedUrl && !/sign-in/.test(url)) {
        reportedUrl = url;
        log(`navegación: ${url}`);
      }
      // Frames salientes capturados por el espía instalado en la página.
      try {
        const sent = await page.evaluate(() => (window.__qxSent || []).slice(-40));
        for (const frame of sent || []) capture(frame);
        if (ssid) break;
      } catch (error) {
        /* página navegando */
      }
      // Cloudflare puede volver a desafiar la navegación a /trade.
      try {
        const current = await page.title();
        if (CHALLENGE.test(current)) {
          if (challengeSince === null) {
            challengeSince = Date.now();
            log('Cloudflare volvió a desafiar /trade; esperando (sin automatizar)');
          } else if (Date.now() - challengeSince > 25000 && reloads < 3) {
            // Reintentar la navegación es lo que funcionó en la captura original;
            // no se resuelve el desafío, sólo se vuelve a pedir la página.
            reloads += 1;
            challengeSince = null;
            log(`recargando /trade para reintentar (${reloads}/3)`);
            await page.reload({ waitUntil: 'domcontentloaded', timeout: 60000 }).catch(() => {});
          }
        } else {
          challengeSince = null;
        }
      } catch (error) {
        /* página en transición */
      }
    }

    if (!ssid) {
      // Último recurso: pedirlo a localStorage / sessionStorage.
      try {
        ssid = await page.evaluate(() => {
          const keys = ['session', 'ssid', 'qx_session', 'token'];
          for (const storage of [window.localStorage, window.sessionStorage]) {
            for (const key of keys) {
              const value = storage.getItem(key);
              if (value && value.length > 20) return value;
            }
          }
          return null;
        });
      } catch (error) {
        ssid = null;
      }
    }

    if (!ssid) {
      let finalUrl = '';
      try {
        finalUrl = page.url();
      } catch (error) {
        finalUrl = '(desconocida)';
      }
      console.error(`no se pudo extraer el SSID (url final: ${finalUrl})`);
      await page.screenshot({ path: path.join(path.dirname(outPath), 'login-failed.png') }).catch(() => {});
      exitCode = 3;
      return;
    }

    fs.mkdirSync(path.dirname(outPath), { recursive: true });
    const payload = { ssid, ts: Date.now() / 1000, is_demo: isDemo, profile: userDataDir };
    fs.writeFileSync(outPath, JSON.stringify(payload), { mode: 0o600 });
    console.log(JSON.stringify({ ok: true, ssid_len: ssid.length, out: outPath }));
    await sleep(500);
  } catch (error) {
    console.error(`login falló: ${error && error.message ? error.message : error}`);
    process.exitCode = 1;
  } finally {
    // Obligatorio: con SSID o sin él no debe quedar ningún navegador abierto.
    const cerrados = killChromiumForProfile(userDataDir);
    if (browser) {
      await browser.close().catch(() => {});
    }
    const remanentes = killChromiumForProfile(userDataDir);
    if (cerrados || remanentes) {
      log(`navegador cerrado (${cerrados + remanentes} proceso(s) del perfil)`);
    }
    if (exitCode && !process.exitCode) process.exitCode = exitCode;
  }
}

main().catch((error) => {
  console.error(`login error fatal: ${error && error.message ? error.message : error}`);
  process.exit(1);
});
