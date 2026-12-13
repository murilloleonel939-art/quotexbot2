"""Tests de la construcción de velas (orden no-OHLC, ticks y merge)."""

from __future__ import annotations

import pytest

from engine import candles as mod


def test_candle_order_is_open_close_high_low_not_ohlc():
    """La fila del servidor es [from, open, close, high, low, vol, to]."""
    row = [1796755500, 53.1015, 53.102, 53.1025, 53.1010, 7, 1796755505.258]
    candle = mod.parse_server_candle(row)
    assert candle["from"] == 1796755500
    assert candle["open"] == 53.1015
    assert candle["close"] == 53.102
    assert candle["high"] == 53.1025
    assert candle["low"] == 53.1010
    assert candle["volume"] == 7
    assert candle["to"] == 1796755505.258


@pytest.mark.parametrize(
    "row",
    [[], [1, 2, 3], None, "nope", [1, "x", 2, 3, 4, 5, 6]],
)
def test_invalid_candle_rows_raise(row):
    with pytest.raises(mod.CandleError):
        mod.parse_server_candle(row)


def test_swapped_high_low_is_normalised():
    row = [60, 1.0, 1.1, 0.9, 1.2, 1, 119]  # high < low
    candle = mod.parse_server_candle(row)
    assert candle["high"] == 1.2
    assert candle["low"] == 0.9


def test_parse_server_candles_sorts_and_dedups():
    rows = [
        [180, 3, 4, 5, 2, 1, 239],
        [60, 1, 2, 3, 0.5, 1, 119],
        [120, 2, 3, 4, 1, 1, 179],
        [120, 2, 9, 9, 1, 1, 179],  # duplicado: se conserva el primero
    ]
    parsed = mod.parse_server_candles(rows)
    assert [c["from"] for c in parsed] == [60, 120, 180]
    assert parsed[1]["close"] == 3


def test_rebuild_from_ticks_groups_by_minute():
    history = [
        [60.1, 10.0, 1],
        [60.9, 10.6, 1],
        [75.0, 9.8, 0],
        [119.9, 10.2, 0],
        [120.5, 10.4, 1],
    ]
    built = mod.rebuild_from_ticks(history)
    assert sorted(built) == [60, 120]
    first = built[60]
    assert first["open"] == 10.0
    assert first["close"] == 10.2
    assert first["high"] == 10.6
    assert first["low"] == 9.8
    assert first["volume"] == 4
    assert built[120]["open"] == 10.4


def test_rebuild_from_ticks_accepts_asset_prefixed_ticks():
    history = [["USDEGP_otc", 60.2, 5.0, 0], ["USDEGP_otc", 61.0, 6.0, 1]]
    built = mod.rebuild_from_ticks(history)
    assert built[60]["open"] == 5.0
    assert built[60]["close"] == 6.0


def test_rebuild_from_ticks_accepts_two_element_live_ticks():
    """El buffer en vivo del bridge entrega `[ts, price]`; antes se descartaba."""
    history = [[60.1, 10.0], [61.0, 10.6], [119.9, 10.2], [120.5, 9.8]]
    built = mod.rebuild_from_ticks(history)
    assert sorted(built) == [60, 120]
    assert built[60]["open"] == 10.0
    assert built[60]["close"] == 10.2
    assert built[60]["volume"] == 3
    assert built[120]["open"] == 9.8


@pytest.mark.parametrize(
    "tick,expected",
    [
        ([60.5, 1.23], 60.5),                        # [ts, price] (bridge)
        ([60.5, 1.23, 1], 60.5),                     # [ts, price, dir]
        (["USDEGP_otc", 60.5, 1.23, 0], 60.5),       # [asset, ts, price, dir]
        ([], None),
        ([1], None),
        ("x", None),
        (None, None),
        (["basura", "no_num", 1.0, 0], None),        # tick corrupto: no revienta
    ],
)
def test_tick_time_accepts_every_format(tick, expected):
    assert mod.tick_time(tick) == expected


def test_rebuild_from_ticks_ignores_garbage():
    built = mod.rebuild_from_ticks([[1], "x", None, [60.0, 1.0, 1]])
    assert list(built) == [60]


def test_build_window_overwrites_server_with_ticks():
    server = [
        {"from": 60, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 1, "to": 119},
        {"from": 120, "open": 1.5, "high": 2.5, "low": 1.0, "close": 2.0, "volume": 1, "to": 179},
    ]
    ticks = {120: {"from": 120, "open": 9.0, "high": 9.9, "low": 8.8, "close": 9.5, "volume": 3, "to": 175}}
    window = mod.build_window(server, ticks, window=2)
    # La vela 120 (en formación) viene de los ticks, no del servidor.
    assert window.forming["open"] == 9.0
    assert [c["from"] for c in window.closed] == [60]
    assert window.rebuilt_minutes == 1


