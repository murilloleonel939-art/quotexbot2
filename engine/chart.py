"""Gráfico PNG de la señal, dibujado con PIL (sin matplotlib).

Replica lo que dibuja el original (`ARQUITECTURA_REVERSO.md` §4): las mismas 15
velas cerradas + la vela en formación, una línea de tendencia (regresión
lineal), una línea punteada con el precio de entrada y el título
`ATIVO · DIRECCIÓN (conf%) · M1`. No dibuja RSI ni ADX.
"""

from __future__ import annotations

import math
import os
from typing import Sequence

from PIL import Image, ImageDraw, ImageFont

WIDTH = 1429
HEIGHT = 707
BG = (13, 17, 23)
GRID = (32, 39, 48)
AXIS_TEXT = (139, 148, 158)
GREEN = (34, 197, 94)
RED = (239, 68, 68)
GRAY = (148, 163, 184)
ENTRY = (250, 204, 21)
TREND = (96, 165, 250)
TITLE = (226, 232, 240)

_FONT_CANDIDATES = {
    "regular": [
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    ],
    "bold": [
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    ],
}


def _font(kind: str, size: int) -> ImageFont.ImageFont:
    for path in _FONT_CANDIDATES[kind]:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow muy viejo
        return ImageFont.load_default()


def _price_fmt(value: float) -> str:
    if value is None:
        return "-"
    magnitude = abs(value)
    if magnitude >= 1000:
        return f"{value:,.2f}"
    if magnitude >= 10:
        return f"{value:.3f}"
    if magnitude >= 1:
        return f"{value:.4f}"
    return f"{value:.5f}"


def linear_regression(values: Sequence[float]) -> tuple[float, float]:
    """Pendiente e intercepto de la regresión lineal y = a + b*x."""
    n = len(values)
    if n == 0:
        return (0.0, 0.0)
    if n == 1:
        return (0.0, values[0])
    xs = list(range(n))
    mean_x = sum(xs) / n
    mean_y = sum(values) / n
    num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, values))
    den = sum((x - mean_x) ** 2 for x in xs)
    slope = 0.0 if den == 0 else num / den
    return (slope, mean_y - slope * mean_x)


