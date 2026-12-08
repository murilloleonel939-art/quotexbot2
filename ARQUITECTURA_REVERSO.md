# Del Rey — Arquitectura reversa del motor de señales (OTC · M1)

Documento de arquitectura para pasar a diseño/construcción. **No es el bot**: es el plano de cómo funciona el bot observado.

- Objetivo: replicar el funcionamiento del generador de señales OTC M1 (fuera de alcance: login, planes, gamificación, landings).
- Método: análisis de bundles JS públicos + sesión autenticada sobre la API real (`/api`) y el WebSocket (`/ws`) + captura de 15 señales OTC M1 en vivo + 192 señales históricas del propio usuario.
- Fecha de captura: sesión del 2026-12-08. Todo lo marcado como **[comprobado]** viene de payloads reales; lo marcado **[inferido]** es hipótesis con evidencia parcial.

---

## 1. Superficie técnica observada [comprobado]

| Capa | Qué hay |
|---|---|
| Frontend | SPA Vite + React 19, rutas `/app/gerador`, `/app/sinal-analise`, `/app/embed/generator`, `/auto-pilot`. El cliente **no calcula señales**: solo pinta lo que llega. |
| Servidor | `nginx/1.24.0` delante de una API JSON. Todo bajo `/api`. |
| Sesión | Cookie `session_id` (HttpOnly, `Path=/`, ~30 días). No hay Bearer token: la auth es por cookie de sesión. |
| Tiempo real | WebSocket `wss://delrey.site/ws`. Autoriza por cookie + primer mensaje `{type:"set_user_id", user_id}`. Sin cookie responde `{"type":"error","code":"unauthorized"}`. |
| Gráficos | PNG generados en servidor: `/charts/chart_<ATIVO>_<epoch>.png` (1429×707), protegidos por la misma cookie. |
| Broker | Integración Quotex server-side (usuario/clave del broker guardados en el servidor, + 2FA opcional). El cliente nunca ve la sesión del broker. |

---

## 2. Mapa de API relevante [comprobado]

Núcleo del motor:

| Método | Ruta | Función |
|---|---|---|
| POST | `/auth/login` `{email,password}` | sesión (fuera de alcance, pero es el gate) |
| GET | `/brokers/integration` | estado del vínculo con Quotex + config de auto-entry |
| POST | `/brokers/integration/link` `{email,password,code_2fa?}` | vincula cuenta Quotex |
| PUT | `/brokers/integration/auto-entry` `{amount,account_mode,martingale}` | parámetros de entrada automática |
| POST | `/generator/start` `{broker,mercado,timeframe}` | **arranca un ciclo de búsqueda de señal** |
| GET | `/generator/status` | estado + señal + resultado (polling 2–4 s) |
| POST | `/generator/cancel` | corta el ciclo |
| POST | `/generator/schedule-entry` `{ativo,direcao,timeframe,horario_entrada,signal_id,broker}` | agenda la entrada en el broker |
| GET | `/autopilot/status` · PUT `/autopilot/settings` · POST `/autopilot/activate|deactivate` · GET `/autopilot/operations` | piloto automático (bloqueado en plan bronce) |
| GET | `/user/<id>/signal-history` · `/stats` · `/stats-by-asset` · `/insights` | histórico y analítica |
| GET | `/market-radar?days=7` · `/economic-calendar` | contexto de mercado (bloqueado en bronce: `403 feature_locked`, `required_plan: gold`) |

---

## 3. Protocolo WebSocket [comprobado]

Cliente → servidor: `set_user_id`, `enter_signal_screen`, `leave_signal_screen`, `play_tts`, `reset_operation`, `schedule_auto_entry`.

Servidor → cliente:

| Evento | Contenido |
|---|---|
| `user_registered` | `{user_id, has_license}` |
| `session_sync` | estado completo de la sesión del generador (reconexión) |
| `search_start` | `"📈 Classificando ativos por força e tendência..."` |
| `analysis_progress` | `{progress, ativo_atual, atual, total}` — barrido activo por activo |
| `actives_list` | universo de activos del ciclo (`total: 18–19` OTC) |
| `analysis_start` | mensaje de fase |
| `best_asset_found` | **payload completo de la señal** (candles + indicadores + entrada) |
| `generator_status` | mismo JSON que `GET /generator/status`, emitido en cada transición |
| `analysis_error` | p. ej. `"Aguarde o resultado do sinal atual antes de gerar outro."` |
| `autopilot_status` | estado del piloto (solo si el piloto está activo) |