def test_build_window_slices_last_n_closed():
    server = [
        {"from": i * 60, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0, "volume": 1, "to": i * 60 + 59}
        for i in range(1, 21)
    ]
    ticks = {20 * 60: {"from": 20 * 60, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0, "volume": 1, "to": 20 * 60 + 5}}
    window = mod.build_window(server, ticks, window=15)
    assert len(window.closed) == 15
    assert window.complete is True
    assert window.closed[-1]["from"] == 19 * 60
    assert window.forming["from"] == 20 * 60


def test_build_window_without_ticks_uses_server_last():
    server = [
        {"from": 60, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0, "volume": 1, "to": 119},
        {"from": 120, "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.0, "volume": 1, "to": 179},
    ]
    window = mod.build_window(server, {}, window=15)
    assert window.forming["from"] == 120
    assert [c["from"] for c in window.closed] == [60]


def test_build_window_empty():
    window = mod.build_window([], {}, window=15)
    assert window.closed == []
    assert window.forming is None
    assert window.complete is False
    assert window.last_close is None


def test_window_from_real_payload(chart_payload):
    """Recorte real de una captura en vivo de Quotex (qx/ws2.jsonl)."""
    window = mod.window_from_payload(chart_payload)
    assert window.complete
    assert len(window.closed) == 15
    assert window.forming is not None
    assert window.rebuilt_minutes >= 5
    # La vela en formación es la del último minuto con ticks.
    ticks = mod.rebuild_from_ticks(chart_payload["history"])
    assert window.forming["from"] == max(ticks)
    for candle in window.closed + [window.forming]:
        assert candle["low"] <= min(candle["open"], candle["close"])
        assert candle["high"] >= max(candle["open"], candle["close"])
    # Los minutos cubiertos por ticks vienen de los ticks (volumen = nº de ticks).
    tick_minutes = {c["from"] for c in window.closed} & set(ticks)
    assert tick_minutes, "el recorte debía incluir minutos reconstruidos por ticks"
    for from_ in tick_minutes:
        rebuilt = ticks[from_]
        matched = next(c for c in window.closed if c["from"] == from_)
        assert matched["close"] == pytest.approx(rebuilt["close"])


def test_window_from_real_payload_is_monotonic(chart_payload):
    window = mod.window_from_payload(chart_payload)
    stamps = [c["from"] for c in window.closed]
    assert stamps == sorted(stamps)
    assert all(b - a == 60 for a, b in zip(stamps, stamps[1:]))


@pytest.mark.parametrize("payload", [{}, {"candles": [], "history": []}])
def test_window_from_empty_payload(payload):
    assert mod.window_from_payload(payload).closed == []


def test_window_from_invalid_payload():
    with pytest.raises(mod.CandleError):
        mod.window_from_payload("nope")


def test_next_entry_ts_gives_a_full_minute_of_notice():
    """La señal se emite para la vela siguiente, con antelación para operar."""
    forming = 1_700_000_040
    entry, label = mod.next_entry_ts(forming, now=1_700_000_050)
    assert entry == forming + 60          # vela siguiente
    assert entry - 1_700_000_050 >= 50    # margen real para abrir
    assert label == "22:15"               # 1700000100 UTC


def test_next_entry_ts_skips_to_next_round_when_late():
    """Si el cálculo se retrasó, no se emite una señal sin tiempo de reacción."""
    forming = 1_700_000_040
    entry, _ = mod.next_entry_ts(forming, now=forming + 62)  # la siguiente ya empezó
    assert entry == forming + 120
    assert entry - (forming + 62) >= 5


def test_next_entry_ts_without_forming_candle():
    entry, _ = mod.next_entry_ts(None, now=1_700_000_050)
    assert entry == 1_700_000_100


def test_history_series_is_sorted_and_includes_forming(chart_payload):
    window = mod.window_from_payload(chart_payload)
    series = mod.history_series(window, mod.parse_server_candles(chart_payload["candles"]))
    stamps = [c["from"] for c in series]
    assert stamps == sorted(stamps)
    assert window.forming["from"] in stamps
    assert len(series) > len(window.closed)


def test_next_entry_ts_no_cuelga_con_forming_invalido():
    """Un `forming_from` absurdo no debe recorrer millones de minutos."""
    import time as _t
    entry, _ = mod.next_entry_ts(0, now=_t.time())
    assert entry > _t.time()
    assert entry - _t.time() <= 66
