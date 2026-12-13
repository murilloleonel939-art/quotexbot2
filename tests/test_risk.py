"""Tests de gestión de riesgo: martingala, cortes diarios y modo de operación."""

from __future__ import annotations

import pytest

from engine import risk
from engine.config import Config, DEFAULTS


def _cfg(**risk_overrides) -> Config:
    import copy

    data = copy.deepcopy(DEFAULTS)
    data["risk"].update(risk_overrides)
    return Config(data=data)


def test_martingale_level_counts_trailing_losses():
    assert risk.martingale_level([], 5) == 0
    assert risk.martingale_level(["WIN"], 5) == 0
    assert risk.martingale_level(["WIN", "LOSS"], 5) == 1
    assert risk.martingale_level(["LOSS", "LOSS"], 5) == 2
    assert risk.martingale_level(["LOSS", "WIN", "LOSS"], 5) == 1


def test_martingale_level_respects_cap():
    assert risk.martingale_level(["LOSS"] * 5, 2) == 2


def test_amount_for_level():
    assert risk.amount_for_level(1.0, 0, 2.0) == 1.0
    assert risk.amount_for_level(1.0, 3, 2.0) == 8.0
    assert risk.amount_for_level(0.0, 2, 2.0) == 0.0
    assert risk.amount_for_level(1.0, 0, 0.0) == 1.0


def test_pnl_of():
    assert risk.pnl_of(["WIN", "LOSS", "DOJI"], [1, 2, 4]) == -1.0


def test_evaluate_default_paper_and_amount():
    decision = risk.evaluate(_cfg(mode="paper", entry_amount=2.0), [])
    assert decision.allowed is True
    assert decision.mode == "paper"
    assert decision.amount == 2.0
    assert decision.level == 0


def test_evaluate_does_not_double_amount_after_loss():
    """El barrido emite siempre la entrada base: la escalera la lleva la G1."""
    today = [{"status": "resolved", "outcome": "LOSS", "amount": 1.0}]
    decision = risk.evaluate(_cfg(entry_amount=1.0, martingale=True, martingale_levels=2), today)
    # `level` sigue siendo informativo (pérdidas consecutivas)…
    assert decision.level == 1
    # …pero el importe no se dobla aquí: doblarlo marcaba la señal de análisis
    # como G1 y la G1 real volvía a doblar sobre ese importe (4x).
    assert decision.amount == 1.0


def test_evaluate_ignores_martingale_when_disabled():
    today = [{"status": "resolved", "outcome": "LOSS", "amount": 1.0}]
    decision = risk.evaluate(_cfg(entry_amount=1.0, martingale=False), today)
    assert decision.level == 0
    assert decision.amount == 1.0


def test_max_ops_per_day_blocks():
    today = [{"status": "resolved", "outcome": "WIN", "amount": 1.0} for _ in range(3)]
    decision = risk.evaluate(_cfg(max_ops_per_day=3), today)
    assert decision.allowed is False
    assert decision.reason == "limite_operaciones_dia"


def test_daily_stop_blocks():
    today = [{"status": "resolved", "outcome": "LOSS", "amount": 5.0}]
    decision = risk.evaluate(_cfg(daily_stop=5.0, max_ops_per_day=100), today)
    assert decision.allowed is False
    assert decision.reason == "stop_loss_diario"
    assert decision.pnl_day == -5.0


def test_daily_goal_blocks():
    today = [{"status": "resolved", "outcome": "WIN", "amount": 10.0}]
    decision = risk.evaluate(_cfg(daily_goal=10.0, max_ops_per_day=100), today)
    assert decision.allowed is False
    assert decision.reason == "meta_diaria_alcanzada"


def test_invalid_amount_blocks():
    decision = risk.evaluate(_cfg(entry_amount=0.0), [])
    assert decision.allowed is False
    assert decision.reason == "importe_invalido"


def test_day_start_is_midnight_utc():
    start = risk.day_start(1_700_000_123)
    assert start % 86400 == 0
    assert start <= 1_700_000_123 < start + 86400


@pytest.mark.parametrize(
    "mode,allow_real,armed,reason",
    [
        ("paper", False, False, "modo_papel"),
        ("real", False, False, "falta_flag_allow_real"),
        ("real", True, False, "falta_confirmacion_ui"),
        ("real", True, True, "ejecucion_real_no_implementada"),
    ],
)
def test_can_trade_real(mode, allow_real, armed, reason):
    cfg = _cfg(mode=mode, allow_real=allow_real)
    cfg.real_mode_armed = armed
    allowed, why = risk.can_trade_real(cfg)
    assert allowed is False
    assert why == reason


def test_default_mode_is_paper():
    cfg = Config()
    assert cfg.mode == "paper"
    assert cfg.is_real is False
