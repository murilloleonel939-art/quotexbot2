# SPEC DE CONSTRUCCIÓN — quotexbot

Documento de encargo para el agente constructor. **Todo lo que aquí dice "verificado" fue medido con datos reales** (50 señales capturadas + protocolo observado en vivo). No inventar nada que no esté aquí; si algo falta, dejar TODO explícito y avisar.

---

## 1. Qué se construye

Un replicador del motor de señales OTC M1 del bot "Del Rey", apuntando **directamente a Quotex** (sin pasar por Del Rey). Detecta el mejor activo OTC cada minuto, emite la señal con su gráfico, y registra el resultado.

**Modo por defecto: PAPEL (no opera).** La ejecución real en la cuenta del broker es opt-in explícito y queda detrás de un flag de configuración + confirmación en UI. La cuenta de Quotex configurada es **real** (`isDemo: 0`), así que un error mueve dinero.

Fuera de alcance: login de Del Rey, planes, gamificación, landings, Telegram, TTS.

---

## 2. Stack (decidido, no cambiar)

| Capa | Tecnología | Motivo |
|---|---|---|
| Transporte | Node 24 + `puppeteer-core` (Chromium en `/root/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome`) | Cloudflare exige navegador real; el WS directo desde Python devuelve 403 |
| Motor | Python 3.11 + `numpy` + `PIL` | Solo stdlib + lo ya instalado |
| API/UI | FastAPI + uvicorn | Ya instalado |
| Persistencia | SQLite (`sqlite3` stdlib) | Sin dependencias externas |
| Deploy | Dockerfile + docker-compose + script de arranque local | |

Paquetes **no** disponibles y que no se deben usar: `matplotlib`, `playwright` (python), `aiosqlite`, `jinja2`. Gráficos con `PIL`.

---

## 3. Protocolo Quotex (verificado en vivo)

### 3.1 Login (solo cuando no haya sesión válida)

- Proxy obligatorio: `http://isp.decodo.com:10001`, auth usuario `<PROXY_USER>`, pass `<PROXY_PASS>`.
- Lanzar Chromium **headful** (`headless: false`) bajo `Xvfb`. Headless muere en el challenge de Cloudflare.
- `--proxy-server=http://isp.decodo.com:10001` (sin credenciales inline) + `page.authenticate()`.
- `--disable-blink-features=AutomationControlled`.
- Perfil nuevo por corrida (`userDataDir` único). Reutilizar perfil rompe el proxy con `ERR_INVALID_AUTH_CREDENTIALS`.
- Ir a `https://qxbroker.com/en/sign-in`, esperar a que el título deje de ser "Just a moment…".
- Rellenar **con teclado real** (`page.type` con delay ~30 ms) los selectores:
  `form[action*="sign-in"] input[name=email]` y `... input[name=password]`, luego `Enter`.
- **No** funciona: `form.submit()`, setear `.value` por JS, ni el form de registro (la página tiene dos forms).
- Tras el login, Cloudflare puede volver a desafiar la navegación a `/en/trade`. Esperar/reintentar; **no** automatizar el challenge.
- Del login se extrae el **SSID**: el frame saliente `42["authorization",{"session":"<SSID>",...}]` que emite la propia web, o `localStorage`/respuesta de auth. Guardarlo en SQLite y reutilizar hasta que falle.

### 3.2 WebSocket de datos

```
URL: wss://ws2.quotex.com/socket.io/?EIO=3&transport=websocket
```

Secuencia exacta:

```
→ 40
← 40
→ 42["authorization",{"session":"<SSID>","isDemo":0,"tournamentId":0}]
← 451-["instruments/list",{...}]  + trama binaria con la lista
← 42["s_authorization"]
→ 42["instruments/update",{"asset":"<ATIVO>","period":60}]
→ 42["chart_notification/get",{"asset":"<ATIVO>","version":"1.0.0"}]
```

- Ping: el servidor manda `2`, responder `3`.
- **Tramas binarias**: primer byte `0x04`, el resto es **JSON UTF-8** (NO msgpack). `json.loads(frame[1:])`.

### 3.3 Formatos de datos

**Chart** (respuesta a `chart_notification/get`):

```json
{"asset":"USDEGP_otc","period":60,
 "history":[[ts, price, dir], ...],
 "candles":[[from, open, close, high, low, volume, to], ...]}
```

> **CRÍTICO:** el orden es `from, open, close, high, low, vol, to`. **NO es OHLC.** Mapear correctamente o todo el análisis sale mal. Las velas vienen de más nueva a más vieja.

**Instruments** (`instruments/list`): lista de 92 instrumentos, 62 OTC. Registro:

```
[id, symbol, display_name, class, ?, payout, ...]
  0     1          2             3    4    5
```

**Ticks**: `[["USDPHP_otc", 1796750213.211, 61.555, 0], ...]` → `[asset, ts, price, dir]`.

### 3.4 Reglas de red

- El SSID caduca. Si `s_authorization` no llega o aparece `unauthorized`, rehacer login.
- Cloudflare es intermitente: reintentar con backoff, nunca martillar.
- Toda la sesión es **solo lectura** para datos; ninguna orden salvo modo real explícito.

---

## 4. Motor de análisis (fórmulas verificadas en 50/50 señales)

### 4.1 Construcción de velas — modelo de UNA sola petición

El bot original **no guarda estado**. Por cada activo:

1. Pedir el chart (una petición).
2. Tomar los **ticks** de `history` y reconstruir las velas M1 de los últimos ~10 minutos:
   `open` = primer tick del minuto, `close` = último, `high`/`low` = extremos. Agrupar por `int(ts // 60 * 60)`.
3. Usar las velas del servidor (`candles`) para los minutos anteriores y **sobrescribir** los últimos minutos con las reconstruidas por tick.
4. Quedarse con las **15 últimas velas cerradas** (`velas[0:15]`) + la vela en formación (`velas[15]`) para la entrada.

> Verificado: las 16 velas que publica el bot original coinciden **exactamente** con las reconstruidas por ticks, y **no** con las `candles` del servidor (difieren en `open`). Las velas del servidor son estables entre peticiones, así que no hay que persistir nada.

### 4.2 Indicadores (sobre las 15 velas cerradas, SIN calentamiento)

```python
# RSI(14) de Cutler — media SIMPLE de las últimas 14 variaciones de cierre
diffs = [close[i] - close[i-1] for i in 1..14]
avg_gain = sum(max(d,0) for d in diffs) / 14
avg_loss = sum(max(-d,0) for d in diffs) / 14
rsi = 100 if avg_loss == 0 else 100 - 100/(1 + avg_gain/avg_loss)

# DI(14) de Wilder por SUMAS (no RMA)
tr[i] = max(high[i]-low[i], abs(high[i]-close[i-1]), abs(low[i]-close[i-1]))
dm_plus[i]  = up if (up > dn and up > 0) else 0     # up = high[i]-high[i-1], dn = low[i-1]-low[i]
dm_minus[i] = dn if (dn > up and dn > 0) else 0
plus_di  = 100 * sum(dm_plus[-14:])  / sum(tr[-14:])
minus_di = 100 * sum(dm_minus[-14:]) / sum(tr[-14:])
```

> Verificado: RSI exacto en 50/50 (error < 0.02) y DI exacto en 50/50.

**ADX — campo abierto.** Es una media del DX(14) sobre una serie más larga; el suavizado exacto **no se pudo fijar**. Se descartaron: DX instantáneo, Wilder/SMA/EMA sobre serie, y variantes dentro de las 15 velas. Implementar Wilder(14) sobre la serie disponible (velas del servidor + reconstruidas) y **marcar el ADX como aproximado** en la UI y en el log. No bloquear la emisión por él.

### 4.3 Puntuación y decisión

```python
green = count(close > open) ; red = count(close < open) ; gray = 15 - green - red
base      = max(green, red) / 15 * 100
direction = "CALL" if green > red else "PUT"

# Dirección ⟺ lado del RSI: verificado 0 excepciones en 50.
# Si la dirección calculada por color y por RSI discrepan, NO emitir y loguear (guarda de sanidad).

adx_ok = (adx >= 25) and (plus_di > minus_di if direction=="CALL" else minus_di > plus_di)
rsi_ok = <ver nota — nunca se activó en 50 señales; implementar como False salvo regla futura>

confirmacion = base + 5*adx_ok + 5*rsi_ok          # exacto en 50/50

if base >= 66.67:   # 10 de 15 velas — umbral mínimo observado
    EMITIR
```

`adx_trend_strength`: `"forte"` si `adx >= 25`, `"moderada"` si no. (Verificado: el único caso bajo fue 23.59 → `moderada`.)

`rsi_ok`: dejarlo `False` y exponer el campo en la UI. Es un bonus de +5 que apareció en ~1 % de las señales y cuya condición real no se determinó. **No inventar una regla.**

### 4.4 Selección de activo y entrada

- Universo: los 62 activos OTC de `instruments/list`. Se puede filtrar por payout mínimo y clase (configurable).
- Recorrer los activos, calcular, y quedarse con el de **mayor `base`** que cumpla `base >= 66.67`.
- Entrada: en la **siguiente vela** (`horario_entrada`), expiración **1 vela M1**.
- Resultado: comparar `precio_entrada` contra el cierre de la vela de expiración → `WIN` / `LOSS` / `DOJI`.
- Consolidación G1: si LOSS, un martingale en la vela siguiente.

