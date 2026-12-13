"""Tests del gráfico PNG (PIL) y de la regresión de tendencia."""

from __future__ import annotations

import os

import pytest
from PIL import Image

from engine import chart


CANDLES = [
    {"from": 1_700_000_000 + i * 60, "open": 1.0 + i * 0.001, "close": 1.0 + i * 0.0012,
     "high": 1.0 + i * 0.0015, "low": 1.0 + i * 0.0008, "volume": 1, "to": 0}
    for i in range(16)
]


def test_linear_regression_straight_line():
    slope, intercept = chart.linear_regression([1, 2, 3, 4, 5])
    assert slope == pytest.approx(1.0)
    assert intercept == pytest.approx(1.0)


def test_linear_regression_edge_cases():
    assert chart.linear_regression([]) == (0.0, 0.0)
    assert chart.linear_regression([7.0]) == (0.0, 7.0)
    slope, intercept = chart.linear_regression([3.0, 3.0, 3.0])
    assert slope == 0.0 and intercept == 3.0


def test_render_writes_png(tmp_path):
    out = tmp_path / "chart.png"
    path = chart.render_signal_chart(
        CANDLES,
        asset="USDEGP_otc",
        display="USD/EGP (OTC)",
        direction="CALL",
        confirmacion=78.33,
        entry_price=1.002,
        out_path=str(out),
    )
    assert path == str(out)
    with Image.open(out) as img:
        assert img.format == "PNG"
        assert img.size == (chart.WIDTH, chart.HEIGHT)
        assert img.mode == "RGB"


def test_render_creates_missing_directories(tmp_path):
    out = tmp_path / "sub" / "dir" / "chart.png"
    chart.render_signal_chart(CANDLES, "A_otc", "A", "PUT", 71.67, 1.0, str(out))
    assert out.exists()


def test_render_flat_series_does_not_crash(tmp_path):
    flat = [
        {"from": 1_700_000_000 + i * 60, "open": 5.0, "close": 5.0, "high": 5.0, "low": 5.0,
         "volume": 1, "to": 0}
        for i in range(16)
    ]
    out = tmp_path / "flat.png"
    chart.render_signal_chart(flat, "F_otc", "F", "PUT", 66.67, 5.0, str(out))
    assert out.exists()


def test_render_single_candle(tmp_path):
    out = tmp_path / "one.png"
    chart.render_signal_chart(CANDLES[:1], "A_otc", "A", "CALL", 66.67, 1.0, str(out))
    assert out.exists()


def test_render_without_entry_price(tmp_path):
    out = tmp_path / "noentry.png"
    chart.render_signal_chart(CANDLES, "A_otc", "A", "CALL", 66.67, None, str(out))
    assert out.exists()


def test_render_empty_series_raises(tmp_path):
    with pytest.raises(ValueError):
        chart.render_signal_chart([], "A_otc", "A", "CALL", 66.67, 1.0, str(tmp_path / "x.png"))


def test_chart_filename_is_safe():
    name = chart.chart_filename("USD/EGP_otc", 1796750673)
    assert name == "chart_USD_EGP_otc_1796750673.png"
    assert "/" not in name


def test_price_format():
    assert chart._price_fmt(0.5978) == "0.59780"
    assert chart._price_fmt(53.1) == "53.100"
    assert chart._price_fmt(1234.5678) == "1,234.57"
    assert chart._price_fmt(7.5) == "7.5000"


def _touch_png(path, mtime: float) -> None:
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    os.utime(path, (mtime, mtime))


def test_prune_charts_deletes_only_old_signal_pngs(tmp_path):
    """Los PNG de señales de más de 3 h se borran; lo demás no se toca."""
    now = 1_796_000_000.0
    old = now - 4 * 3600
    fresh = now - 10
    old_png = tmp_path / "chart_TEST_otc_1796000000.png"
    fresh_png = tmp_path / "chart_TEST_otc_1796111111.png"
    other_png = tmp_path / "otro.png"
    other_txt = tmp_path / "notas.txt"
    subdir = tmp_path / "chart_sub"          # subdirectorio: ni se mira
    subdir.mkdir()
    for path, mtime in (
        (old_png, old),
        (fresh_png, fresh),
        (other_png, old),
        (other_txt, old),
        (subdir / "chart_viejo.png", old),
    ):
        _touch_png(path, mtime)

    deleted = chart.prune_charts(tmp_path, max_age_seconds=3 * 3600, now=now)

    assert deleted == 1
    assert not old_png.exists()
    assert fresh_png.exists()
    assert other_png.exists()
    assert other_txt.exists()
    assert (subdir / "chart_viejo.png").exists()


def test_prune_charts_keeps_png_just_under_the_limit(tmp_path):
    """El límite es inclusivo: a las 3 h exactas ya se borra."""
    now = 1_796_000_000.0
    exactly = tmp_path / "chart_A_otc_1.png"
    just_under = tmp_path / "chart_B_otc_2.png"
    _touch_png(exactly, now - 3 * 3600)
    _touch_png(just_under, now - 3 * 3600 + 1)

    assert chart.prune_charts(tmp_path, max_age_seconds=3 * 3600, now=now) == 1
    assert not exactly.exists()
    assert just_under.exists()


def test_prune_charts_on_missing_directory_returns_zero(tmp_path):
    assert chart.prune_charts(tmp_path / "no_existe", now=1_796_000_000.0) == 0
