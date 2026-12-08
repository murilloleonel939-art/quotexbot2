"""Tests de persistencia SQLite."""

from __future__ import annotations

import time

import pytest

from app.store import Store


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "test.db")


def _signal(**overrides) -> dict:
    data = {
        "created_at": time.time(),
        "asset": "USDEGP_otc",
        "display": "USD/EGP (OTC)",
        "direction": "CALL",
        "base": 73.33,
        "confirmacion": 78.33,
        "rsi": 83.01,
        "adx": 66.46,
        "adx_approx": True,
        "plus_di": 36.51,
        "minus_di": 5.44,
        "adx_ok": True,
        "rsi_ok": False,
        "entry_price": 0.5978,
        "entry_ts": 1796750760,
        "entry_time": "14:26",
        "chart_path": "chart_x.png",
        "level": 0,
        "amount": 1.0,
        "status": "pending",
        "mode": "paper",
        "reason": "payout=77",
        "notes": "",
    }
    data.update(overrides)
    return data


def test_add_and_get_signal(store):
    signal_id = store.add_signal(_signal())
    assert signal_id > 0
    row = store.get_signal(signal_id)
    assert row["asset"] == "USDEGP_otc"
    assert row["direction"] == "CALL"
    assert row["adx_ok"] == 1
    assert row["rsi_ok"] == 0
    assert row["adx_approx"] == 1
    assert row["amount"] == 1.0


def test_get_missing_signal_returns_none(store):
    assert store.get_signal(9999) is None


def test_list_signals_orders_by_recency(store):
    first = store.add_signal(_signal(created_at=1000.0))
    second = store.add_signal(_signal(created_at=2000.0, asset="EURUSD_otc"))
    rows = store.list_signals()
    assert [r["id"] for r in rows] == [second, first]
    assert store.list_signals(limit=1)[0]["id"] == second


def test_list_signals_clamps_limit(store):
    for i in range(3):
        store.add_signal(_signal(created_at=1000.0 + i))
    assert len(store.list_signals(limit=0)) == 1
    assert len(store.list_signals(limit=10_000)) == 3


def test_pending_and_resolve_flow(store):
    signal_id = store.add_signal(_signal(entry_ts=int(time.time()) - 120))
    assert len(store.pending_signals()) == 1
    store.resolve_signal(signal_id, "WIN", 0.6)
    assert store.pending_signals() == []
    row = store.get_signal(signal_id)
    assert row["status"] == "resolved"
    assert row["outcome"] == "WIN"
    assert row["exit_price"] == 0.6
    assert row["resolved_at"] is not None


def test_stats_groups_by_confirmation(store):
    for outcome, conf in [("WIN", 71.67), ("WIN", 71.67), ("LOSS", 71.67), ("WIN", 85.0), ("DOJI", 85.0)]:
        signal_id = store.add_signal(_signal(confirmacion=conf))
        store.resolve_signal(signal_id, outcome, 1.5)
    # Una pendiente no debe contar en las estadísticas.
    store.add_signal(_signal(confirmacion=91.67))

    stats = store.stats()
    assert stats["resolved"] == 5
    assert stats["win"] == 3
    assert stats["loss"] == 1
    assert stats["doji"] == 1
    assert stats["win_rate"] == 75.0
    assert [b["confirmacion"] for b in stats["by_confirmation"]] == [71.67, 85.0]
    assert stats["by_confirmation"][0]["win_rate"] == pytest.approx(66.67, abs=0.01)
    assert stats["by_confirmation"][1]["win_rate"] == 100.0  # el DOJI no entra al denominador


def test_stats_empty(store):
    stats = store.stats()
    assert stats["resolved"] == 0
    assert stats["win_rate"] is None
    assert stats["by_confirmation"] == []


def test_settings_roundtrip(store):
    assert store.get_setting("min_base", "def") == "def"
    store.set_setting("min_base", 66.67)
    store.set_setting("excluded", ["A_otc", "B_otc"])
    assert store.get_setting("min_base") == 66.67
    assert store.get_setting("excluded") == ["A_otc", "B_otc"]
    assert set(store.all_settings()) == {"min_base", "excluded"}
    store.set_setting("min_base", 70.0)
    assert store.get_setting("min_base") == 70.0


def test_ssid_roundtrip_and_overwrite(store):
    assert store.get_ssid() is None
    store.save_ssid("abc")
    assert store.get_ssid() == "abc"
    store.save_ssid("def")
    assert store.get_ssid() == "def"
    store.save_ssid("")
    assert store.get_ssid() == "def"


def test_events_are_capped(store):
    for i in range(5):
        store.log_event("test", {"i": i})
    events = store.recent_events(limit=3)
    assert len(events) == 3
    assert events[0]["kind"] == "test"
    store.log_event("test", {"i": 99}, limit=2)
    assert len(store.recent_events(limit=10)) <= 2


def test_last_signal(store):
    assert store.last_signal() is None
    store.add_signal(_signal(asset="A_otc", created_at=1.0))
    store.add_signal(_signal(asset="B_otc", created_at=2.0))
    assert store.last_signal()["asset"] == "B_otc"


def test_store_creates_parent_directory(tmp_path):
    nested = tmp_path / "a" / "b" / "db.sqlite"
    Store(nested)
    assert nested.exists()
