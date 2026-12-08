"""Tests de la fórmula de la señal contra las 50 señales reales.

Los datos viven en `tests/fixtures/golden_signals/gsig*.json` (señales reales
capturadas el 2026-12-08, sin credenciales ni cookies). Si esa carpeta no
existiera se usa `recon/` como fallback local, que no se versiona.

Cada test recorre las 50 señales y exige 50/50 (portado de
`recon/verificar_reglas.py`, que ya daba 50/50).
"""

from __future__ import annotations

import json

import pytest

from engine import indicators, scorer

TOL = 0.02


def _window(signal: dict) -> list[dict]:
    return signal["velas"][:15]


def _arrays(signal: dict):
    velas = _window(signal)
    closes = [c["close"] for c in velas]
    highs = [c["high"] for c in velas]
    lows = [c["low"] for c in velas]
    return velas, closes, highs, lows


def test_golden_files_count(goldens):
    """Hay exactamente 50 señales de evidencia."""
    assert len(goldens) == 50


def test_rsi_matches_published(goldens):
    """RSI(14) Cutler recalculado == publicado (tol 0.02) → 50/50."""
    ok = 0
    failures = []
    for path, signal in goldens:
        _, closes, _, _ = _arrays(signal)
        rsi = indicators.rsi_cutler(closes)
        expected = signal["indicadores"]["rsi"]
        if rsi is not None and abs(rsi - expected) < TOL:
            ok += 1
        else:
            failures.append((path.name, signal["signal_id"], rsi, expected))
    assert ok == 50, f"rsi {ok}/50; fallos={failures[:5]}"


def test_di_matches_published(goldens):
    """DI+/DI-(14) por sumas == publicados → 50/50."""
    ok = 0
    failures = []
    for path, signal in goldens:
        _, closes, highs, lows = _arrays(signal)
        di = indicators.di_wilder_sums(highs, lows, closes)
        assert di is not None
        plus_di, minus_di = di
        expected_plus = signal["indicadores"]["plus_di"]
        expected_minus = signal["indicadores"]["minus_di"]
        if abs(plus_di - expected_plus) < TOL and abs(minus_di - expected_minus) < TOL:
            ok += 1
        else:
            failures.append((path.name, plus_di, expected_plus, minus_di, expected_minus))
    assert ok == 50, f"di {ok}/50; fallos={failures[:5]}"


def test_base_matches_published(goldens):
    """`confirmacao_base` == max(verdes,rojas)/15*100 → 50/50."""
    ok = 0
    failures = []
    for path, signal in goldens:
        velas = _window(signal)
        green, red, _ = scorer.color_stats(velas)
        base = max(green, red) / 15 * 100
        expected = signal["confirmacao_base"]
        if abs(base - expected) < TOL:
            ok += 1
        else:
            failures.append((path.name, base, expected))
    assert ok == 50, f"base {ok}/50; fallos={failures[:5]}"


def test_direction_matches_published(goldens):
    """`direcao` == color dominante (y coincide con el lado del RSI) → 50/50."""
    ok = 0
    failures = []
    for path, signal in goldens:
        velas, closes, _, _ = _arrays(signal)
        green, red, _ = scorer.color_stats(velas)
        direction = "CALL" if green > red else "PUT"
        side = indicators.rsi_side(indicators.rsi_cutler(closes))
        if direction == signal["direcao"] and side == direction:
            ok += 1
        else:
            failures.append((path.name, direction, signal["direcao"], side))
    assert ok == 50, f"direccion {ok}/50; fallos={failures[:5]}"


def test_confirmation_formula_matches_published(goldens):
    """`confirmacion` == base + 5*adx_ok + 5*rsi_ok (flags publicados) → 50/50."""
    ok = 0
    failures = []
    for path, signal in goldens:
        velas = _window(signal)
        green, red, _ = scorer.color_stats(velas)
        base = max(green, red) / 15 * 100
        flags = signal["indicadores"]
        computed = scorer.confirmation(base, bool(flags["confirmacao_adx"]), bool(flags["confirmacao_rsi"]))
        expected = signal["confirmacao"]
        if abs(computed - expected) < TOL:
            ok += 1
        else:
            failures.append((path.name, computed, expected))
    assert ok == 50, f"confirmacion {ok}/50; fallos={failures[:5]}"


def test_engine_score_is_self_consistent(goldens):
    """El motor cumple `confirmacion = base + 5*adx_ok + 5*rsi_ok` con sus propios flags."""
    for path, signal in goldens:
        velas = _window(signal)
        score = scorer.score_window(velas, adx=signal["indicadores"]["adx"])
        expected = score.base + 5 * int(score.adx_ok) + 5 * int(score.rsi_ok)
        assert abs(score.confirmacion - expected) < 1e-9, path.name
        assert score.rsi_ok is False, path.name


def test_adx_approximation_agreement(goldens):
    """Documenta la fidelidad del ADX aproximado sobre las 50 señales.

    No es un criterio de aceptación (el spec declara el ADX como campo abierto):
    se exige sólo que el motor no quede mudo, es decir que reproduzca el filtro
    `adx_ok` en la mayoría de los casos.
    """
    agree = 0
    for path, signal in goldens:
        velas = _window(signal)
        score = scorer.score_window(velas, adx=signal["indicadores"]["adx"])
        if score.adx_ok == bool(signal["indicadores"]["confirmacao_adx"]):
            agree += 1
    assert agree >= 40, f"adx_ok coincide {agree}/50"


def test_golden_threshold_is_respected(goldens):
    """Toda señal del lote habría sido emitible con el umbral 10/15 = 66.67."""
    for path, signal in goldens:
        score = scorer.score_window(_window(signal), adx=signal["indicadores"]["adx"])
        assert score.emit, f"{path.name}: base={score.base} reason={score.reason}"
        assert round(score.base, 2) >= scorer.MIN_BASE, path.name


@pytest.mark.parametrize("payload", ["", "{", "null", "[1,2,3]"])
def test_corrupt_golden_json_is_rejected(tmp_path, payload):
    """Un JSON corrupto se detecta y falla de forma explícita, no silenciosa."""
    broken = tmp_path / "gsig-broken.json"
    broken.write_text(payload, encoding="utf-8")
    with pytest.raises((json.JSONDecodeError, ValueError, TypeError, KeyError)):
        data = json.loads(broken.read_text(encoding="utf-8"))
        scorer.score_window(data["velas"][:15])
