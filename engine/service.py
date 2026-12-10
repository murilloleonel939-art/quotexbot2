"""Servicio del motor: hilo de barrido continuo + estado para la UI.

Estados de fase (los mismos del original, `ARQUITECTURA_REVERSO.md` §7):

    idle → searching → analyzing → confirming → result → idle

El hilo es independiente de FastAPI; cuando algo falla se registra y se
reintenta con espera creciente, nunca se cae el proceso.
"""

from __future__ import annotations

import queue
import threading
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

from engine import risk as risk_mod
from engine.bridge_client import BridgeError
from engine.scanner import Scanner
from engine.supervisor import BridgeSupervisor


class EventBus:
    """Cola thread-safe de eventos; la API los reenvía al navegador."""

    def __init__(self, maxsize: int = 2000):
        self._queue: queue.Queue[dict] = queue.Queue(maxsize=maxsize)

    def publish(self, kind: str, data: dict | None = None) -> None:
        event = {"type": kind, "ts": time.time(), "data": data or {}}
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(event)
            except queue.Empty:
                pass

    def drain(self, limit: int = 200) -> list[dict]:
        out: list[dict] = []
        while len(out) < limit:
            try:
                out.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return out


class BrokerMarket:
    """Adaptador de datos: bridge Node + reintento con login si el SSID caduca."""

    def __init__(self, supervisor: BridgeSupervisor, on_event: Callable[[str, dict], None]):
        self.supervisor = supervisor
        self._on_event = on_event

    def _client(self):
        client = self.supervisor.client
        if client is None:
            return self.supervisor.ensure()
        # Enlace sano: mismo cliente (con un ping corto, porque un bridge muerto
        # deja el socket local "conectado" hasta que se intenta escribir).
        if client.connected and client.ping():
            return client
        # Enlace caído o sin respuesta. Reconectar el socket local cuesta ~1 s y
        # NO implica relanzar Chromium ni hacer login: eso tardaba minutos y
        # dejaba el motor sin datos (era el bucle "se cae y no vuelve").
        self._on_event("bridge_error", {"error": "enlace local caído: reconectando"})
        try:
            return client.reconnect()
        except Exception as exc:  # noqa: BLE001
            self._on_event("bridge_error", {"error": f"reconexión local falló: {exc}"})
        # El proceso del bridge sí está muerto: se relanza el STREAM con el
        # SSID guardado, sin login.
        self._on_event("bridge_error", {"error": "relanzando stream (sin login)"})
        return self.supervisor.restart_stream()

    def instruments(self) -> list:
        try:
            return self._client().instruments()
        except BridgeError as exc:
            self._on_event("bridge_error", {"error": str(exc)})
            return self.supervisor.restart_with_login().instruments()

    def chart(self, asset: str, period: int = 60) -> dict:
        try:
            return self._client().chart(asset, period=period)
        except BridgeError as exc:
            self._on_event("bridge_error", {"error": str(exc), "asset": asset})
            return self.supervisor.restart_with_login().chart(asset, period=period)

    def ticks(self, asset: str) -> list:
        """Ticks en vivo del activo (buffer del bridge, ~1 s de retraso)."""
        try:
            return self._client().ticks(asset)
        except BridgeError as exc:
            self._on_event("bridge_error", {"error": str(exc), "asset": asset})
            return []