def render_signal_chart(
    candles: Sequence[dict],
    asset: str,
    display: str,
    direction: str,
    confirmacion: float,
    entry_price: float,
    out_path: str,
    *,
    timeframe: str = "M1",
    adx_note: str | None = None,
    title_suffix: str = "",
) -> str:
    """Dibuja el PNG de la señal y devuelve la ruta escrita."""
    series = list(candles)
    if not series:
        raise ValueError("no hay velas para dibujar")

    img = Image.new("RGB", (WIDTH, HEIGHT), BG)
    draw = ImageDraw.Draw(img)
    f_title = _font("bold", 30)
    f_sub = _font("regular", 20)
    f_axis = _font("regular", 17)
    f_small = _font("regular", 15)

    left, right = 90, WIDTH - 40
    top, bottom = 120, HEIGHT - 70

    highs = [c["high"] for c in series]
    lows = [c["low"] for c in series]
    price_high = max(highs)
    price_low = min(lows)
    if entry_price is not None:
        price_high = max(price_high, entry_price)
        price_low = min(price_low, entry_price)
    if math.isclose(price_high, price_low):
        price_high += max(abs(price_high) * 1e-4, 1e-6)
        price_low -= max(abs(price_low) * 1e-4, 1e-6)
    pad = (price_high - price_low) * 0.08
    price_high += pad
    price_low -= pad

    def y_of(price: float) -> float:
        return top + (price_high - price) / (price_high - price_low) * (bottom - top)

    # Rejilla horizontal + etiquetas de precio
    for i in range(6):
        price = price_low + (price_high - price_low) * i / 5
        y = y_of(price)
        draw.line([(left, y), (right, y)], fill=GRID, width=1)
        draw.text((12, y - 9), _price_fmt(price), fill=AXIS_TEXT, font=f_axis)

    # Velas
    n = len(series)
    slot = (right - left) / n
    body_w = max(3.0, slot * 0.62)
    for i, candle in enumerate(series):
        cx = left + slot * (i + 0.5)
        color = GREEN if candle["close"] > candle["open"] else RED if candle["close"] < candle["open"] else GRAY
        y_high = y_of(candle["high"])
        y_low = y_of(candle["low"])
        y_open = y_of(candle["open"])
        y_close = y_of(candle["close"])
        draw.line([(cx, y_high), (cx, y_low)], fill=color, width=2)
        y_top, y_bottom = min(y_open, y_close), max(y_open, y_close)
        if y_bottom - y_top < 2:
            y_bottom = y_top + 2
        draw.rectangle([cx - body_w / 2, y_top, cx + body_w / 2, y_bottom], fill=color)

    # Línea de tendencia (regresión sobre los cierres)
    closes = [c["close"] for c in series]
    slope, intercept = linear_regression(closes)
    pts = []
    for i in range(n):
        price = intercept + slope * i
        pts.append((left + slot * (i + 0.5), y_of(price)))
    if len(pts) >= 2:
        draw.line(pts, fill=TREND, width=2)

    # Precio de entrada en punteado
    if entry_price is not None:
        y_entry = y_of(entry_price)
        x = left
        while x < right:
            draw.line([(x, y_entry), (min(x + 12, right), y_entry)], fill=ENTRY, width=2)
            x += 22
        label = f"entrada {_price_fmt(entry_price)}"
        label_w = draw.textlength(label, font=f_small)
        draw.rectangle(
            [left + 4, y_entry - 24, left + 14 + label_w, y_entry - 4], fill=BG
        )
        draw.text((left + 8, y_entry - 22), label, fill=ENTRY, font=f_small)

    # Título y subtítulo
    title = f"{display or asset} · {direction} ({confirmacion:.2f}%) · {timeframe}"
    draw.text((40, 34), title, fill=TITLE, font=f_title)
    subtitle = (
        f"{n} velas · precio entrada {_price_fmt(entry_price)}"
        if adx_note is None
        else f"{n} velas · precio entrada {_price_fmt(entry_price)} · {adx_note}"
    )
    if title_suffix:
        subtitle = f"{subtitle} · {title_suffix}"
    draw.text((40, 78), subtitle, fill=AXIS_TEXT, font=f_sub)

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    img.save(out_path, format="PNG", optimize=True)
    return out_path


def chart_filename(asset: str, ts: float) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in asset)
    return f"chart_{safe}_{int(ts)}.png"


def prune_charts(charts_dir, max_age_seconds: float = 3 * 3600, now: float | None = None) -> int:
    """Borra los PNG de señales más viejos que `max_age_seconds`.

    Cada señal deja un PNG de ~150 KB y no había nada que los borrara: `charts/`
    crecía hasta llenar el disco del servidor. Los gráficos son sólo evidencia
    visual de las últimas horas, así que se purgan pasadas 3 h.

    Sólo se tocan ficheros `chart_*.png` del directorio (nada de subdirectorios
    ni otros ficheros) y un fallo por fichero no aborta el barrido: es limpieza
    de fondo, no debe romper el ciclo del motor. Devuelve cuántos borró.
    """
    import time

    now = time.time() if now is None else float(now)
    cutoff = now - float(max_age_seconds)
    try:
        names = os.listdir(charts_dir)
    except OSError:  # directorio inexistente o sin permisos: nada que hacer
        return 0
    deleted = 0
    for name in names:
        if not (name.startswith("chart_") and name.endswith(".png")):
            continue
        path = os.path.join(charts_dir, name)
        try:
            if not os.path.isfile(path):
                continue
            if os.path.getmtime(path) > cutoff:
                continue
            os.remove(path)
        except OSError:
            continue
        deleted += 1
    return deleted