### 4.5 Gestión de riesgo

- Martingala: `entry * multiplicador^level`, máximo 10 niveles, configurable.
- Soros: reinversión parcial.
- Cortes: meta diaria, stop-loss diario, máximo de operaciones/día.

---

## 5. Entregables

```
quotexbot/
├── bridge/            # Node: login + WS de Quotex, expone WS local
│   ├── login.js       # headful bajo Xvfb, extrae SSID
│   ├── stream.js      # WSS a Quotex, decodifica, sirve frames a Python
│   └── package.json
├── engine/
│   ├── candles.py     # reconstrucción desde ticks + merge con servidor
│   ├── indicators.py  # rsi14, di14, adx14
│   ├── scorer.py      # base, dirección, adx_ok, confirmación, umbral
│   ├── chart.py       # PNG con PIL (velas + línea de tendencia + precio de entrada)
│   └── scanner.py     # barrido de activos, emisión de señal
├── app/
│   ├── main.py        # FastAPI: REST + WS al navegador
│   ├── store.py       # SQLite: señales, resultados, ajustes, ssid
│   └── static/        # UI (HTML/CSS/JS sin framework, mobile-first, tema oscuro)
├── config.yaml
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── README.md
└── tests/             # pytest con las fórmulas verificadas
```

### 5.1 Tests obligatorios

Cargar `recon/gsig*.json` (50 señales reales) y exigir:

- `rsi` recalculado == publicado (tolerancia 0.02) → **50/50**
- `plus_di`/`minus_di` recalculados == publicados → **50/50**
- `confirmacao_base` == calculado → **50/50**
- `direcao` == calculado → **50/50**
- `confirmacao` == `base + 5*adx_ok + 5*rsi_ok` → **50/50**
- Casos borde: 15 velas planas (base 0), empates, `avg_loss == 0`, listas vacías, JSON corrupto.

Ya existe el script de referencia: `recon/verificar_reglas.py`. Portarlo a pytest.

### 5.2 UI

Página única, tema oscuro, mobile-first:

- Tarjeta de señal: activo, dirección, confirmación, RSI, ADX, precio de entrada, hora de entrada, cuenta atrás.
- Gráfico PNG de la señal.
- Estado del ciclo en vivo (fase, activo en análisis, progreso) vía WebSocket.
- Historial con WIN/LOSS/DOJI y win rate por nivel de confirmación.
- Ajustes: payout mínimo, activos excluidos, martingala, cortes.
- Interruptor **Modo papel / Modo real**, con confirmación explícita en modal para real.

### 5.3 Config

```yaml
broker:
  email: "<QUOTEX_EMAIL>"
  password: "<QUOTEX_PASSWORD>"
  is_demo: 1                 # 1 = demo, 0 = real
  proxy: "http://isp.decodo.com:10001"
  proxy_user: "<PROXY_USER>"
  proxy_pass: "<PROXY_PASS>"
engine:
  timeframe: 60
  window: 15
  min_base: 66.67
  min_payout: 0
  max_assets: 20
risk:
  mode: paper                # paper | real
  entry_amount: 1.0
  martingale: true
  martingale_levels: 1
  martingale_multiplier: 2.0
  daily_goal: 0
  daily_stop: 0
  max_ops_per_day: 20
```

Las credenciales **no** van hardcodeadas en el código: leer de `config.yaml` o variables de entorno, y nunca exponerlas por la API ni en la UI.

---

## 6. Criterios de aceptación

1. `pytest` verde, con los 5 tests de fórmulas en 50/50.
2. El bridge obtiene SSID y mantiene el stream sin caerse > 30 min (reconecta solo).
3. Barrido completo de activos OTC y emisión de al menos una señal real con su PNG.
4. UI muestra señal, gráfico, historial y estado en vivo.
5. Modo papel por defecto; modo real exige flag + confirmación.
6. Arranca con `docker compose up` y también en local con un script.
7. README con: qué hace, cómo arrancar, cómo calibrar, y **advertencia explícita** de que el acierto histórico medido fue 74 % y **baja** al subir la confirmación (91.67 → 61 %). No prometer rentabilidad.

---

## 7. Prohibiciones

- No inventar fórmulas ni umbrales que no estén en este spec.
- No añadir dependencias que no estén instaladas sin justificarlo.
- No ejecutar operaciones reales por defecto.
- No hardcodear credenciales en el código fuente.
- No tocar `recon/`, `qx/` ni `ARQUITECTURA_REVERSO.md` (son los datos de evidencia).
