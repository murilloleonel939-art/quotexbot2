# quotexbot

Réplica del motor de señales **OTC M1** descrito en
[`ARQUITECTURA_REVERSO.md`](ARQUITECTURA_REVERSO.md): barre activos OTC de Quotex,
evalúa 15 velas cerradas de un minuto, elige el mejor candidato y emite la señal
con su gráfico. **Por defecto no opera**: modo papel.

> Ingeniería inversa de un bot de terceros, hecha con datos capturados en vivo
> (50 señales reales en `recon/gsig*.json` + protocolo observado en `qx/`).
> No es un producto del broker ni tiene relación con él.

---

## Qué hace

Cada ciclo (`engine/service.py`):

1. Pide `instruments/list` al bridge y filtra el universo OTC (payout mínimo,
   clases, exclusiones, tope de activos — todo configurable).
2. Por cada activo, **una sola petición** de chart, y reconstruye las velas M1 de
   los últimos ~10 minutos desde los ticks; esos minutos **sobrescriben** las
   velas del servidor.
3. Calcula sobre las **15 velas cerradas**, sin calentamiento:
   - RSI(14) de Cutler,
   - DI+/DI−(14) de Wilder por sumas,
   - ADX(14) **aproximado** (ver «Límites conocidos»),
   - base = % del color dominante.
4. Se queda con el de mayor `base` que cumpla `base ≥ 66.67` (10 de 15 velas).
5. Emite: fila en SQLite + PNG (velas, regresión de tendencia, línea de entrada)
   + precio/hora de entrada (la vela siguiente).
6. Resuelve el resultado comparando el cierre de la vela de entrada
   → `WIN` / `LOSS` / `DOJI`, y aplica martingala/cortes diarios.

La UI (FastAPI + HTML/JS sin framework, tema oscuro, mobile-first) muestra la
señal, el gráfico, el estado del ciclo en vivo por WebSocket, el historial con
win rate por nivel de confirmación y los ajustes.

## Arranque

### Local

```bash
cp config.example.yaml config.yaml     # rellena credenciales del broker
pip install -r requirements.txt
./run.sh                               # levanta Xvfb si falta y sirve en :8000
```

Abre `http://127.0.0.1:8000/`. Estados: `GET /api/health`, `GET /api/status`,
`GET /api/signals`.

Sólo API/UI, sin motor: `QB_AUTOSTART=0 ./run.sh`.

### Docker

```bash
# La imagen toma TODA la configuración del entorno: no se monta config.yaml.
export QB_EMAIL=... QB_PASSWORD=... QB_PROXY=... QB_PROXY_USER=... QB_PROXY_PASS=...
export QB_IS_DEMO=0
docker compose up --build
```

En un deploy desde git (Coolify) se definen esas mismas variables `QB_*` en la
UI del panel. `data/` y `charts/` van a volúmenes nombrados
(`quotexbot-data`, `quotexbot-charts`) y el contenedor declara un `healthcheck`
contra `/api/health`. `config.yaml` y `.env` están en `.dockerignore`: nunca
entran en la imagen.

La imagen incluye Chromium + Xvfb porque el bridge necesita navegador **headful**.
Cloudflare puede rechazar IPs de datacenter: el proxy configurado por entorno es
lo que hace que funcione fuera de esta máquina.

### Requisitos del entorno (verificados)

- Python 3.11 con `fastapi`, `uvicorn`, `PyYAML`, `Pillow`, `websockets`, `httpx`
  (y `pytest` para tests).
- Node 24 con `puppeteer-core` (y su `ws` anidado) en la ruta global. El bridge
  los resuelve solo con `bridge/lib/deps.js`; si están en otro sitio, define
  `QB_NODE_MODULES`.
- Chromium: por defecto `/root/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome`,
  configurable con `QB_CHROME`.
- Xvfb (`Xvfb :99 -screen 0 1366x900x24`).

## Cómo calibrar

Todo vive en `config.yaml` (no versionado) o en variables `QB_*`:

| Clave | Qué hace |
|---|---|
| `engine.min_base` | umbral de emisión. `66.67` = 10 de 15 velas (mínimo observado). Subirlo deja menos señales. |
| `engine.min_payout` | descarta activos con payout bajo. |
| `engine.max_assets` | tope del barrido (el original barre 18–19 OTC; el criterio exacto de ese recorte no está documentado). |
| `engine.excluded_assets` | lista negra de símbolos. |
| `risk.entry_amount`, `martingale_*` | importe y escalera de martingala (`entry · multiplicador^nivel`, máx. 10 niveles). |
| `risk.daily_goal` / `daily_stop` / `max_ops_per_day` | cortes diarios. |
| `risk.mode` | `paper` (por defecto) o `real`. |

Ajustes también desde la UI (se guardan en `config.yaml` sin tocar credenciales).

### Modo real

Requiere **tres** cosas a la vez:

1. `risk.mode: real` en la configuración,
2. `risk.allow_real: true`,
3. confirmación explícita en la UI escribiendo `ENTIENDO EL RIESGO`.