---

## 4. Contrato de una señal (payload real)

```json
{
  "ativo": "USDBDT_otc",
  "ativo_display": "USD/BDT (OTC)",
  "direcao": "PUT",
  "confirmacao": 85.0,
  "confirmacao_base": 80.0,
  "timeframe": "M1",
  "preco_entrada": 127.798,
  "horario_entrada": "13:10",
  "chart_path": "chart_USDBDT_otc_1796746162.png",
  "broker": "quotex",
  "signal_id": 35190,
  "indicadores": {
    "rsi": 27.1, "adx": 95.55,
    "plus_di": 2.28, "minus_di": 37.19,
    "adx_trend_strength": "forte", "adx_direction": "baixa",
    "confirmacao_rsi": false, "confirmacao_adx": true
  },
  "percentuais": {
    "verdes": 3, "vermelhas": 12, "cinzas": 0,
    "percentual_verdes": 20.0, "percentual_vermelhas": 80.0,
    "percentual_cinzas": 0.0, "total_velas": 15
  },
  "proxima_vela": {"horario":"13:10","timestamp":1796746200.0,"segundos_restantes":38},
  "velas": [{"from":1796745540,"open":...,"high":...,"low":...,"close":...}, "… 16 velas …"]
}
```

Observaciones del contrato:

- `velas` trae **16** velas M1: **`velas[0:15]` son las 15 evaluadas** y `velas[15]` es la vela en formación (la de la entrada), que **no** entra en el conteo. Verificado con 3 señales donde ambos cortes dan conteos distintos (35238, 35239, 35243): siempre coincide el corte `[0:15]`.
- `percentuais.total_velas` = 15 siempre. Los **grises** son velas con `close == open` (doji): se cuentan aparte y no suman a verdes ni rojas.
- El timeframe del payload es siempre `M1` incluso si se pidió `M5` **[comprobado en una sonda]** → el generador está fijado a M1; el parámetro `timeframe` no cambia el motor.
- El gráfico es la representación visual de las mismas 15 velas: línea de tendencia (regresión) + línea punteada de precio de entrada + título con `ATIVO · DIRECCIÓN (conf%) · M1`. **No dibuja RSI ni ADX**.

---

## 5. Herramientas de análisis (qué mide realmente)

| Herramienta | Uso [comprobado] |
|---|---|
| **Color de las últimas 15 velas M1** | métrica principal: cuenta verdes / rojas / grises. `total_velas = 15`. |
| **RSI** | campo `rsi` con 1 decimal; se usa como bandera `confirmacao_rsi` (rara vez true). |
| **ADX + DI+ / DI−** | `adx`, `plus_di`, `minus_di`, derivados: `adx_trend_strength` (`forte`) y `adx_direction` (`alta`/`baixa`). |
| **Precio / tendencia** | línea de pendiente (regresión lineal sobre las 15 velas) dibujada en el chart. |
| **Ventana temporal** | entrada en la **siguiente vela** (`horario_entrada` + `segundos_restantes`), expiración 1 vela M1. |
| **Ranking de activos** | fase previa `"Classificando ativos por força e tendência"` sobre 18–19 activos OTC; el ciclo tarda ~40–90 s y avanza ~1 activo/s. |
| **Volatilidad** | el texto del análisis afirma *"volatilidad ok"*, pero **no hay campo de volatilidad/ATR en el payload** → filtro interno no observable desde el cliente **[inferido]**. |
| **Contexto de mercado** | Radar por franja horaria (verde/amarilla/roja) y calendario económico: existen, pero están detrás de plan gold; **no participan** del generador bronce/plata. |

**Lo que NO usa** (verificado por ausencia de campos y de strings en el bundle): MACD, Bollinger, Estocástico, Ichimoku, VWAP, volumen, patrones de velas, noticias en tiempo real, ML/LLM en la ruta de señal (el módulo "Claude Analisa" es otro producto, gold, y no alimenta el generador).

---


## 5 bis. De dónde salen las velas (modelo de una sola petición)

