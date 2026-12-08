"""Puntuación y decisión (`SPEC_CONSTRUCCION.md` §4.3).

```text
verdes = count(close > open) ; rojas = count(close < open) ; grises = 15 - verdes - rojas
base      = max(verdes, rojas) / 15 * 100
direccion = CALL si verdes > rojas, si no PUT          # color dominante
adx_ok    = adx >= 25 and DI alineado con la dirección
rsi_ok    = False  (regla real no determinada: ver TODO)
confirmacion = base + 5*adx_ok + 5*rsi_ok
emitir si base >= 66.67 (10 de 15 velas) y no hay discrepancia de sanidad
```

La dirección calculada por color debe coincidir con el lado del RSI (verificado
0 excepciones en 50). Si discrepan, **no se emite** y se registra el motivo.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from engine import indicators as ind

WINDOW = 15
MIN_BASE = 66.67
ADX_BONUS = 5.0
RSI_BONUS = 5.0

# TODO(confirmacao_rsi): la condición real de `confirmacao_rsi` no está
# determinada. En las 50 señales capturadas nunca se activó; en el histórico
# aparece en ~1 % de los casos con RSI 48.4 (ver ARQUITECTURA_REVERSO §6.2).
# El spec ordena dejarlo en False y exponer el campo. NO inventar una regla.
RSI_CONFIRMATION_IMPLEMENTED = False


@dataclass
class Score:
    base: float
    direction: str
    green: int
    red: int
    gray: int
    percent_green: float
    percent_red: float
    percent_gray: float
    total: int
    rsi: float | None
    adx: float | None
    plus_di: float | None
    minus_di: float | None
    adx_ok: bool
    rsi_ok: bool
    confirmacion: float
    adx_trend_strength: str
    rsi_side: str | None
    sanity_ok: bool
    emit: bool
    reason: str
    adx_approx: bool = True
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "base": round(self.base, 2),
            "direction": self.direction,
            "green": self.green,
            "red": self.red,
            "gray": self.gray,
            "percent_green": round(self.percent_green, 2),
            "percent_red": round(self.percent_red, 2),
            "percent_gray": round(self.percent_gray, 2),
            "total": self.total,
            "rsi": None if self.rsi is None else round(self.rsi, 2),
            "adx": None if self.adx is None else round(self.adx, 2),
            "adx_approx": self.adx_approx,
            "plus_di": None if self.plus_di is None else round(self.plus_di, 2),
            "minus_di": None if self.minus_di is None else round(self.minus_di, 2),
            "adx_ok": self.adx_ok,
            "rsi_ok": self.rsi_ok,
            "confirmacion": round(self.confirmacion, 2),
            "adx_trend_strength": self.adx_trend_strength,
            "rsi_side": self.rsi_side,
            "sanity_ok": self.sanity_ok,
            "emit": self.emit,
            "reason": self.reason,
            "warnings": list(self.warnings),
        }


def color_stats(candles: Sequence[dict]) -> tuple[int, int, int]:
    """(verdes, rojas, grises) contando `close > open` y `close < open`."""
    green = sum(1 for c in candles if c["close"] > c["open"])
    red = sum(1 for c in candles if c["close"] < c["open"])
    return green, red, len(candles) - green - red


def is_adx_ok(adx: float | None, plus_di: float | None, minus_di: float | None, direction: str) -> bool:
    """ADX como filtro duro: tendencia >= 25 y DI alineado con la dirección."""
    if adx is None or plus_di is None or minus_di is None:
        return False
    if adx < ind.ADX_THRESHOLD:
        return False
    if direction == "CALL":
        return plus_di > minus_di
    if direction == "PUT":
        return minus_di > plus_di
    return False


def confirmation(base: float, adx_ok: bool, rsi_ok: bool) -> float:
    """`confirmacion = base + 5*adx_ok + 5*rsi_ok` (exacto en 50/50)."""
    return base + ADX_BONUS * (1 if adx_ok else 0) + RSI_BONUS * (1 if rsi_ok else 0)


def score_window(
    closed: Sequence[dict],
    adx: float | None = None,
    *,
    window: int = WINDOW,
    min_base: float = MIN_BASE,
    rsi_ok: bool = False,
) -> Score:
    """Calcula todos los campos de una señal sobre las velas cerradas.

    `closed` son las 15 velas cerradas (más vieja primero). `adx` viene de la
    serie larga (aproximado). Si `closed` tiene menos de `window` velas la vela
    no es evaluable: `emit=False`.
    """
    candles = list(closed or [])
    total = len(candles)
    green, red, gray = color_stats(candles)
    # La base se divide por la ventana fija (15), como el original.
    base = (max(green, red) / window * 100.0) if total else 0.0
    direction = "CALL" if green > red else "PUT"

    closes = [c["close"] for c in candles]
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]
    rsi = ind.rsi_cutler(closes) if total >= 2 else None
    di = ind.di_wilder_sums(highs, lows, closes)
    plus_di, minus_di = di if di else (None, None)
    side = ind.rsi_side(rsi)

    warnings: list[str] = []
    if adx is None:
        warnings.append("ADX no disponible (serie corta): adx_ok=False")
    if not RSI_CONFIRMATION_IMPLEMENTED:
        warnings.append("confirmacao_rsi no implementada: queda en False (ver TODO)")
    if total < window:
        warnings.append(f"ventana incompleta: {total}/{window} velas cerradas")

    adx_ok = is_adx_ok(adx, plus_di, minus_di, direction)
    sanity_ok = True if side is None else side == direction
    if not sanity_ok:
        warnings.append(
            f"discrepancia color/RSI: color={direction}, RSI={rsi:.2f} -> {side}; no se emite"
        )

    conf = confirmation(base, adx_ok, rsi_ok)
    # OJO con el borde: 10/15 * 100 = 66.666… < 66.67. El original emite esas
    # señales (base mínima observada = 66.67, "10 de 15 velas"), así que la
    # comparación se hace sobre la base redondeada a 2 decimales, no sobre el
    # float crudo; si no, se descartaría todo el escalón más bajo.
    base_rounded = round(base, 2)
    reason = "ok"
    emit = True
    if total < window:
        emit = False
        reason = "ventana_incompleta"
    elif not sanity_ok:
        emit = False
        reason = "discrepancia_color_rsi"
    elif base_rounded < round(min_base, 2):
        emit = False
        reason = "base_baja"

    strength = "desconocida" if adx is None else ("forte" if adx >= ind.ADX_THRESHOLD else "moderada")

    return Score(
        base=base,
        direction=direction,
        green=green,
        red=red,
        gray=gray,
        percent_green=(green / window * 100.0) if total else 0.0,
        percent_red=(red / window * 100.0) if total else 0.0,
        percent_gray=(gray / window * 100.0) if total else 0.0,
        total=total,
        rsi=rsi,
        adx=adx,
        plus_di=plus_di,
        minus_di=minus_di,
        adx_ok=adx_ok,
        rsi_ok=rsi_ok,
        confirmacion=conf,
        adx_trend_strength=strength,
        rsi_side=side,
        sanity_ok=sanity_ok,
        emit=emit,
        reason=reason,
        warnings=warnings,
    )