Aun así **este build no envía órdenes**: el protocolo de ejecución de Quotex no
se pudo verificar en las capturas (sólo se observó lectura de datos), así que
`engine/risk.can_trade_real()` devuelve `ejecucion_real_no_implementada`. La
cuenta configurada en `config.yaml` es **real**.

## Advertencia honesta sobre la precisión

- El acierto histórico medido fue **74 %** (132 WIN / 46 LOSS sobre 192
  operaciones del usuario del bot original) y **baja** al subir la confirmación:
  `71.67 → 90 %`, `78.33 → 78 %`, `85.00 → 70 %`, `91.67 → 61 %`.
- **Más confirmación no implica más acierto** en esa muestra: la correlación es
  inversa. No es un motor de probabilidad calibrada, es un filtro de tendencia.
- 192 operaciones es una muestra chica: no es concluyente.
- **No hay ninguna promesa de rentabilidad.** Esto es investigación reproducida,
  no una recomendación de trading.

## Límites conocidos (sin maquillar)

1. **ADX aproximado.** El suavizado exacto del original no está determinado
   (se descartaron DX instantáneo, Wilder/SMA/EMA sobre serie y variantes dentro
   de las 15 velas: error medio 13–23 puntos). Se implementa Wilder(14) sobre la
   serie larga disponible y se marca en la UI y en el log. **No bloquea la
   emisión**, pero el `adx_ok` propio puede diferir del original.
2. **`confirmacao_rsi` no implementada.** La condición real es desconocida
   (aparece en ~1 % de las señales, con RSI 48.4). Queda fija en `False` y
   expuesta en la UI, tal como pide el spec. **No se inventó una regla.**
3. **Sin ejecución real.** No hay envío de órdenes (ver «Modo real»).
4. **PnL aproximado.** El payout real del broker no viene en el payload de la
   señal: cada WIN suma el importe y cada LOSS lo resta (payout 100 %).
5. **Entrada en la vela siguiente.** En 44/50 señales capturadas el original
   entraba en `velas[15].from + 60`; en 6, en `+120` (el cálculo cruzó el minuto).
   Aquí: `max(forming.from + 60, siguiente minuto)`.

## Estructura

```
bridge/            # Node: navegador real + WS de Quotex
  login.js         # login headful, extrae el SSID
  stream.js        # WS de datos -> WS local para Python (sólo lectura)
  lib/deps.js      # resolución de puppeteer-core/ws sin npm install
engine/
  candles.py       # velas desde ticks + merge con las del servidor
  indicators.py    # RSI Cutler, DI por sumas, ADX aproximado
  scorer.py        # base, dirección, adx_ok, confirmación, umbral
  chart.py         # PNG con PIL
  scanner.py       # barrido, emisión, resolución de resultados
  market.py        # instruments/list y filtros del universo OTC
  risk.py          # martingala, cortes, modo papel/real
  supervisor.py    # Xvfb + login + stream, con reintentos
  service.py       # hilo del motor + estado para la UI
  config.py        # config.yaml + entorno (nunca expone credenciales)
app/
  main.py          # FastAPI: REST + WS
  store.py         # SQLite: señales, resultados, ajustes, ssid, eventos
  static/          # UI (HTML/CSS/JS)
tests/             # pytest (193 tests)
```

## Tests

```bash
python3 -m pytest -q
```

- `tests/test_golden.py` — las **50** señales reales de `recon/gsig*.json`:
  RSI, DI+, DI−, base, dirección y fórmula de confirmación dan **50/50**
  (tolerancia 0.02). Portado de `recon/verificar_reglas.py`.
- `tests/test_indicators.py`, `test_scorer.py` — fórmulas + casos borde: ventana
  plana, empates, `avg_loss == 0`, listas vacías, ventanas incompletas.
- `tests/test_candles.py` — orden `open, close, high, low` (no OHLC),
  reconstrucción por ticks, precedencia sobre el servidor, fixture de captura real.
- `tests/test_scanner.py` — emisión, ranking, martingala, resolución WIN/LOSS/DOJI.
- `tests/test_api.py`, `test_store.py`, `test_risk.py`, `test_config.py`,
  `test_chart.py`, `test_bridge_client.py` — API, persistencia, riesgo,
  que **no se filtren credenciales**, PNG y protocolo del bridge.

## Seguridad

- Las credenciales viven en `config.yaml` (permisos `600`, ignorado por git) o en
  variables de entorno. **Nunca** en el código ni en la API: `GET /api/settings`
  devuelve una vista saneada (`has_credentials`, `has_proxy`).
- El bridge **sólo lee** datos de Quotex: no existe ningún camino de código que
  envíe órdenes.
- Modo papel por defecto; el real exige flag + confirmación.

## Evidencia de la ingeniería inversa

`recon/` (señales, bundles, capturas de API/WS), `qx/` (login y WS de Quotex,
protocolo verificado) y `ARQUITECTURA_REVERSO.md` son **sólo lectura** para el
código: son los datos con los que se verificó cada fórmula.