Del Rey **no guarda ticks ni histórico**. Todo el análisis de un activo sale de **una sola petición** al WebSocket de Quotex:

```
42["chart_notification/get",{"asset":"<ATIVO>","version":"1.0.0"}]
   └─ respuesta: { candles: [199 velas del servidor], history: [~10 min de ticks] }
```

Evidencia:

1. Las `candles` del servidor son **estables**: dos peticiones separadas dan 184 de 185 minutos idénticos y solo difiere la vela en formación. No hay deriva que justifique guardar nada.
2. Comparando las 16 velas que publica Del Rey contra las dos fuentes posibles del mismo minuto: coinciden **exactamente con las velas reconstruidas desde los ticks**, y **no** con las `candles` del servidor (2 de 12 minutos tenían `open` distinto). Es decir: **sobrescribe los últimos minutos con velas armadas desde los ticks de esa misma respuesta**, y los primeros minutos reconstruidos quedan parciales porque la ventana de ticks viene truncada (~10 min).
3. El RSI y los DI se reproducen al 100 % **solo** con las 15 velas publicadas y **sin ningún calentamiento** (§6 bis). Si el bot mantuviera una serie propia, esos valores no saldrían de 15 velas.

Consecuencia: un colector que acumule ticks en disco está midiendo otra cosa. La réplica correcta es *stateless*: pedir el chart del activo, reconstruir los últimos minutos desde los ticks de la respuesta, quedarse con las 15 velas cerradas y calcular.

## 6. Regla de decisión [comprobado con 15 señales en vivo + 192 históricas]

```text
entrada: 15 velas M1 cerradas
verdes   = count(close > open)
rojas    = count(close < open)
grises   = 15 - verdes - rojas

base      = max(verdes, rojas) / 15 * 100
direccion = (rojas > verdes) ? PUT : CALL          # color dominante

# alineación de indicadores
adx_ok = (adx >= ~25) AND (direccion == PUT ? minus_di > plus_di : plus_di > minus_di)
         AND adx_trend_strength == "forte"
rsi_ok = <regla interna no reproducible con un solo snapshot>   # ver §6.2

confirmacion = base + 5*adx_ok + 5*rsi_ok          # techo práctico 100

if base >= 66.67:      # 10 de 15 velas
    emitir señal
```

### 6.1 Evidencia de la fórmula

15 capturas en vivo + 192 filas del histórico, todas con `confirmacion_base` sobre la rejilla `k/15`:

| base (velas) | adx_ok | rsi_ok | confirmación | ¿observado? |
|---|---|---|---|---|
| 66.67 (10/15) | ✓ | ✗ | **71.67** | sí (mínimo del sistema) |
| 66.67 (10/15) | ✓ | ✓ | **76.67** | sí (1 en vivo: DOTUSD CALL, RSI 48.4) |
| 73.33 (11/15) | ✓ | ✗ | **78.33** | sí (moda: 86 de 192) |
| 80.00 (12/15) | ✓ | ✗ | **85.00** | sí |
| 80.00 (12/15) | ✓ | ✓ | **90.00** | sí (histórico, TONUSD PUT) |
| 86.67 (13/15) | ✓ | ✗ | **91.67** | sí |
| 93.33 (14/15) | ✓ | ✗ | **98.33** | sí |

Distribución histórica: `71.67 ×20`, `78.33 ×86`, `85.00 ×62`, `91.67 ×21`, `98.33 ×1`, `76.67 ×1`, `90.00 ×1`. Media 81.4. **Ningún valor fuera de la rejilla k/15** → la ventana es fija en 15 velas y el bonus es aditivo de 5.

### 6.2 El indicador problemático: `confirmacao_rsi`

- `adx_ok` fue **true en el 100 %** de las señales emitidas (15/15 en vivo, 0 excepciones) → **el ADX es filtro duro, no puntaje**: sin tendencia fuerte y DI alineado no hay señal.
- `rsi_ok` fue **true en 1 de 15** en vivo y en **2 de 192** históricas (+10 total). Valores RSI observados con `rsi_ok=false`: 15.7, 18.8, 19.4, 24.1, 25.0, 27.1, 34.1, 36.3, 37.3, 38.3, 57.9, 60.3, 73.8, 73.9, 75.1, 75.4, 85.7, 89.6. Con `rsi_ok=true`: 48.4.
- Conclusión honesta: **no es "RSI en sobrecompra/sobreventa"**. La hipótesis más consistente es una condición de **divergencia / pendiente del RSI entre velas** (necesita la serie del RSI, no un snapshot). Impacto práctico bajo: vale **+5** y aparece en ~1 % de las señales. **[inferido]**

