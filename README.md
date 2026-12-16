# quotexbot

Replicador del motor de señales **OTC M1** de un bot de terceros: barre activos
OTC de Quotex, evalúa 15 velas cerradas de un minuto, elige el mejor candidato y
emite la señal con su gráfico y su resultado.

> **Advertencia de riesgo.** Corre en **modo papel** por defecto: calcula y
> registra resultados, **no envía órdenes**. La ejecución real no está
> implementada. Esto es ingeniería inversa con fines de investigación, **no es
> asesoramiento financiero** y **no está demostrado que sea rentable** (ver
> [Rentabilidad](#rentabilidad-lo-que-miden-los-datos)).
>
> No es un producto del broker ni tiene relación con él. Los datos con los que se
> verificó todo salen de capturas propias (`recon/`, `qx/`) y están descritos en
> [`ARQUITECTURA_REVERSO.md`](ARQUITECTURA_REVERSO.md) y
> [`SPEC_CONSTRUCCION.md`](SPEC_CONSTRUCCION.md).

---

## Arquitectura

| Componente | Qué hace | Estado |
|---|---|---|
| `bridge/` (Node + `puppeteer-core`) | Abre un navegador real, pasa Cloudflare y mantiene el **WebSocket de Quotex**; lo expone a Python por un WS local (sólo lectura). | [comprobado] |
| `engine/` (Python) | Barrido de activos, velas, indicadores, señales, riesgo y resolución de resultados. | [comprobado] |
| `app/` (FastAPI + UI estática) | REST, WebSocket de estado y la interfaz (HTML/CSS/JS sin framework). | [comprobado] |
| `data/` (SQLite + `ssid.json`) | Señales, resultados, ajustes, eventos y la sesión del broker. | [comprobado] |

El WebSocket de Quotex **tiene que abrirse desde un navegador real**: el intento
directo sin navegador lo rechaza Cloudflare (ver [Limitaciones](#limitaciones-conocidas)).

El motor corre en **modo papel**: calcula WIN/LOSS/DOJI, aplica martingala y lleva
PnL aproximado, pero **no existe ningún camino de código que envíe órdenes**. El
protocolo de **lectura** sí se capturó; el de **ejecución** no.

## Login: HTTP sin navegador

El login ya **no abre Chrome**. Lo hace `bridge/login_http.py` con `curl_cffi` e
`impersonate="chrome"`, a través del proxy configurado.

| Dato | Valor |
|---|---|
| Tiempo del login HTTP | **0,84 s** |
| Tiempo del login con navegador (anterior) | 45–90 s |
| `impersonate="chrome"` | HTTP 200 |
| `impersonate="safari17_0"` | HTTP 200 |
| `impersonate="firefox133"` | **HTTP 403** |

[comprobado] Todo lo anterior, ejecutando contra `https://quotex.com`. El valor de
`impersonate` es configurable (`bridge/login_http.py` → `QB_IMPERSONATE`).

**Flujo** (cada paso, comprobado):

1. `GET /en` con fingerprint de Chrome → 200 y cookies de sesión.
2. `GET /en/sign-in/modal/` → se extrae el CSRF `_token` del formulario.
3. `POST /en/sign-in/` con `_token`, `email`, `password` y `remember` — que debe ir
   como **string `"1"`**; como entero no autenticaba.
4. Token de `window.settings.token`; si no está, respaldo por
   `GET /api/v1/cabinets/digest` (`data.token`).
5. Se guardan `ssid`, `cookies`, `user_agent` y `saved_at` en `ssid.json`.

**Chrome se usa sólo para el WebSocket.** El stream inyecta en el navegador las
cookies que dejó el login HTTP antes de navegar. `bridge/login.js` (login headful
con Chromium) **sigue en el repo pero no se usa**; se conserva como referencia.

## Motor de señales

Cada ciclo (`engine/service.py`):

1. Pide `instruments/list` al bridge y filtra el universo OTC (payout mínimo,
   clases, exclusiones, tope `max_assets`).
2. Por activo, pide el chart y reconstruye las velas M1 de los últimos minutos
   desde los ticks.
3. Calcula sobre las **15 velas cerradas**, sin calentamiento:
   - RSI(14) de Cutler,
   - DI+/DI−(14) por sumas,
   - ADX(14) **aproximado** ([aproximado], ver limitaciones),
   - `base` = porcentaje del color dominante.
4. Emite si `base ≥ 66.67` (10 de 15 velas) y no hay discrepancia de sanidad.

| Fórmula | Valor |
|---|---|
| `base` | `max(verdes, rojas) / 15 · 100` |
| `dirección` | color dominante |
| `confirmación` | `base + 5·adx_ok + 5·rsi_ok` |
| Umbral base | `≥ 66.67` |

[comprobado] RSI(14) Cutler y DI(14) por sumas se verificaron contra **50 señales
reales** (`recon/gsig*.json`): 50/50 con tolerancia 0.02.

**La señal es para la vela siguiente** y llega con antelación (~60 s). El
resultado se marca `WIN` / `LOSS` / `DOJI`. La entrada y el cierre se toman de la
**misma fuente** — ticks en vivo del bridge si el minuto está completo, si no
velas del servidor — y después hay **reconciliación** por consolidación tardía
del servidor.

**Una operación a la vez**: mientras haya una señal `pending` el motor **no
barre ni emite** (fase `waiting`); al resolverla vuelve a barrer. Así la
martingala llega a ser la operación accionable en vez de quedar tapada por una
señal recién emitida.

La resolución usa los **ticks en vivo del bridge** (~1 s de retraso) en cuanto la
vela cierra; el margen `resolve_grace` (8 s) queda sólo para las velas del
servidor, que llegan 3-5 min tarde. El buffer del bridge entrega los ticks como
`[ts, price]` (dos campos) y `engine/candles.py` los acepta igual que los de 3 y
4 campos.

**G1**: si la entrada pierde, se dobla sobre la **entrada base**
(`entry_amount · martingale_multiplier`) y entra en la vela siguiente; si la
resolución llega más de 15 s después del inicio de esa vela, salta a la
siguiente vela alineada al minuto con >= 5 s de antelación y se registra
`gale_delayed`. El importe de la señal de análisis es **siempre** la entrada
base: la escalera la lleva sólo la G1. El ciclo se cierra como `WIN`,
`WIN_GALE` o `LOSS`, nunca por la entrada intermedia; con `martingale_levels: 1`
no hay G2 y un fallo de la G1 cierra el ciclo como `LOSS`.

**Filtro de OTC con su par real abierto**: si un OTC tiene contraparte real en
`instruments/list` (`EURUSD_otc` → `EURUSD`) y el chart del real tiene actividad
reciente (último tick <= 120 s, o última vela <= 240 s porque el servidor las
publica 3-5 min tarde), ese OTC se **descarta** en ese barrido y se pasa al
siguiente candidato (`asset_skipped`, motivo `mercado_abierto`). Sin datos o con
el chart del real fallando se permite el OTC. Los OTC sin contraparte real
(crypto y exóticos como `USDBDT_otc`) nunca se filtran. La sonda usa el cliente
actual sin reconectar ni relanzar login y cachea el estado 300 s.

## Operación y estabilidad

Lo que se arregló en los últimos días y está cubierto por pruebas:

| Situación | Comportamiento actual |
|---|---|
| `Detener` el motor | Apaga el bridge y **mata Chromium** en dos capas: `killpg` del grupo y barrido de procesos por `--user-data-dir`. [comprobado] |
| Xvfb al detener | **Se conserva**. Matarlo dejaba el socket X huérfano y provocaba `Missing X server`. Sólo se apaga en `shutdown()`. [comprobado] |
| Socket X huérfano / perfil bloqueado | Si el socket quedó de un Xvfb muerto o el perfil tiene un `SingletonLock` de otro host o de un PID muerto, se limpia y se relanza. [comprobado] |
| Corte del enlace Python↔bridge | Se resuelve **reconectando** (~1 s), sin relanzar Chromium ni repetir el login. [comprobado] |
| Sesión rechazada por el servidor | Se rehace el login. El SSID sólo se descarta cuando el rechazo es **explícito**. [comprobado] |
| Operación pendiente | **Una a la vez**: con una señal `pending` no se emite otra; el motor espera su resultado (G1 incluida) antes de volver a barrer. |
| PNG de `charts/` | Se purgan automáticamente pasadas **3 h** (`chart.prune_charts`); la limpieza corre al arrancar y como mucho cada 10 min, y registra `charts_pruned`. |
| OTC con su par real abierto | Se descarta ese OTC en el barrido (`asset_skipped`) y se emite el siguiente candidato; crypto y exóticos sin contraparte siguen entrando. |

## Arranque

### Docker

```bash
export QB_EMAIL=... QB_PASSWORD=...
export QB_PROXY=... QB_PROXY_USER=... QB_PROXY_PASS=...
export QB_IS_DEMO=0
docker compose up --build
```

La imagen toma **toda** la configuración del entorno: no se monta `config.yaml`.
En un deploy desde git (Coolify) se definen las mismas variables `QB_*` en el
panel. `data/` y `charts/` van a volúmenes nombrados y el contenedor declara un
`healthcheck` contra `/api/health`. `config.yaml` y `.env` están en
`.dockerignore`: nunca entran en la imagen.

La imagen incluye Chromium + Xvfb (el bridge necesita navegador **headful**) y
`curl_cffi` para el login. Cloudflare puede rechazar IPs de datacenter: el proxy
por entorno es lo que lo hace funcionar fuera de esta máquina.

### Local

```bash
cp config.example.yaml config.yaml     # rellena credenciales del broker
pip install -r requirements.txt
./run.sh                               # levanta Xvfb si falta y sirve en :8000
```

Abre `http://127.0.0.1:8000/`.

Sólo API/UI, sin motor: `QB_AUTOSTART=0 ./run.sh`.

### Variables `QB_*`

| Variable | Qué hace |
|---|---|
| `QB_EMAIL`, `QB_PASSWORD` | Credenciales del broker. |
| `QB_IS_DEMO` | `0` cuenta real, `1` demo. Debe coincidir con la cuenta de la sesión. |
| `QB_PROXY`, `QB_PROXY_USER`, `QB_PROXY_PASS` | Proxy del login y del navegador. |
| `QB_IMPERSONATE` | Fingerprint del login HTTP (`chrome` por defecto; `firefox133` da 403). |
| `QB_USER_AGENT` | UA del login; debe coincidir con el de Chromium para que `cf_clearance` sirva. |
| `QB_MODE` | `paper` (por defecto) o `real`. |
| `QB_ALLOW_REAL` | Segundo cerrojo del modo real. Sin `true`, la UI no puede activarlo. |
| `QB_AUTOSTART` | `0` arranca sólo API/UI. |
| `QB_APP_HOST`, `QB_APP_PORT` | Interfaz y puerto (por defecto `0.0.0.0:8000`). |
| `QB_MIN_BASE`, `QB_MIN_PAYOUT`, `QB_MAX_ASSETS` | Umbral, payout mínimo y tope del barrido. |
| `QB_ENTRY_AMOUNT` | Importe de entrada en modo papel. |
| `QB_CHROME`, `QB_NODE_MODULES`, `QB_PYTHON`, `QB_NODE` | Rutas de Chromium, módulos de Node e intérpretes. |
| `QB_DISPLAY`, `QB_SCREEN` | Display X y tamaño de Xvfb (por defecto `:99`, `1366x900x24`). |
| `QB_BRIDGE_PORT` | Puerto del WS local del bridge (por defecto `8899`). |
| `QB_CONFIG` | Ruta alternativa de `config.yaml`. |

### `config.yaml`

Se copia de `config.example.yaml`; **no se versiona** y **nunca** se expone por la
API. Claves principales:

| Clave | Qué hace |
|---|---|
| `engine.min_base` | Umbral de emisión. `66.67` = 10 de 15 velas. |
| `engine.min_payout` | Descarta activos con payout bajo. |
| `engine.max_assets` | Activos por barrido (20 por defecto; `0` = todos los OTC). |
| `engine.excluded_assets` | Lista negra de símbolos. |
| `engine.adx_approx` | Marca el ADX como aproximado en la UI. |
| `risk.entry_amount`, `risk.martingale*` | Importe y escalera (`entry · multiplicador^nivel`, máx. 10 niveles). |
| `risk.daily_goal`, `risk.daily_stop`, `risk.max_ops_per_day` | Cortes diarios. |
| `risk.mode`, `risk.allow_real` | Modo papel/real y su cerrojo. |

Los ajustes también se editan desde la UI (se guardan en `config.yaml` sin tocar
credenciales).

### Modo real

Exige **tres** cosas a la vez: `risk.mode: real`, `risk.allow_real: true` y la
confirmación explícita en la UI escribiendo `ENTIENDO EL RIESGO`. Aun así **no
envía órdenes**: `engine/risk.can_trade_real()` devuelve
`ejecucion_real_no_implementada`. [comprobado]

## API

| Endpoint | Para qué |
|---|---|
| `GET /api/health` | Estado del servicio (lo usa el healthcheck). |
| `GET /api/status` | Estado del motor, bridge y sesión. |
| `GET /api/signals` | Historial de señales (con paginación). |
| `GET /api/stats` | Win rate por confirmación y por ciclo, PnL aproximado. |
| `GET /api/events` | Eventos internos (login, cortes, reconexiones). |
| `GET /api/bridge-log` | Log del bridge Node. |
| `GET /api/chart/{asset}` | Chart crudo del activo (depuración). |
| `GET /api/instruments` | Universo de activos con payout. |
| `POST /api/ssid` | Inyectar una sesión a mano. |
| `POST /api/signals/{id}/outcome` | Corregir el resultado de una señal. |
| `POST /api/signals/recalc` | Recalcular señales guardadas. |
| `GET/PUT /api/settings`, `POST /api/mode` | Ajustes y modo (sin credenciales). |
| `POST /api/engine/start`, `/api/engine/stop` | Arrancar y detener el motor. |
| `WS /ws` | Estado en vivo para la UI. |

## Pruebas

```bash
python3 -m pytest -q
node --test 'bridge/test/*.test.js'
```

| Suite | Resultado |
|---|---|
| `pytest` | **258 passed** |
| `node --test` (bridge) | **9/9** |

Qué cubren:

- `tests/test_golden.py` — las 50 señales reales: RSI, DI+, DI−, base, dirección y
  confirmación, 50/50 con tolerancia 0.02.
- `tests/test_indicators.py`, `test_scorer.py`, `test_candles.py` — fórmulas y
  casos borde (ventana plana, empates, `avg_loss == 0`, orden de velas, ticks).
- `tests/test_login_http.py`, `test_supervisor_login_http.py` — flujo del login
  HTTP (CSRF, `remember` como string, respaldo por digest, códigos de salida,
  `firefox133`).
- `tests/test_service_lifecycle.py`, `test_supervisor_xvfb.py`,
  `test_supervisor_profile.py` — detener/arrancar, Xvfb conservado, socket
  huérfano y `SingletonLock`.
- `bridge/test/*.test.js` — limpieza de perfil y layout de ticks.
- `test_api.py`, `test_store.py`, `test_risk.py`, `test_config.py`,
  `test_chart.py`, `test_bridge_client.py` — API, persistencia, riesgo, que **no
  se filtren credenciales**, PNG y protocolo del bridge.

## Limitaciones conocidas

1. **WebSocket directo sin navegador: 403 de Cloudflare.** [comprobado] Probado
   con Node y con curl a través del proxy. Una prueba suelta con `curl_cffi`
   autorizó **1 de 6 veces** → no es fiable. Por eso el WS sigue necesitando
   navegador.
2. **`hasCfClearance()` roto.** [comprobado] Llama a `page.cookies()`, que no
   existe en puppeteer 26 (el `Page.prototype` instalado no lo expone); el error
   cae en el `catch` y devuelve `false`, así que el stream **siempre espera el
   challenge completo** de Cloudflare.
3. **ADX aproximado.** [aproximado] El suavizado exacto del bot original no se
   determinó; se descartaron DX instantáneo, Wilder/SMA/EMA sobre serie y
   variantes dentro de las 15 velas (error medio 13–23 puntos). El valor se marca
   en la UI y en el log.
4. **`confirmacao_rsi` no implementado.** [pendiente] La condición real es
   desconocida (aparecía en ~1 % de las señales del original, con RSI 48.4).
   Queda fija en `False` y visible en la UI; no se inventó una regla.
5. **Sin ejecución real.** [pendiente] Sólo se capturó el protocolo de lectura.
6. **PnL aproximado.** [aproximado] El payout real del broker no viene en la
   señal. Las estadísticas de ciclos usan un **payout fijo del 85 %**; el cálculo
   de riesgo agregado suma/resta el importe 1:1. Son cifras orientativas.
7. **Universo del barrido.** [pendiente] Se barren los OTC ordenados por payout
   hasta `max_assets` (20 por defecto). El recorte exacto del original (18–19
   activos) no se determinó.
8. **Entrada en la vela siguiente.** [comprobado] En 44/50 señales capturadas el
   original entraba en `velas[15].from + 60`; en 6, en `+120` (el cálculo cruzó el
   minuto). Aquí: `max(forming.from + 60, siguiente minuto)`.

## Rentabilidad: lo que miden los datos

Esta sección es obligatoria y no se maquilla.

| Medición | Valor |
|---|---|
| Acierto de la **entrada directa** (medido) | **~43–48 %** |
| Acierto necesario para no perder con payout del 85 % | **> ~54 %** |
| Acierto que publica el bot original | 74 % |
| …pero en la entrada directa de esas 178 señales | **48,3 %** |
| …y de sus "WIN", cuántos necesitaron G1 | **34,8 %** |

- El **74 %** del original **incluye la martingala**. Sin ella, sus 178 señales
  aciertan 48,3 % en la entrada directa.
- Exigir más confianza **empeora** el acierto en la muestra: base 80 % → 25 %;
  base 66,67 % → 60 %. Son muestras pequeñas, no concluyentes.
- **Conclusión honesta:** el sistema replica el análisis del original, pero **no
  está demostrado que sea rentable**. No hay promesa de rentabilidad.

## Seguridad

- Las credenciales viven en `config.yaml` (permisos `600`, ignorado por git) o en
  variables de entorno. **Nunca** en el código ni en la API: `GET /api/settings`
  devuelve una vista saneada (`has_credentials`, `has_proxy`).
- El bridge **sólo lee** datos de Quotex: no existe camino de código que envíe
  órdenes.
- Modo papel por defecto; el real exige flag + confirmación y aun así no ejecuta.

## Documentos

| Archivo | Contenido |
|---|---|
| [`ARQUITECTURA_REVERSO.md`](ARQUITECTURA_REVERSO.md) | Ingeniería inversa: protocolo, esquema, fórmulas y evidencia. |
| [`SPEC_CONSTRUCCION.md`](SPEC_CONSTRUCCION.md) | Especificación de construcción del replicador. |
| `recon/`, `qx/` | Datos crudos: señales reales, bundles, capturas de API/WS. Sólo lectura para el código. |
