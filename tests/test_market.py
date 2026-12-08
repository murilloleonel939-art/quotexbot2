"""Tests del universo de activos (parseo de `instruments/list` y filtros)."""

from __future__ import annotations

from engine import market

ROW = [351, "USDPHP_otc", "USD/PHP (OTC)", "currency", 3, 77, 60, 30, 3, 1, 0, 350, [], 1796774400]
NON_OTC = [100, "EURUSD", "EUR/USD", "currency", 2, 85, 60, 30, 3, 1, 0, 99, [], 1796774400]
CRYPTO = [368, "ATOUSD_otc", "Cosmos (OTC)", "cryptocurrency", 4, 71, 60, 30, 3, 1, 0, 0, [], 1796774400]


def test_parse_instrument_positions():
    inst = market.parse_instrument(ROW)
    assert inst is not None
    assert inst.id == 351
    assert inst.symbol == "USDPHP_otc"
    assert inst.display == "USD/PHP (OTC)"
    assert inst.klass == "currency"
    assert inst.payout == 77
    assert inst.is_otc is True


def test_parse_instrument_rejects_garbage():
    assert market.parse_instrument([]) is None
    assert market.parse_instrument([1, 2, 3]) is None
    assert market.parse_instrument([1, "", "", "", 0, 0]) is None
    assert market.parse_instrument("nope") is None


def test_parse_instrument_tolerates_bad_numbers():
    inst = market.parse_instrument([1, "X_otc", "X", "crypto", None, "abc"])
    assert inst is not None
    assert inst.payout == 0.0


def test_parse_instruments_skips_invalid_rows():
    rows = [ROW, NON_OTC, None, ["x"], CRYPTO]
    parsed = market.parse_instruments(rows)
    assert [i.symbol for i in parsed] == ["USDPHP_otc", "EURUSD", "ATOUSD_otc"]


def test_select_assets_filters_otc_and_orders_by_payout():
    rows = [ROW, NON_OTC, CRYPTO]
    selected = market.select_assets(market.parse_instruments(rows), max_assets=10)
    assert [i.symbol for i in selected] == ["USDPHP_otc", "ATOUSD_otc"]


def test_select_assets_respects_min_payout():
    selected = market.select_assets(market.parse_instruments([ROW, CRYPTO]), min_payout=75)
    assert [i.symbol for i in selected] == ["USDPHP_otc"]


def test_select_assets_respects_max_assets():
    rows = [ROW, CRYPTO]
    assert len(market.select_assets(market.parse_instruments(rows), max_assets=1)) == 1
    assert len(market.select_assets(market.parse_instruments(rows), max_assets=0)) == 2


def test_select_assets_respects_exclusions_and_classes():
    rows = [ROW, CRYPTO]
    assert [i.symbol for i in market.select_assets(market.parse_instruments(rows), excluded=["USDPHP_OTC"])] == ["ATOUSD_otc"]
    assert [i.symbol for i in market.select_assets(market.parse_instruments(rows), classes=["cryptocurrency"])] == ["ATOUSD_otc"]


def test_select_assets_can_include_non_otc():
    rows = [ROW, NON_OTC]
    selected = market.select_assets(market.parse_instruments(rows), otc_only=False)
    assert len(selected) == 2