### 6.3 Calidad observada (histórico del propio usuario)

| confirmación | WIN | LOSS | Acierto |
|---|---|---|---|
| 71.67 | 18 | 2 | 90 % |
| 78.33 | 60 | 17 | 78 % |
| 85.00 | 42 | 18 | 70 % |
| 91.67 | 11 | 7 | 61 % |
| **Total** | **132** | **46** | **74 %** (14 sin resolver) |

Dato incómodo y útil para diseño: **más confirmación no implica más acierto** en esta muestra (correlación inversa). No es un motor de probabilidad calibrada; es un filtro de tendencia. 192 operaciones es muestra chica: no concluyente, pero suficiente para no vender "a mayor %, mayor acierto".

---


## 6 bis. Fórmulas verificadas contra 50 señales (medición 2026-12-08)

Se capturaron **50 señales** con sus 16 velas y luego se intentó reproducir cada campo numérico desde las propias velas del payload. Resultado:

| Campo | Fórmula | Evidencia |
|---|---|---|
| `rsi` | **RSI(14) de Cutler**: media simple de las últimas 14 variaciones de cierre (no Wilder, **sin calentamiento**: solo las 15 velas del payload) | **exacto en 50/50** (error < 0.02) |
| `plus_di` / `minus_di` | **DI de Wilder con período 14 por sumas**: `100 · ΣDM⁺(14) / ΣTR(14)` sobre las 15 velas | **exacto en 50/50** |
| `direcao` | `CALL` si `rsi > 50`, `PUT` si `rsi < 50` | **0 excepciones en 50** — coincide siempre con el lado del RSI |
| `adx_trend_strength` | `forte` si `adx ≥ 25`; `moderada` por debajo (único caso: 23.59) | 49 `forte`, 1 `moderada` |
| `adx` | media suavizada del `DX(14)`; **suavizado exacto aún no fijado** | ver nota de descartes |
| `confirmacao_rsi` | ver §6.2: en estas 50 señales **nunca** se activó | 0/50 |

**Descartes medidos para el ADX** (todos fallan, error medio y máximo sobre 50 señales):

| Hipótesis | Error medio | Error máximo |
|---|---|---|
| ADX = DX instantáneo | 13.66 | 51.4 |
| Serie histórica, suavizado Wilder (RMA) | 22.8 | 50.5 |
| Serie histórica, SMA de DX | 21.7 | 43.2 |
| Serie histórica, EMA de DX | 19.3 | 40.1 |
| Solo 15 velas, media de DX de sub-ventanas k=1..14 | 15.6 | 37.6 |
| Solo 15 velas, RMA de esas sub-ventanas | 17.6 | 45.7 |

Que **ninguna** variante se acerque tiene una explicación más simple que "historia oculta": todas esas pruebas usaron series **reconstruidas por mí** (velas del servidor de otra petición, o ticks acumulados en disco), no el payload exacto que el bot tenía en la mano al emitir. Con el modelo de una sola petición (§5 bis), el ADX se calcula sobre la serie del mismo instante, y esa serie no la tengo para las señales ya emitidas.

Es el único campo abierto, y se cierra midiendo en vivo: pedir el chart del activo en el mismo minuto en que Del Rey emite la señal y comparar ADX contra ADX con el payload idéntico.

Nota metodológica: el intento con velas del servidor de Quotex y con velas construidas por ticks **falla** para RSI/DI porque sus fórmulas no usan historia, sino exactamente las 15 velas evaluadas. Eso simplifica la réplica: **no hace falta calentamiento** para RSI ni para DI.

## 7. Pipeline completo de un ciclo [comprobado]

