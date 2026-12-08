"""Tests de la API FastAPI (sin arrancar el motor ni el navegador)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from engine import risk as risk_mod
from engine.config import DEFAULTS


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    import copy

    for env in [k for k in __import__("os").environ if k.startswith("QB_")]:
        monkeypatch.delenv(env, raising=False)
    path = tmp_path / "config.yaml"
    path.write_text(
        "broker:\n"
        '  email: "secreto@test.local"\n'
        '  password: "no-debe-salir"\n'
        "risk:\n"
        "  mode: paper\n"
        "app:\n"
        '  data_dir: "%s"\n'
        '  charts_dir: "%s"\n'
        "  autostart_engine: false\n" % (tmp_path / "data", tmp_path / "charts"),
        encoding="utf-8",
    )
    from engine.config import load_config

    return load_config(path)


@pytest.fixture()
def client(cfg):
    app = create_app(cfg=cfg, autostart=False)
    with TestClient(app) as test_client:
        yield test_client


def test_health(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["mode"] == "paper"
    assert body["engine_running"] is False
    assert body["credentials_configured"] is True
    assert "no-debe-salir" not in json.dumps(body)
    assert "secreto@test.local" not in json.dumps(body)


def test_status(client):
    response = client.get("/api/status")
    assert response.status_code == 200
    body = response.json()
    assert body["phase"] in {"idle", "stopped"}
    assert body["mode"] == "paper"
    assert body["real_armed"] is False
    assert body["engine"]["window"] == 15
    assert "risk" in body and "stats" in body


def test_signals_endpoint_empty(client):
    response = client.get("/api/signals")
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 0
    assert body["signals"] == []


def test_signals_endpoint_validates_limit(client):
    assert client.get("/api/signals?limit=0").status_code == 422
    assert client.get("/api/signals?limit=9999").status_code == 422


def test_signal_detail_404(client):
    assert client.get("/api/signals/424242").status_code == 404


def test_stats_and_events(client):
    assert client.get("/api/stats").json()["resolved"] == 0
    assert "events" in client.get("/api/events").json()


def test_ui_is_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "quotexbot" in response.text
    for static_file in ("/static/style.css", "/static/app.js", "/static/favicon.svg"):
        assert client.get(static_file).status_code == 200, static_file


def test_settings_do_not_leak_credentials(client):
    response = client.get("/api/settings")
    assert response.status_code == 200
    text = response.text
    assert "no-debe-salir" not in text
    assert "secreto@test.local" not in text
    body = response.json()
    assert body["broker"]["has_credentials"] is True
    assert "password" not in body["broker"]


def test_put_settings_changes_values(client):
    response = client.put(
        "/api/settings",
        json={"engine": {"min_base": 70.0, "max_assets": 5}, "risk": {"entry_amount": 2.5}},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["settings"]["engine"]["min_base"] == 70.0
    assert body["settings"]["risk"]["entry_amount"] == 2.5
    status = client.get("/api/status").json()
    assert status["engine"]["min_base"] == 70.0


def test_put_settings_ignores_forbidden_keys(client):
    response = client.put("/api/settings", json={"risk": {"mode": "real"}, "engine": {"password": "x"}})
    assert response.status_code == 200
    assert client.get("/api/status").json()["mode"] == "paper"


def test_mode_real_blocked_without_flag(client):
    response = client.post("/api/mode", json={"mode": "real", "confirm": "ENTIENDO EL RIESGO"})
    assert response.status_code == 409
    assert "allow_real" in response.json()["detail"]


def test_mode_real_requires_confirmation_token(client, cfg):
    cfg.data["risk"]["allow_real"] = True
    bad = client.post("/api/mode", json={"mode": "real", "confirm": "si"})
    assert bad.status_code == 400
    assert "ENTIENDO EL RIESGO" in bad.json()["detail"]

    ok = client.post("/api/mode", json={"mode": "real", "confirm": "ENTIENDO EL RIESGO"})
    assert ok.status_code == 200
    body = ok.json()
    assert body["mode"] == "real"
    assert body["armed"] is True
    # Aun armado, la ejecución real sigue bloqueada (no hay adaptador de órdenes).
    allowed, reason = risk_mod.can_trade_real(cfg)
    assert allowed is False
    assert reason == "ejecucion_real_no_implementada"
    status = client.get("/api/status").json()
    assert status["real_armed"] is True
    assert status["real_allowed"] is False


def test_back_to_paper_disarms(client, cfg):
    cfg.data["risk"]["allow_real"] = True
    client.post("/api/mode", json={"mode": "real", "confirm": "ENTIENDO EL RIESGO"})
    response = client.post("/api/mode", json={"mode": "paper"})
    assert response.status_code == 200
    assert response.json()["armed"] is False
    assert cfg.real_mode_armed is False


def test_mode_invalid(client):
    assert client.post("/api/mode", json={"mode": "yolo"}).status_code == 400


def test_chart_endpoint_serves_png(client, cfg, tmp_path):
    from PIL import Image

    cfg.charts_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.charts_dir / "chart_TEST_otc_123.png"
    Image.new("RGB", (10, 10), (0, 0, 0)).save(path)
    response = client.get("/api/charts/chart_TEST_otc_123.png")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"


def test_chart_endpoint_missing(client):
    assert client.get("/api/charts/nope.png").status_code == 404


@pytest.mark.parametrize("name", ["..%2Fconfig.yaml", "..", ".env", "a/b.png"])
def test_chart_endpoint_blocks_traversal(client, name):
    response = client.get(f"/api/charts/{name}")
    assert response.status_code in (400, 404)


def test_websocket_sends_status(client):
    with client.websocket_connect("/ws") as websocket:
        payload = json.loads(websocket.receive_text())
        assert payload["type"] == "status"
        assert payload["data"]["mode"] == "paper"
        websocket.send_text(json.dumps({"type": "ping"}))
        pong = json.loads(websocket.receive_text())
        assert pong["type"] == "pong"


def test_engine_stop_when_not_running(client):
    response = client.post("/api/engine/stop")
    assert response.status_code == 200
    assert response.json()["stopped"] is False
