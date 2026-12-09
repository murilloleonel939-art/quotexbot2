"""Cliente del bridge local (Node) que habla con Quotex.

El bridge abre el WebSocket de Quotex **dentro** de una página ya validada por
Cloudflare y expone un WS local (`ws://127.0.0.1:<puerto>`) con un protocolo
JSON de línea de comandos:

    → {"id": 1, "cmd": "chart", "asset": "USDEGP_otc", "period": 60}
    ← {"id": 1, "event": "chart", "asset": "...", "payload": {"candles":[...], "history":[...]}}
    ← {"id": 1, "event": "error", "code": "timeout", "message": "..."}

Comandos disponibles: `chart`, `instruments`, `status`, `subscribe`, `ping`.
"""

from __future__ import annotations

import itertools
import json
import threading
import time
from typing import Any, Callable

from websockets.sync.client import connect as ws_connect


class BridgeError(RuntimeError):
    pass


class BridgeTimeout(BridgeError):
    pass


class BridgeClient:
    def __init__(
        self,
        port: int = 8899,
        host: str = "127.0.0.1",
        default_timeout: float = 20.0,
        logger: Callable[[str], None] | None = None,
    ):
        self.url = f"ws://{host}:{port}"
        self.default_timeout = default_timeout
        self._ws = None
        self._ids = itertools.count(1)
        self._events: list[dict] = []
        self._log = logger or (lambda msg: None)
        # El socket es único y `recv` no admite dos lectores a la vez. La API
        # (auditoría, recálculo) y el bucle del motor pueden pedir a la vez, así
        # que se serializa: sin esto, una consulta externa rompe un ciclo con
        # "cannot call recv while another thread is already running recv".
        self._lock = threading.Lock()

    # --- ciclo de vida ----------------------------------------------------
    @property
    def connected(self) -> bool:
        return self._ws is not None

    def connect(self, retries: int = 20, delay: float = 0.5) -> "BridgeClient":
        last_error: Exception | None = None
        for attempt in range(max(1, retries)):
            try:
                # `legacy=True`: se usa fuera de un `with` (conexión persistente
                # durante todo el ciclo del motor).
                # `ping_interval=None`: el keepalive automático cortaba la
                # conexión con "1011 keepalive ping timeout" cuando el bridge
                # estaba ocupado y tardaba >20 s en contestar. La salud se
                # comprueba con `ping()` antes de cada uso.
                self._ws = ws_connect(
                    self.url,
                    open_timeout=10,
                    max_size=64 * 1024 * 1024,
                    legacy=True,
                    ping_interval=None,
                )
                self._log(f"bridge: conectado a {self.url}")
                return self
            except Exception as exc:  # noqa: BLE001 - reintento a propósito
                last_error = exc
                if attempt < retries - 1:
                    time.sleep(delay)
        raise BridgeError(f"no se pudo conectar al bridge {self.url}: {last_error}")

    def close(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:  # noqa: BLE001
                pass
        self._ws = None

    def __enter__(self) -> "BridgeClient":
        if not self.connected:
            self.connect(retries=2, delay=0.2)
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # --- mensajería -------------------------------------------------------
    def _send(self, payload: dict) -> None:
        if self._ws is None:
            raise BridgeError("bridge no conectado")
        self._ws.send(json.dumps(payload))

    def _recv(self, timeout: float) -> dict:
        if self._ws is None:
            raise BridgeError("bridge no conectado")
        raw = self._ws.recv(timeout=timeout)
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise BridgeError(f"mensaje de bridge inválido: {raw[:120]!r}") from exc

    def request(self, cmd: str, timeout: float | None = None, **fields: Any) -> dict:
        """Envía un comando y espera la respuesta con el mismo `id`.

        Serializado con un lock: el socket del bridge sólo admite un lector.
        """
        with self._lock:
            return self._request_locked(cmd, timeout, **fields)

    def _request_locked(self, cmd: str, timeout: float | None = None, **fields: Any) -> dict:
        timeout = self.default_timeout if timeout is None else timeout
        req_id = next(self._ids)
        payload = {"id": req_id, "cmd": cmd, **fields}
        self._send(payload)
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise BridgeTimeout(f"timeout esperando '{cmd}' ({timeout:.0f}s)")
            try:
                message = self._recv(timeout=remaining)
            except TimeoutError as exc:
                raise BridgeTimeout(f"timeout esperando '{cmd}' ({timeout:.0f}s)") from exc
            if message.get("id") == req_id:
                if message.get("event") == "error":
                    raise BridgeError(f"{message.get('code')}: {message.get('message')}")
                return message
            # Eventos no solicitados (auth, instruments push, reconnects...)
            self._events.append(message)

    # --- comandos de alto nivel ------------------------------------------
    def status(self) -> dict:
        return self.request("status", timeout=10)

    def ticks(self, asset: str, timeout: float = 10) -> list:
        """Ticks en vivo del activo (buffer del bridge, ~1 s de retraso)."""
        message = self.request("ticks", asset=asset, timeout=timeout)
        return message.get("ticks") or []

    def instruments(self, timeout: float = 30) -> list:
        message = self.request("instruments", timeout=timeout)
        data = message.get("instruments") or message.get("data") or []
        return data if isinstance(data, list) else []

    def chart(self, asset: str, period: int = 60, timeout: float = 20) -> dict:
        message = self.request("chart", asset=asset, period=period, timeout=timeout)
        payload = message.get("payload")
        if not isinstance(payload, dict):
            raise BridgeError(f"respuesta de chart sin payload para {asset}")
        return payload

    def drain_events(self) -> list[dict]:
        events, self._events = self._events, []
        return events

    def ping(self) -> bool:
        try:
            self.request("ping", timeout=5)
            return True
        except BridgeError:
            return False
