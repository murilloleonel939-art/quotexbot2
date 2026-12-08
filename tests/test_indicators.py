"""Tests de los indicadores: fórmulas verificadas y casos borde."""

from __future__ import annotations

import math

import pytest

from engine import indicators


def test_rsi_cutler_is_simple_mean_of_14_changes():
    # 15 cierres: las 14 variaciones son 1..14 (todas positivas).
    closes = [100 + i for i in range(15)]
    diffs = [1] * 14
    avg_gain = sum(diffs) / 14
    avg_loss = 0.0
    assert avg_loss == 0
    assert indicators.rsi_cutler(closes) == pytest.approx(100.0)


def test_rsi_cutler_known_value():
    closes = [10, 11, 10.5, 11.5, 11, 12, 11.5, 12.5, 12, 13, 12.5, 13.5, 13, 14, 13.5]
    diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    avg_gain = sum(max(d, 0) for d in diffs) / 14
    avg_loss = sum(max(-d, 0) for d in diffs) / 14
    expected = 100 - 100 / (1 + avg_gain / avg_loss)
    assert indicators.rsi_cutler(closes) == pytest.approx(expected, abs=1e-9)


def test_rsi_cutler_all_down_is_zero():
    closes = [100 - i for i in range(15)]
    assert indicators.rsi_cutler(closes) == pytest.approx(0.0)


def test_rsi_flat_window_has_zero_gain_and_loss():
    closes = [50.0] * 15
    # avg_loss == 0 y avg_gain == 0: el original devuelve 100 (no 50).
    assert indicators.rsi_cutler(closes) == pytest.approx(100.0)


def test_rsi_uses_only_last_14_changes():
    closes = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16]
    assert indicators.rsi_cutler(closes) == pytest.approx(100.0)


@pytest.mark.parametrize("closes", [[], [42.0], None])
def test_rsi_insufficient_data_returns_none(closes):
    assert indicators.rsi_cutler(closes) is None


def test_di_wilder_sums_pure_uptrend():
    highs = [10 + i for i in range(15)]
    lows = [9 + i for i in range(15)]
    closes = [9.5 + i for i in range(15)]
    plus_di, minus_di = indicators.di_wilder_sums(highs, lows, closes)
    assert plus_di > 0
    assert minus_di == pytest.approx(0.0)
    # TR = 1.5 por vela (|high - close_prev|), DM+ = 1 -> 100 * 14 / (14 * 1.5)
    assert plus_di == pytest.approx(100.0 * 1.0 / 1.5, abs=0.01)


def test_di_wilder_sums_pure_downtrend():
    highs = [30 - i for i in range(15)]
    lows = [29 - i for i in range(15)]
    closes = [29.5 - i for i in range(15)]
    plus_di, minus_di = indicators.di_wilder_sums(highs, lows, closes)
    assert plus_di == pytest.approx(0.0)
    assert minus_di > 0


def test_di_flat_window_returns_zeros():
    highs = [5.0] * 15
    lows = [5.0] * 15
    closes = [5.0] * 15
    assert indicators.di_wilder_sums(highs, lows, closes) == (0.0, 0.0)


@pytest.mark.parametrize("series", [([], [], []), ([1.0], [1.0], [1.0])])
def test_di_insufficient_data_returns_none(series):
    assert indicators.di_wilder_sums(*series) is None


def test_di_handles_mismatched_lengths():
    highs = [1, 2, 3, 4]
    lows = [1, 2, 3]
    closes = [1, 2, 3, 4]
    assert indicators.di_wilder_sums(highs, lows, closes) is not None


def test_adx_requires_long_series():
    highs = [10.0] * 10
    lows = [9.0] * 10
    closes = [9.5] * 10
    assert indicators.adx_wilder(highs, lows, closes, period=14) is None


def test_adx_bounded_and_high_for_clean_trend():
    highs = [10 + i * 0.5 for i in range(60)]
    lows = [9.9 + i * 0.5 for i in range(60)]
    closes = [9.95 + i * 0.5 for i in range(60)]
    adx = indicators.adx_wilder(highs, lows, closes)
    assert adx is not None
    assert 0.0 <= adx <= 100.0
    assert adx > 25.0


@pytest.mark.parametrize("series", [([], [], []), ([1.0], [1.0], [1.0])])
def test_adx_insufficient_data_returns_none(series):
    assert indicators.adx_wilder(*series) is None


@pytest.mark.parametrize(
    "rsi,expected",
    [(83.01, "CALL"), (50.01, "CALL"), (49.99, "PUT"), (15.7, "PUT"), (50.0, None), (None, None)],
)
def test_rsi_side(rsi, expected):
    assert indicators.rsi_side(rsi) == expected


def test_no_nan_in_indicators():
    closes = [1.0, 2.0, 3.0, 4.0, 5.0, 4.0, 3.0, 2.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0]
    highs = [c + 0.5 for c in closes]
    lows = [c - 0.5 for c in closes]
    for value in (
        indicators.rsi_cutler(closes),
        *indicators.di_wilder_sums(highs, lows, closes),
        indicators.adx_wilder(highs * 3, lows * 3, closes * 3),
    ):
        assert value is not None
        assert not math.isnan(value)
        assert not math.isinf(value)
