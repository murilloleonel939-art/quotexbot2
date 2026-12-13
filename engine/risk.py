"""Gestión de riesgo del modo papel: martingala, cortes y modo de operación.

Reglas del spec (§4.5) y del esquema real observado (§8):

* Martingala: `entry * multiplicador^nivel`, máximo de niveles configurable.
  El nivel es **informativo**: el importe del barrido es siempre la entrada base
  (`entry_amount`). El doblado lo aplica únicamente la G1, que es otra fila.
* Cortes: meta diaria, stop-loss diario y máximo de operaciones por día.
* Modo papel por defecto; real exige `risk.mode: real` **y** `risk.allow_real`
  **y** confirmación en la UI (`armed`).

El PnL es **aproximado**: el payout real del broker no viene en el payload de la
señal, así que cada WIN suma `amount` y cada LOSS resta `amount` (payout 100 %).
TODO: usar el payout del instrumento cuando se cierre el adaptador de ejecución.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Sequence

MAX_MARTINGALE_LEVELS = 10


@dataclass
class RiskDecision:
    allowed: bool
    amount: float
    level: int
    reason: str
    mode: str
    pnl_day: float
    ops_day: int

    def as_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "amount": round(self.amount, 2),
            "level": self.level,
            "reason": self.reason,
            "mode": self.mode,
            "pnl_day": round(self.pnl_day, 2),
            "ops_day": self.ops_day,
        }


def day_start(ts: float | None = None) -> float:
    """Inicio del día UTC (epoch) para los cortes diarios."""
    ts = time.time() if ts is None else ts
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp()


def martingale_level(outcomes: Sequence[str], max_levels: int) -> int:
    """Nivel de martingala: pérdidas consecutivas desde la última no-LOSS."""
    level = 0
    for outcome in reversed(list(outcomes)):
        if (outcome or "").upper() == "LOSS":
            level += 1
        else:
            break
    return min(level, max(0, max_levels))


def amount_for_level(entry_amount: float, level: int, multiplier: float) -> float:
    if entry_amount <= 0:
        return 0.0
    return round(entry_amount * (multiplier ** max(0, level)), 2)


def pnl_of(outcomes: Iterable[str], amounts: Iterable[float]) -> float:
    total = 0.0
    for outcome, amount in zip(outcomes, amounts):
        value = float(amount or 0.0)
        tag = (outcome or "").upper()
        if tag == "WIN":
            total += value
        elif tag == "LOSS":
            total -= value
    return total


def evaluate(
    cfg,
    today_signals: Sequence[dict],
    *,
    now: float | None = None,
) -> RiskDecision:
    """Decide si se puede emitir otra operación y con qué importe.

    El importe de una señal de barrido es **siempre** `risk.entry_amount`: el
    doblado de la martingala lo hace `Scanner._apply_martingale` sobre la fila de
    la G1. Devolver aquí el importe doblado marcaba la señal de análisis como G1
    y la G1 real volvía a doblar sobre ese importe (4x), saltándose
    `martingale_levels`. `level` se mantiene como dato informativo (pérdidas
    consecutivas acotadas por `martingale_levels`).
    """
    risk = cfg.risk
    mode = str(risk.get("mode", "paper")).lower()
    entry_amount = float(risk.get("entry_amount", 1.0) or 0.0)
    levels = int(risk.get("martingale_levels", 1) or 0)
    levels = max(0, min(levels, MAX_MARTINGALE_LEVELS))
    max_ops = int(risk.get("max_ops_per_day", 0) or 0)
    goal = float(risk.get("daily_goal", 0) or 0.0)
    stop = float(risk.get("daily_stop", 0) or 0.0)

    resolved = [s for s in today_signals if s.get("status") == "resolved"]
    outcomes = [s.get("outcome") or "" for s in resolved]
    amounts = [float(s.get("amount") or 0.0) for s in resolved]
    pnl = pnl_of(outcomes, amounts)
    ops = len(today_signals)

    level = 0
    if risk.get("martingale", True):
        level = martingale_level(outcomes, levels)
    amount = entry_amount

    reason = "ok"
    allowed = True
    if max_ops and ops >= max_ops:
        allowed, reason = False, "limite_operaciones_dia"
    elif stop > 0 and pnl <= -abs(stop):
        allowed, reason = False, "stop_loss_diario"
    elif goal > 0 and pnl >= abs(goal):
        allowed, reason = False, "meta_diaria_alcanzada"
    elif amount <= 0:
        allowed, reason = False, "importe_invalido"

    return RiskDecision(
        allowed=allowed,
        amount=amount,
        level=level,
        reason=reason,
        mode=mode,
        pnl_day=pnl,
        ops_day=ops,
    )


def can_trade_real(cfg) -> tuple[bool, str]:
    """El modo real requiere flag + confirmación armada (nunca por defecto)."""
    if str(cfg.risk.get("mode", "paper")).lower() != "real":
        return (False, "modo_papel")
    if not cfg.risk.get("allow_real"):
        return (False, "falta_flag_allow_real")
    if not getattr(cfg, "real_mode_armed", False):
        return (False, "falta_confirmacion_ui")
    # TODO(execution): el protocolo de órdenes de Quotex no está verificado en
    # las capturas (sólo lectura). No se envía ninguna orden real hasta tenerlo.
    return (False, "ejecucion_real_no_implementada")
