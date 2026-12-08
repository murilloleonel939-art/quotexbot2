"""Indicadores del motor de señales OTC M1.

Fórmulas verificadas contra 50 señales reales (ver `SPEC_CONSTRUCCION.md` §4.2 y
`recon/verificar_reglas.py`):

* RSI(14) de **Cutler**: media SIMPLE de las últimas 14 variaciones de cierre.
  Sin calentamiento: se calcula únicamente con las 15 velas cerradas.
* DI+/DI-(14) de Wilder por **SUMAS** (no RMA, no EMA).
* ADX: **aproximado**. El suavizado exacto del original no se pudo fijar
  (`ARQUITECTURA_REVERSO.md` §6 bis). Se implementa Wilder(14) sobre la serie
  larga disponible (velas del servidor + reconstruidas por ticks) y se marca
  como aproximado en la UI y en el log. No bloquea la emisión.
"""

from __future__ import annotations

from typing import Sequence

RSI_PERIOD = 14
DI_PERIOD = 14
ADX_PERIOD = 14
ADX_THRESHOLD = 25.0

__all__ = [
    "RSI_PERIOD",
    "DI_PERIOD",
    "ADX_PERIOD",
    "ADX_THRESHOLD",
    "rsi_cutler",
    "di_wilder_sums",
    "adx_wilder",
]


def rsi_cutler(closes: Sequence[float], period: int = RSI_PERIOD) -> float | None:
    """RSI de Cutler sobre la serie de cierres dada (sin calentamiento).

    `avg_gain`/`avg_loss` se dividen **siempre** por `period`, igual que el
    original: con menos de `period` diferencias el valor queda subestimado,
    pero es fiel a la referencia y sólo ocurre con ventanas incompletas.

    Devuelve `100.0` cuando `avg_loss == 0` (caso borde obligatorio).
    Devuelve `None` si no hay al menos dos cierres.
    """
    if closes is None or len(closes) < 2:
        return None
    diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    diffs = diffs[-period:]
    avg_gain = sum(max(d, 0.0) for d in diffs) / period
    avg_loss = sum(max(-d, 0.0) for d in diffs) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def di_wilder_sums(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    period: int = DI_PERIOD,
) -> tuple[float, float] | None:
    """DI+ y DI-(14) de Wilder por sumas sobre la ventana dada.

    Devuelve `(plus_di, minus_di)`. Si la suma de TR es 0 (ventana plana)
    devuelve `(0.0, 0.0)`, igual que la referencia. Devuelve `None` si faltan
    datos (longitudes distintas, menos de 2 velas o series vacías).
    """
    if not highs or not lows or not closes:
        return None
    n = min(len(highs), len(lows), len(closes))
    if n < 2:
        return None

    tr_sum = 0.0
    plus_sum = 0.0
    minus_sum = 0.0
    tr: list[float] = []
    dm_plus: list[float] = []
    dm_minus: list[float] = []
    for i in range(1, n):
        tr.append(
            max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
        )
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        dm_plus.append(up if (up > dn and up > 0) else 0.0)
        dm_minus.append(dn if (dn > up and dn > 0) else 0.0)

    tr_sum = sum(tr[-period:])
    plus_sum = sum(dm_plus[-period:])
    minus_sum = sum(dm_minus[-period:])
    if tr_sum == 0:
        return (0.0, 0.0)
    return (100.0 * plus_sum / tr_sum, 100.0 * minus_sum / tr_sum)


def adx_wilder(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    period: int = ADX_PERIOD,
) -> float | None:
    """ADX(14) **aproximado** por suavizado de Wilder sobre la serie disponible.

    Requiere una serie más larga que las 15 velas evaluadas (velas del servidor
    + reconstruidas por ticks). Ver la nota del módulo: el suavizado del
    original no está fijado, así que el valor es una aproximación declarada.

    Devuelve `None` si no hay datos suficientes para calcular al menos un DX.
    """
    if not highs or not lows or not closes:
        return None
    n = min(len(highs), len(lows), len(closes))
    if n < period + 1:
        return None

    tr: list[float] = []
    dm_plus: list[float] = []
    dm_minus: list[float] = []
    for i in range(1, n):
        tr.append(
            max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
        )
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        dm_plus.append(up if (up > dn and up > 0) else 0.0)
        dm_minus.append(dn if (dn > up and dn > 0) else 0.0)

    if len(tr) < period:
        return None

    def _dx(tr_s: float, p_s: float, n_s: float) -> float:
        if tr_s == 0:
            return 0.0
        pdi = 100.0 * p_s / tr_s
        mdi = 100.0 * n_s / tr_s
        denom = pdi + mdi
        if denom == 0:
            return 0.0
        return 100.0 * abs(pdi - mdi) / denom

    tr_s = sum(tr[:period])
    p_s = sum(dm_plus[:period])
    n_s = sum(dm_minus[:period])
    dxs: list[float] = [_dx(tr_s, p_s, n_s)]
    for i in range(period, len(tr)):
        tr_s = tr_s - tr_s / period + tr[i]
        p_s = p_s - p_s / period + dm_plus[i]
        n_s = n_s - n_s / period + dm_minus[i]
        dxs.append(_dx(tr_s, p_s, n_s))

    if len(dxs) < period:
        # Serie corta: promedio simple de los DX disponibles (aproximación).
        return sum(dxs) / len(dxs)

    adx = sum(dxs[:period]) / period
    for dx in dxs[period:]:
        adx = (adx * (period - 1) + dx) / period
    return adx


def rsi_side(rsi: float | None) -> str | None:
    """Lado del RSI: CALL si `rsi > 50`, PUT si `rsi < 50`, None si es 50 exacto.

    Verificado con 0 excepciones en las 50 señales: `direcao` siempre coincide
    con el lado del RSI (`ARQUITECTURA_REVERSO.md` §6 bis).
    """
    if rsi is None:
        return None
    if rsi > 50.0:
        return "CALL"
    if rsi < 50.0:
        return "PUT"
    return None