@dataclass
class EngineService:
    cfg: Any
    store: Any
    bus: EventBus = field(default_factory=EventBus)
    supervisor: BridgeSupervisor | None = None
    scanner: Scanner | None = None
    phase: str = "idle"
    current_asset: str | None = None
    progress: dict[str, int] = field(default_factory=lambda: {"current": 0, "total": 0})
    bridge_phase: str = "off"
    last_error: str | None = None
    started_at: float | None = None
    _thread: threading.Thread | None = None
    _stop: threading.Event = field(default_factory=threading.Event)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # --- eventos ----------------------------------------------------------
    def _on_event(self, kind: str, data: dict) -> None:
        if kind == "phase":
            self.phase = str(data.get("phase") or self.phase)
        elif kind == "progress":
            self.current_asset = data.get("asset")
            self.progress = {"current": int(data.get("current", 0)), "total": int(data.get("total", 0))}
        elif kind == "bridge_phase":
            self.bridge_phase = str(data.get("phase") or self.bridge_phase)
        elif kind in {"asset_error", "resolve_error", "bridge_error", "chart_error"}:
            self.last_error = str(data.get("error") or "")
            self.store.log_event(kind, data)
        self.bus.publish(kind, data if isinstance(data, dict) else {"value": data})

    # --- ciclo de vida ----------------------------------------------------
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def build(self) -> None:
        if self.supervisor is None:
            self.supervisor = BridgeSupervisor(self.cfg, self.store, on_event=self._on_event)
        if self.scanner is None:
            market = BrokerMarket(self.supervisor, self._on_event)
            self.scanner = Scanner(self.cfg, self.store, market, on_event=self._on_event)

    def start(self) -> bool:
        if self.running:
            return False
        self.build()
        self._stop.clear()
        self.started_at = time.time()
        self._thread = threading.Thread(target=self._loop, name="engine", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> bool:
        if not self.running:
            return False
        self._stop.set()
        self.phase = "stopped"
        return True

    def shutdown(self) -> None:
        self.stop()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None
        if self.supervisor is not None:
            self.supervisor.stop()

    # --- bucle ------------------------------------------------------------
    def _sleep(self, seconds: float) -> None:
        self._stop.wait(max(0.0, seconds))

    def _wait_next_minute(self) -> None:
        interval = float(self.cfg.engine.get("scan_interval", 60) or 60)
        target = (time.time() // interval + 1) * interval
        self._sleep(target - time.time())

    def _loop(self) -> None:
        backoff = 5.0
        while not self._stop.is_set():
            try:
                self.build()
                assert self.scanner is not None
                self.phase = "searching"
                self._on_event("phase", {"phase": "searching"})
                resolved = self.scanner.resolve_pending()
                # Repaso de las recién resueltas: el servidor puede consolidar
                # el cierre de una vela minutos después de publicarla.
                # Repaso cada 5 ciclos: consultar el bróker cuesta una petición
                # por señal y no hace falta repetirlo cada minuto.
                self._cycles = getattr(self, "_cycles", 0) + 1
                if self._cycles % 5 == 0:
                    reconciled = self.scanner.reconcile_recent(minutes=25)
                    if reconciled:
                        self._on_event("reconcile", {"changed": len(reconciled)})
                result = self.scanner.cycle()
                if result.signal:
                    self.phase = "result"
                    self._on_event("phase", {"phase": "result"})
                    self._await_resolution(int(result.signal["id"]), result.signal.get("entry_ts"))
                elif resolved:
                    self._on_event("phase", {"phase": "idle", "reason": "resuelto"})
                backoff = 5.0
                self._wait_next_minute()
            except Exception as exc:  # noqa: BLE001 - el motor nunca muere
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.store.log_event("engine_error", {"error": self.last_error, "trace": traceback.format_exc()[-2000:]})
                self._on_event("engine_error", {"error": self.last_error})
                self.phase = "error"
                self._sleep(backoff)
                backoff = min(120.0, backoff * 2)

    def _await_resolution(self, signal_id: int, entry_ts: Any, timeout: float = 240.0) -> None:
        deadline = time.time() + timeout
        self._sleep(max(0.0, (float(entry_ts) + 62) - time.time()) if entry_ts else 62)
        while time.time() < deadline and not self._stop.is_set():
            try:
                assert self.scanner is not None
                for updated in self.scanner.resolve_pending():
                    if int(updated["id"]) == signal_id:
                        return
                if (self.store.get_signal(signal_id) or {}).get("status") == "resolved":
                    return
            except Exception as exc:  # noqa: BLE001
                self._on_event("resolve_error", {"error": str(exc)})
            self._sleep(3)

    # --- estado -----------------------------------------------------------
    def status(self) -> dict[str, Any]:
        today = self.store.day_signals(risk_mod.day_start())
        decision = risk_mod.evaluate(self.cfg, today)
        allowed, why = risk_mod.can_trade_real(self.cfg)
        last = self.store.last_signal()
        return {
            "phase": self.phase,
            "running": self.running,
            "started_at": self.started_at,
            "asset": self.current_asset,
            "progress": self.progress,
            "bridge_phase": self.bridge_phase,
            "bridge_ready": bool(self.supervisor and self.supervisor.client and self.supervisor.client.connected),
            "last_error": self.last_error,
            "mode": self.cfg.mode,
            "real_armed": bool(self.cfg.real_mode_armed),
            "real_allowed": allowed,
            "real_blocked_reason": why,
            "risk": decision.as_dict(),
            "last_signal": last,
            "pending_count": len(self.store.pending_signals()),
            "stats": self.store.stats(),
            "engine": {
                "timeframe": self.cfg.engine.get("timeframe", 60),
                "window": self.cfg.engine.get("window", 15),
                "min_base": self.cfg.engine.get("min_base", 66.67),
                "adx_approx": True,
            },
            "ts": time.time(),
        }