```text
1  POST /generator/start {broker, mercado:"otc", timeframe:"M1"}
2  phase = "searching"     → frase: "Obtendo lista de ativos disponíveis"
   WS: actives_list        → universo OTC (18–19 activos; incluye cripto, forex exótico y materias primas OTC)
3  phase = "analyzing"     → WS: search_start ("Classificando ativos por força e tendência")
     por cada activo (≈1/s): WS analysis_progress {progress, ativo_atual, atual/total}
     cálculo de velas + RSI + ADX/DI por activo sobre M1
     ranking por fuerza/tendencia → candidato
4  fase de confirmación: aplica base, adx_ok, rsi_ok → confirmacion
     si confirmacion < umbral: siguiente activo
5  WS best_asset_found → snapshot inmutable (signal_id, chart_path, precio, horario de la próxima vela)
   GET /generator/status → phase "result", signal != null
6  ejecución (dos caminos):
   a) manual: el usuario aprueba en la UI → WS schedule_auto_entry / POST /generator/schedule-entry
   b) desatendida: solo Auto Pilot (plan superior)
7  monitoreo del resultado: cierre de la vela de expiración
     fuentes de resultado en el histórico: result_source = "candle" (monitor_only) | "check_win" (ejecutado en broker)
     → WIN / LOSS / DOJI  (DOJI se contabiliza aparte)
8  consolidación G1: la operación se cierra al resolver la entrada + 1 martingale si LOSS
9  persistencia: fila en signal_history (resultado, martingala_aplicada, pnl, executed, account_mode,
   broker_transaction_id, result_source, entry_amount, chart_path)
```

Estados de fase vistos: `idle → searching → analyzing → result`, con errores `analysis_error` y guardas (`"Aguarde o resultado do sinal atual antes de gerar outro."`: no se puede lanzar otro ciclo con una señal pendiente de resolver).

---

## 8. Gestión de riesgo (esquema real del piloto) [comprobado desde el bundle]

Objeto de configuración por defecto de `PUT /autopilot/settings`:

```json
{
  "entryAmount": 5, "accountMode": "demo", "marketMode": "otc",
  "timeframeMode": "M1", "analysisMode": "trend", "blitzExpirationSeconds": 30,
  "liveStack": "m5_m15", "assetClasses": ["all"], "allowedAssets": "all",
  "limitMode": "daily", "dailyGoal": 50, "dailyStopLoss": 30, "maxOpsPerDay": 20,
  "protection": "martingale",
  "martingaleMode": "auto", "martingaleAutoLevels": 1, "martingaleAutoMultiplier": 2,
  "martingaleValues": [5,10,20], "martingaleTimings": ["next_signal","same_signal","next_signal"],
  "sorosMode": "auto", "sorosAutoLevels": 2, "sorosValues": [5,9.35,17.52],
  "sorosTimings": ["next_signal","next_signal","next_signal"]
}
```

Reglas derivadas:

- Escalera de martingala: `valor_i = entry * multiplicador^i`, hasta 10 niveles máximos; cada nivel decide si entra en la **misma señal** o en la **siguiente** (`same_signal` / `next_signal`).
- Soros: escala no duplicada (5 → 9.35 → 17.52 ≈ 1.87×), reinvierte ganancia.
- Cortes: meta diaria, stop-loss diario, máximo de operaciones/día, `limitMode: daily` (variante por sesión) → estado `limit_stopped`/`paused`.
- Activar/desactivar el piloto **exige la contraseña del broker** (confirmación explícita de riesgo).

---

## 9. Familia de estrategias del piloto (autopilot) [comprobado en bundle, no ejecutables en bronce]

`analysisMode ∈ {trend, retrace, live, live_v2, live_v3, consolidated, blitz5, ema35_retrace, heikin_ashi}`

| Modo | Nombre visible | Pista de implementación |
|---|---|---|
| `trend` | Tendência | el motor descrito en §6 (velas + RSI/ADX) |
| `retrace` | Reversão | contra-tendencia |
| `live`, `live_v2`, `live_v3` | Ao vivo V1/V2/V3 | variantes en tiempo real sobre velas en formación |
| `consolidated` | Consolidação | rango/compresión |
| `blitz5` | Blitz Momentum | velas de **1 segundo**, expiración seleccionable (`blitzExpirationSeconds: 30`) |
| `ema35_retrace` | Retração 2M | retroceso sobre EMA de 35 |
| `heikin_ashi` | Heikin Ashi M2 | velas Heikin Ashi en M2 |

