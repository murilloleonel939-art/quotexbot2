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
            if cmd == "ping":
                reply.update({"event": "pong", "ts": 1.0})
            elif cmd == "status":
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
        assert client.ping() is True


def test_closed_socket_is_not_connected(fake_bridge):
    """Un socket cerrado no debe contar como conexión viva."""
    client = BridgeClient(port=PORT)
    client.connect(retries=2, delay=0)
    assert client.connected
    # Cierre brusco sin pasar por close(): simula el corte real.
    client._ws.close()
    assert client.connected is False


def test_ping_never_raises_on_dead_socket(fake_bridge):
    """ping() devuelve False ante un socket muerto; nunca propaga al motor."""
    client = BridgeClient(port=PORT)
    client.connect(retries=2, delay=0)
    client._ws.close()
    assert client.ping() is False


def test_send_after_close_raises_bridge_error(fake_bridge):
    """ConnectionClosedError debe convertirse en BridgeError (capturable)."""
    client = BridgeClient(port=PORT)
    client.connect(retries=2, delay=0)
    client._ws.close()
    with pytest.raises(BridgeError):
        client.status()
    assert client.connected is False


def test_reconnect_reestablishes_without_supervisor(fake_bridge):
    """reconnect() recupera el enlace local sin relanzar Chromium ni login."""
    client = BridgeClient(port=PORT)
    client.connect(retries=2, delay=0)
    client._ws.close()
    assert client.connected is False
    client.reconnect(attempts=2, delay=0)
    assert client.connected is True
    assert client.ping() is True


def test_market_reconnects_locally_before_relaunching(fake_bridge):
    """Un corte del enlace local se resuelve reconectando, sin relanzar el stream.

    Era la causa del bucle "se cae y no vuelve": cada corte disparaba un login
    completo (minutos) en vez de reconectar el socket (~1 s).
    """
    from engine.service import BrokerMarket

    class FakeSupervisor:
        client = None
        restarts = 0

        def ensure(self):
            return "ensure"

        def restart_stream(self):
            FakeSupervisor.restarts += 1
            return "restart_stream"

        def restart_with_login(self):
            FakeSupervisor.restarts += 100
            return "restart_with_login"

    client = BridgeClient(port=PORT)
    client.connect(retries=2, delay=0)
    supervisor = FakeSupervisor()
    supervisor.client = client
    market = BrokerMarket(supervisor, lambda *a, **k: None)

    # Enlace sano: se usa el mismo cliente.
    assert market._client() is client

    # Se cae el enlace local: debe reconectar y NO relanzar nada.
    client._ws.close()
    got = market._client()
    assert got is client
    assert supervisor.restarts == 0
    assert client.connected is True


def test_probe_chart_no_relanza_login_ni_reconecta():
    """La sonda del filtro OTC jamás debe disparar login (tarda minutos)."""
    from engine.service import BrokerMarket

    class FakeClient:
        connected = True

        def __init__(self):
            self.chart_calls = []

        def chart(self, asset, period=60):
            self.chart_calls.append((asset, period))
            return {"asset": asset, "period": period, "candles": [], "history": []}

    class FakeSupervisor:
        cancelled = False

        def __init__(self, client):
            self.client = client

        def restart_with_login(self):
            raise AssertionError("probe_chart no debe relanzar login")

        def ensure(self):
            raise AssertionError("probe_chart no debe pedir cliente nuevo")

        def restart_stream(self):
            raise AssertionError("probe_chart no debe relanzar el stream")

    client = FakeClient()
    market = BrokerMarket(FakeSupervisor(client), lambda *a, **k: None)
    payload = market.probe_chart("EURUSD")
    assert payload["asset"] == "EURUSD"
    assert client.chart_calls == [("EURUSD", 60)]

    class DownClient:
        connected = False

        def chart(self, *a, **k):
            raise AssertionError("desconectado: no se pide nada")

    assert BrokerMarket(FakeSupervisor(DownClient()), lambda *a, **k: None).probe_chart("EURUSD") is None
    assert BrokerMarket(FakeSupervisor(None), lambda *a, **k: None).probe_chart("EURUSD") is None

    class BrokenClient:
        connected = True

        def chart(self, *a, **k):
            raise RuntimeError("socket roto")

    assert BrokerMarket(FakeSupervisor(BrokenClient()), lambda *a, **k: None).probe_chart("EURUSD") is None
