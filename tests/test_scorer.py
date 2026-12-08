"""Tests de la puntuación/decisión y de las reglas de emisión."""

from __future__ import annotations

import pytest

from engine import scorer
from tests.conftest import make_candles


def _candles(green: int, red: int, gray: int = 0, start: float = 100.0):
    """Velas con exactamente `green` alcistas, `red` bajistas y `gray` dojis."""
    opens, closes = [], []
    price = start
    for i in range(green + red + gray):
        if i < green:
            opens.append(price)
            closes.append(price + 1)
        elif i < green + red:
            opens.append(price)
            closes.append(price - 1)
        else:
            opens.append(price)
            closes.append(price)
        price = closes[-1]
    return make_candles(opens, closes)


@pytest.mark.parametrize(
    "green,red,gray,base,conf",
    [
        (10, 5, 0, 66.67, 71.67),
        (11, 4, 0, 73.33, 78.33),
        (12, 3, 0, 80.0, 85.0),
        (13, 2, 0, 86.67, 91.67),
        (14, 1, 0, 93.33, 98.33),
        (3, 12, 0, 80.0, 85.0),
    ],
)
def test_base_and_confirmation_grid(green, red, gray, base, conf):
    score = scorer.score_window(_candles(green, red, gray), adx=50.0)
    assert round(score.base, 2) == base
    assert score.direction == ("CALL" if green > red else "PUT")
    assert round(score.confirmacion, 2) == conf
    assert score.emit is True


def test_confirmation_is_base_plus_five_per_flag():
    score = scorer.score_window(_candles(11, 4), adx=50.0)
    assert score.confirmacion == pytest.approx(
        score.base + 5 * int(score.adx_ok) + 5 * int(score.rsi_ok)
    )
    assert score.rsi_ok is False


def test_adx_below_threshold_removes_bonus():
    score = scorer.score_window(_candles(11, 4), adx=24.99)
    assert score.adx_ok is False
    assert score.adx_trend_strength == "moderada"
    assert round(score.confirmacion, 2) == 73.33


def test_adx_at_threshold_counts():
    score = scorer.score_window(_candles(11, 4), adx=25.0)
    assert score.adx_ok is True
    assert score.adx_trend_strength == "forte"


def test_adx_missing_never_blocks_emission():
    score = scorer.score_window(_candles(11, 4), adx=None)
    assert score.adx is None
    assert score.adx_ok is False
    assert score.emit is True
    assert any("ADX" in w for w in score.warnings)
    assert score.adx_trend_strength == "desconocida"


@pytest.mark.parametrize(
    "adx,plus,minus,direction,expected",
    [
        (80.0, 40.0, 5.0, "CALL", True),
        (80.0, 5.0, 40.0, "PUT", True),
        (80.0, 5.0, 40.0, "CALL", False),   # DI en contra de la dirección
        (80.0, 40.0, 5.0, "PUT", False),
        (24.99, 40.0, 5.0, "CALL", False),  # tendencia débil
        (None, 40.0, 5.0, "CALL", False),   # sin ADX nunca hay adx_ok
        (80.0, None, None, "CALL", False),
        (80.0, 10.0, 0.0, "OTRA", False),   # dirección inválida
    ],
)
def test_is_adx_ok(adx, plus, minus, direction, expected):
    assert scorer.is_adx_ok(adx, plus, minus, direction) is expected


def test_below_threshold_does_not_emit():
    # 9/15 = 60 % < 66.67
    score = scorer.score_window(_candles(9, 6), adx=50.0)
    assert round(score.base, 2) == 60.0
    assert score.emit is False
    assert score.reason == "base_baja"


def test_flat_window_has_zero_base_and_no_emission():
    score = scorer.score_window(_candles(0, 0, 15), adx=0.0)
    assert score.base == 0.0
    assert score.green == 0 and score.red == 0 and score.gray == 15
    assert score.emit is False


def test_tie_on_colors_cannot_reach_threshold():
    """Un empate nunca llega al umbral: 15 velas y max(verdes,rojas) <= 7."""
    score = scorer.score_window(_candles(7, 7, 1), adx=50.0)
    assert score.green == score.red == 7
    assert score.direction == "PUT"  # fórmula del original en el empate
    assert score.emit is False
    assert score.reason == "base_baja"


def test_color_rsi_discrepancy_is_blocked():
    """15 velas verdes pero serie descendente (RSI 0): la guarda bloquea la emisión."""
    candles = []
    for i in range(15):
        open_ = 100.0 - i * 2.0
        close = open_ + 0.5  # verde, pero la serie baja
        candles.append(
            {
                "from": 1_700_000_000 + i * 60,
                "open": open_,
                "close": close,
                "high": max(open_, close) + 0.01,
                "low": min(open_, close) - 0.01,
                "volume": 1.0,
                "to": 1_700_000_000 + i * 60 + 59,
            }
        )
    score = scorer.score_window(candles, adx=50.0)
    assert score.direction == "CALL"
    assert score.rsi_side == "PUT"
    assert score.emit is False
    assert score.reason == "discrepancia_color_rsi"
    assert any("discrepancia" in w for w in score.warnings)


def test_empty_window_is_not_emitted():
    score = scorer.score_window([], adx=None)
    assert score.emit is False
    assert score.reason == "ventana_incompleta"
    assert score.base == 0.0
    assert score.rsi is None
    assert score.plus_di is None


def test_incomplete_window_is_not_emitted():
    score = scorer.score_window(_candles(8, 4), adx=50.0)
    assert score.total == 12
    assert score.emit is False
    assert score.reason == "ventana_incompleta"


def test_min_base_is_configurable():
    candles = _candles(9, 6)
    assert scorer.score_window(candles, adx=50.0, min_base=60.0).emit is True
    assert scorer.score_window(candles, adx=50.0, min_base=66.67).emit is False


def test_rsi_ok_bonus_is_applied_when_requested():
    score = scorer.score_window(_candles(11, 4), adx=50.0, rsi_ok=True)
    assert round(score.confirmacion, 2) == 78.33 + 5
    assert scorer.RSI_CONFIRMATION_IMPLEMENTED is False


def test_percentages_sum_to_hundred():
    score = scorer.score_window(_candles(10, 4, 1), adx=50.0)
    assert score.percent_green + score.percent_red + score.percent_gray == pytest.approx(100.0)


def test_as_dict_rounds_and_keeps_fields():
    payload = scorer.score_window(_candles(11, 4), adx=66.456).as_dict()
    assert payload["adx"] == pytest.approx(66.46, abs=0.01)
    assert payload["base"] == 73.33
    assert payload["direction"] == "CALL"
    assert payload["adx_approx"] is True
    for key in ("rsi", "plus_di", "minus_di", "confirmacion", "adx_ok", "rsi_ok", "reason"):
        assert key in payload