Stacks adicionales: `liveStack: m5_m15` (soportes/resistencias en M5+M15, entrada en M5 últimos 90 s) y `m15_h1` (M15+H1, solo reversión). Tipos de operación: `digital`, `turbo`, `binary`, `blitz`.

---

## 10. Persistencia y analítica [comprobado]

- `signal_history`: `id, user_id, broker, ativo, ativo_display, direcao, confirmacao, timeframe, preco_entrada, preco_saida, resultado, martingale_aplicado, chart_path, created_at, resultado_at, source, analysis_mode, entry_amount, martingale_max_config, pnl, executed, result_source, broker_transaction_id, account_mode`.
- Agregados: `/user/<id>/stats`, `/stats-by-asset`, `/insights?period=week|month`, `/dashboard/rankings`, `/diary` (diario del trader), `/mascot/score` + `record-outcome`.
- `source` distingue `gerador` vs otras fuentes; `analysis_mode` viene `null` en el generador simple.

---

## 11. Gating por plan (afecta qué se puede replicar)

| Feature | Plan mínimo |
|---|---|
| generador + entrada semiautomática + monitoreo + chart | Prata (bronce del usuario ya lo tiene) |
| `autopilot/*`, `market-radar`, `economic-calendar`, `claude-analisa/*` | **Gold** (`403 feature_locked`) |

---

## 12. Huecos y riesgos antes de construir

1. **Regla real de `confirmacao_rsi`**: falta la serie de RSI (no solo snapshot). Se resuelve calculando RSI(14) localmente sobre las 15 velas y comparando contra el flag en ≥100 señales. **[pendiente de medición]**
2. **Períodos de RSI y ADX**: no vienen en el payload. Test: recalcular RSI(14)/ADX(14) sobre las `velas` recibidas y comparar con los valores del servidor; si no cuadran, barrer períodos 7/9/14/21. **Ya se pueden obtener velas M1 reales de Quotex: ver [`qx/QX_ACCESO.md`](qx/QX_ACCESO.md).**
3. **Filtro de "volatilidad" y de grises**: cómo se descartan activos planos no es visible. Test: registrar activos evaluados (`analysis_progress`) vs activos con señal.
4. **Ranking de activos**: el orden de evaluación y el criterio de "fuerza y tendencia" no se expone; solo el resultado final.
5. **Precio de entrada**: `preco_entrada` coincide con el último close (o el open de la vela de entrada) — verificar por activo antes de fijar el contrato.
6. **Riesgo de negocio**: el acierto histórico cae cuando sube la confirmación (§6.3). Cualquier promesa de "más % = más acierto" es falsa con esta muestra.

---

## 13. Blueprint para diseño (módulos a especificar)

```text
[1] market-data-adapter      candles M1 (16 por activo), normalización de símbolos, reintentos
[2] indicator-engine         RSI, ADX, +DI/−DI, conteo de colores, regresión de tendencia
[3] asset-scanner            universo OTC, evaluación por activo, ranking fuerza/tendencia
[4] signal-scorer            base + bonus aditivo (5/5), umbral ≥ 66.67 de base
[5] signal-emitter           snapshot inmutable + chart + programación de entrada
[6] execution-adapter        orden en broker (digital/turbo/binary/blitz), 2FA, demo/real
[7] outcome-monitor          resolución por cierre de vela o por check_win del broker
[8] risk-manager             martingala/soros, G1, meta/stop/límite de operaciones
[9] session-state            máquina de fases + difusión por WebSocket
[10] persistence-analytics   histórico, stats, insights, chart storage
```

Contratos que el diseño debe preservar (para que sea compatible con lo observado):

- `GET /generator/status` devuelve siempre el bloque completo (signal/outcome/auto_entry/operation) — es idempotente y sirve de `session_sync`.
- La emisión es **evento** (`best_asset_found`) y **estado** (`status.signal`) a la vez.
- El `signal_id` es la clave de idempotencia de todo el ciclo (entrada, resultado, TTS, historial).

---

## Anexo A — Muestras en vivo OTC M1 (15 capturas consecutivas)

