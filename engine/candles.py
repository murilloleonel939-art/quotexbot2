"""Construcción de velas M1 a partir de la respuesta de `chart_notification/get`.

Modelo de **una sola petición** (`SPEC_CONSTRUCCION.md` §4.1):

1. Las `candles` del servidor traen 200 velas, **más nueva primero**.
2. Cada fila es `[from, open, close, high, low, volume, to]`. OJO: el orden es
   `open, close, high, low` — **NO es OHLC**. Mapear mal arruina todo.
3. Los `history` traen ~10 minutos de ticks `[ts, price, dir]` (o
   `[asset, ts, price, dir]`; el buffer en vivo del bridge entrega `[ts, price]`).
   Con ellos se reconstruyen las velas de los últimos minutos, que
   **sobrescriben** las del servidor.
4. Se devuelven las 15 últimas velas **cerradas** + la vela en formación.

No se persiste ningún estado: cada análisis parte de una petición nueva.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Sequence

WINDOW = 15
MINUTE = 60


class CandleError(ValueError):
    """Datos de velas/ticks inválidos."""


@dataclass
class Candle:
    """Vela M1 normalizada (claves `from/open/high/low/close/volume/to`)."""

    from_: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    to: float = 0.0

    def as_dict(self) -> dict:
        return {
            "from": self.from_,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "to": self.to,
        }


@dataclass
class Window:
    """Ventana de análisis: 15 cerradas + la que se está formando."""

    closed: list[dict] = field(default_factory=list)
    forming: dict | None = None
    rebuilt_minutes: int = 0

    @property
    def complete(self) -> bool:
        return len(self.closed) >= WINDOW

    @property
    def closes(self) -> list[float]:
        return [c["close"] for c in self.closed]

    @property
    def highs(self) -> list[float]:
        return [c["high"] for c in self.closed]

    @property
    def lows(self) -> list[float]:
        return [c["low"] for c in self.closed]

    @property
    def last_close(self) -> float | None:
        return self.closed[-1]["close"] if self.closed else None


def _num(value, name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise CandleError(f"valor no numérico en {name}: {value!r}") from exc


def parse_server_candle(row: Sequence) -> dict:
    """Convierte `[from, open, close, high, low, volume, to]` en dict normalizado."""
    if not isinstance(row, (list, tuple)) or len(row) < 7:
        raise CandleError(f"fila de vela inválida: {row!r}")
    from_ = int(_num(row[0], "from"))
    open_ = _num(row[1], "open")
    close = _num(row[2], "close")
    high = _num(row[3], "high")
    low = _num(row[4], "low")
    volume = _num(row[5], "volume")
    to = _num(row[6], "to")
    if high < low:
        # El servidor no lo hace, pero si llegara invertido lo corregimos para
        # no romper los indicadores.
        high, low = low, high
    return {
        "from": from_,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "to": to,
    }


def parse_server_candles(rows: Iterable[Sequence]) -> list[dict]:
    """Normaliza y ordena las velas del servidor de más vieja a más nueva."""
    by_from: dict[int, dict] = {}
    for row in rows or []:
        candle = parse_server_candle(row)
        by_from.setdefault(candle["from"], candle)
    return [by_from[k] for k in sorted(by_from)]


def minute_from_ts(ts: float) -> int:
    """Minuto (epoch de inicio de vela M1) al que pertenece un timestamp."""
    return int(ts // MINUTE * MINUTE)


def _tick_parts(tick: Sequence) -> tuple[float, float] | None:
    """Devuelve `(ts, price)` de un tick con o sin nombre de activo delante."""
    if not isinstance(tick, (list, tuple)):
        return None
    if len(tick) >= 4:
        # [asset, ts, price, dir]
        return _num(tick[1], "tick.ts"), _num(tick[2], "tick.price")
    if len(tick) == 3:
        # [ts, price, dir]
        return _num(tick[0], "tick.ts"), _num(tick[1], "tick.price")
    if len(tick) == 2:
        # [ts, price]: formato del buffer en vivo del bridge (`liveTicks` de
        # `bridge/stream.js`). Antes se descartaba y la resolución de la señal
        # caía siempre en las velas del servidor, que llegan 3-5 min tarde.
        return _num(tick[0], "tick.ts"), _num(tick[1], "tick.price")
    return None


def tick_time(tick: Sequence) -> float | None:
    """Timestamp de un tick, aceptando los formatos 2, 3 y 4.

    Existe para que el escáner no repita `float(t[0])`: ese acceso asumía que el
    timestamp era siempre el primer campo y fallaba con los ticks
    `[asset, ts, price, dir]`. Devuelve `None` en vez de lanzar porque un tick
    corrupto del stream no debe tumbar la resolución de la operación.
    """
    try:
        parts = _tick_parts(tick)
    except CandleError:
        return None
    return None if parts is None else parts[0]


def rebuild_from_ticks(
    history: Sequence[Sequence] | None, period: int = MINUTE
) -> dict[int, dict]:
    """Agrupa ticks en velas del período pedido (60 s por defecto).

    `open` = primer tick del bloque, `close` = último, `high`/`low` = extremos,
    `volume` = número de ticks. Ordena los ticks por timestamp antes de agrupar.

    El servidor de Quotex sólo sirve velas de 60 s en `chart_notification/get`
    (period 5 o 15 devuelven la lista vacía), así que las velas cortas hay que
    construirlas aquí a partir de los ticks.
    """
    period = max(1, int(period or MINUTE))
    parsed: list[tuple[float, float]] = []
    for tick in history or []:
        parts = _tick_parts(tick)
        if parts is not None:
            parsed.append(parts)
    parsed.sort(key=lambda p: p[0])

    out: dict[int, dict] = {}
    for ts, price in parsed:
        start = int(ts // period * period)
        candle = out.get(start)
        if candle is None:
            out[start] = {
                "from": start,
                "open": price,
                "high": price,
                "low": price,
                "close": price,
                "volume": 1.0,
                "to": ts,
            }
        else:
            candle["high"] = max(candle["high"], price)
            candle["low"] = min(candle["low"], price)
            candle["close"] = price
            candle["volume"] += 1.0
            candle["to"] = ts
    return out


def build_window(
    server_candles: Sequence[dict],
    tick_candles: dict[int, dict] | None = None,
    window: int = WINDOW,
) -> Window:
    """Mezcla servidor + ticks y corta las `window` velas cerradas + la formándose.

    Las velas reconstruidas por ticks **sobrescriben** a las del servidor del
    mismo minuto. La vela en formación es la del último minuto reconstruido (o,
    si no hay ticks, la más nueva del servidor).
    """
    merged: dict[int, dict] = {}
    for candle in server_candles or []:
        merged[candle["from"]] = candle
    tick_candles = tick_candles or {}
    for from_, candle in tick_candles.items():
        merged[from_] = candle

    if not merged:
        return Window(closed=[], forming=None, rebuilt_minutes=0)

    forming_from = max(tick_candles) if tick_candles else max(merged)
    ordered = [merged[k] for k in sorted(merged)]
    closed = [c for c in ordered if c["from"] < forming_from][-window:]
    return Window(
        closed=closed,
        forming=merged.get(forming_from),
        rebuilt_minutes=len(tick_candles),
    )


def window_from_payload(payload: dict, window: int = WINDOW) -> Window:
    """Arma la ventana directamente desde la respuesta de `chart_notification/get`."""
    if not isinstance(payload, dict):
        raise CandleError("payload de chart inválido")
    server = parse_server_candles(payload.get("candles") or [])
    ticks = rebuild_from_ticks(payload.get("history") or [])
    return build_window(server, ticks, window=window)


def history_series(window: Window, extra_candles: Sequence[dict] | None = None) -> list[dict]:
    """Serie larga (más vieja primero) para el ADX aproximado."""
    series: dict[int, dict] = {}
    for candle in extra_candles or []:
        series[candle["from"]] = candle
    for candle in window.closed:
        series[candle["from"]] = candle
    if window.forming:
        series.setdefault(window.forming["from"], window.forming)
    return [series[k] for k in sorted(series)]


def next_entry_ts(
    forming_from: int | None, now: float, min_seconds: float = 5.0
) -> tuple[int, str]:
    """Vela de la operación: la SIGUIENTE a la que se está formando.

    Da al usuario unos 60 s de antelación para abrir la operación en el bróker,
    que es lo que hace falta en uso real.

    El precio de entrada NO se fija aquí: se toma del cierre de la vela
    inmediatamente anterior cuando la vela de operación ya empezó (ver
    `Scanner.resolve_pending`), de modo que el resultado se calcula con el
    precio al que realmente se abre, no con uno de hace dos velas.
    """
    import math
    import time

    if forming_from is None:
        entry = math.ceil(now / MINUTE) * MINUTE
    else:
        entry = forming_from + MINUTE
        # Si el cálculo se retrasó y esa vela ya empezó, se salta a la siguiente
        # para no emitir sin tiempo de reacción. Se calcula de una vez: un bucle
        # con un `forming_from` inválido (0) recorrería millones de vueltas.
        if entry - now < min_seconds:
            steps = math.ceil((now + min_seconds - entry) / MINUTE)
            entry += max(1, steps) * MINUTE
    stamp = time.strftime("%H:%M", time.gmtime(entry))
    return entry, stamp
