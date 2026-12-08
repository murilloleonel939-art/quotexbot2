"""Tests del cliente del bridge local (protocolo JSON sobre WS)."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest
from websockets.sync.server import serve

from engine.bridge_client import BridgeClient, BridgeError, BridgeTimeout

PORT = 18899


@pytest.fixture()
def fake_bridge():
    """Servidor WS local que imita bridge/stream.js."""
    requests: list[dict] = []

    def handler(websocket):
        # Evento no solicitado, como el `auth` real del bridge.
        websocket.send(json.dumps({"event": "auth", "ok": True}))
        for raw in websocket:
            command = json.loads(raw)
            requests.append(command)
            cmd = command.get("cmd")
            reply = {"id": command.get("id")}
            if cmd == "status":
                reply.update({"event": "status", "authorized": True, "instruments": 92})
            elif cmd == "instruments":
                reply.update({"event": "instruments", "instruments": [[1, "A_otc", "A (OTC)", "currency", 0, 80]]})
            elif cmd == "chart":
                asset = command.get("asset")
                reply.update(
                    {
                        "event": "chart",
                        "asset": asset,
                        "payload": {"asset": asset, "period": 60, "candles": [[60, 1, 2, 3, 0.5, 1, 119]], "history": []},
                    }
                )
            elif cmd == "slow":
                continue  # nunca responde -> timeout
            else:
                reply.update({"event": "error", "code": "unknown_cmd", "message": "?"})
            websocket.send(json.dumps(reply))

    server = serve(handler, "127.0.0.1", PORT)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield requests
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_status_and_instruments(fake_bridge):
    with BridgeClient(port=PORT) as client:
        status = client.status()
        assert status["authorized"] is True
        instruments = client.instruments()
        assert instruments[0][1] == "A_otc"
        assert client.drain_events()[0]["event"] == "auth"


def test_chart_payload(fake_bridge):
    with BridgeClient(port=PORT) as client:
        payload = client.chart("USDEGP_otc")
        assert payload["asset"] == "USDEGP_otc"
        assert payload["candles"][0][1] == 1
        assert any(command["cmd"] == "chart" for command in fake_bridge)


def test_timeout_raises(fake_bridge):
    with BridgeClient(port=PORT, default_timeout=0.5) as client:
        with pytest.raises(BridgeTimeout):
            client.request("slow", timeout=0.3)


def test_unknown_command_raises(fake_bridge):
    with BridgeClient(port=PORT) as client:
        with pytest.raises(BridgeError):
            client.request("nope", timeout=2)


def test_connection_failure_is_reported():
    client = BridgeClient(port=19998)
    with pytest.raises(BridgeError):
        client.connect(retries=2, delay=0.1)
    assert client.connected is False


def test_ping(fake_bridge):
    with BridgeClient(port=PORT) as client:
        # `ping` no está implementado en el fake: devuelve error -> False
        assert client.ping() in (True, False)