| # | activo | dir | base | conf | rsi | adx | +DI | −DI | rsi_ok | adx_ok |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | SOLUSD_otc | CALL | 66.67 | 71.67 | 75.1 | 48.0 | 40.8 | 14.5 | ✗ | ✓ |
| 2 | ETHUSD_otc | CALL | 66.67 | 71.67 | 75.4 | 49.3 | 40.8 | 10.4 | ✗ | ✓ |
| 3 | SOLUSD_otc | CALL | 73.33 | 78.33 | 85.7 | 90.6 | 44.4 | 5.1 | ✗ | ✓ |
| 4 | SOLUSD_otc | CALL | 80.00 | 85.00 | 75.0 | 86.3 | 38.9 | 6.9 | ✗ | ✓ |
| 5 | SOLUSD_otc | CALL | 80.00 | 85.00 | 73.8 | 80.0 | 31.7 | 7.2 | ✗ | ✓ |
| 6 | SOLUSD_otc | CALL | 73.33 | 78.33 | 57.9 | 73.4 | 28.0 | 13.3 | ✗ | ✓ |
| 7 | DOTUSD_otc | CALL | 73.33 | 78.33 | 60.3 | 78.3 | 33.3 | 15.1 | ✗ | ✓ |
| 8 | DOTUSD_otc | CALL | 66.67 | 76.67 | 48.4 | 66.3 | 25.1 | 20.2 | ✓ | ✓ |
| 9 | BNBUSD_otc | PUT | 66.67 | 71.67 | 24.1 | 65.6 | 5.0 | 32.2 | ✗ | ✓ |
| 10 | NZDJPY_otc | PUT | 73.33 | 78.33 | 15.7 | 35.3 | 9.8 | 41.6 | ✗ | ✓ |
| 11 | BNBUSD_otc | PUT | 80.00 | 85.00 | 19.4 | 91.0 | 1.0 | 37.2 | ✗ | ✓ |
| 12 | BNBUSD_otc | PUT | 73.33 | 78.33 | 24.5 | 90.2 | 4.0 | 36.5 | ✗ | ✓ |
| 13 | BNBUSD_otc | PUT | 73.33 | 78.33 | 22.7 | 75.6 | 5.1 | 31.3 | ✗ | ✓ |
| 14 | USDARS_otc | CALL | 80.00 | 85.00 | 92.3 | 52.8 | 46.6 | 8.3 | ✗ | ✓ |
| 15 | USDARS_otc | CALL | 80.00 | 85.00 | 93.4 | 51.8 | 45.9 | 6.9 | ✗ | ✓ |

Lectura de la tabla:

- `adx_ok` es **siempre ✓**: confirma que el ADX es un filtro duro del emisor, no un puntaje opcional.
- `conf = base + 5` en 14 de 15; la fila 8 rompe la regla porque `rsi_ok` se activó: `66.67 + 5 + 5 = 76.67`.
- Base mínima vista: `66.67` (10/15 velas) → **umbral de emisión**. Máxima confianza en vivo: `91.67` (USDPHP, captura previa); máximo histórico: `98.33`.
- Dirección = color dominante: PUT siempre con más velas rojas y RSI bajo (15.7–24.5); CALL con más verdes y RSI alto (57.9–93.4). La única CALL con RSI < 50 (fila 8, 48.4) es justamente la que activó `rsi_ok` → el RSI no se usa como simple corte en 50.
- Los grises aparecen poco (0 en todas las capturas), pero el payload los cuenta y excluye del porcentaje.

## Anexo B — Capa de datos del broker

El acceso a velas M1 reales de Quotex (con Cloudflare en medio) está documentado en [`qx/QX_ACCESO.md`](qx/QX_ACCESO.md): WS `ws2.quotex.com`, autorización por SSID y formato de velas/instrumentos verificados en vivo.

## Anexo C — Artefactos de la captura

- `recon/bundles/` — JS de la app (mapper de API en `api-DcyoSJy_.js`).
- `recon/api/` — respuestas de cada endpoint.
- `recon/ws/` — frames crudos del WebSocket.
- `recon/samples2/` — las 15 señales completas.
- `recon/charts/` — PNG generados por el servidor.
- `recon/shots/` — capturas de UI + texto íntegro de la pantalla de señal.
- `qx/` — acceso a Quotex: `QX_ACCESO.md`, `qxws2.js` (colector browser-as-transport), `ws2.jsonl` (tramas crudas), `full-log.json` (login + protocolo).
