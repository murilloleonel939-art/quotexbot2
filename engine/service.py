"""Servicio del motor: hilo de barrido continuo + estado para la UI.

Estados de fase (los mismos del original, `ARQUITECTURA_REVERSO.md` §7):

    idle → searching → analyzing → confirming → result → idle

y `waiting` mientras hay una operación pendiente: no se emite otra hasta que se
resuelva (la G1 incluida).

El hilo es independiente de FastAPI; cuando algo falla se registra y se
reintenta con espera creciente, nunca se cae el proceso.
"""

from __future__ import annotations

import queue
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from engine import risk as risk_mod
from engine import chart as chart_mod
from engine.bridge_client import BridgeError
from engine.scanner import Scanner
from engine.supervisor import BridgeSupervisor, kill_chromium_processes

# Cada cuánto se repasa `charts/` en busca de PNG caducados (3 h de vida).
PRUNE_INTERVAL = 600.0
CHART_MAX_AGE = 3 * 3600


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
        if self.supervisor is not None and getattr(self.supervisor, "cancelled", False):
            # Parada pedida: no abrir login ni reintentos largos por una petición.
            raise BridgeError("cancelado")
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

    def probe_chart(self, asset: str, period: int = 60) -> dict | None:
        """Lectura de chart que NO reconecta ni relanza login; `None` si falla.

        La usa el filtro de "OTC con su par real abierto": es una comprobación
        auxiliar. Con el `chart()` normal, un fallo del enlace dispara
        `restart_with_login()` (minutos) y dejaría el barrido sin datos por una
        sonda que sólo sirve para descartar un candidato. Aquí se usa el cliente
        actual tal cual: sin cliente, desconectado o con error → `None`. Nunca
        lanza, para que el escáner no se caiga por una sonda.
        """
        try:
            if self.supervisor is not None and getattr(self.supervisor, "cancelled", False):
                return None
            client = self.supervisor.client if self.supervisor is not None else None
            if client is None or not getattr(client, "connected", False):
                return None
            payload = client.chart(asset, period=period)
            return payload if isinstance(payload, dict) else None
        except Exception:  # noqa: BLE001 - sonda auxiliar: nunca tumba el ciclo
            return None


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
    # Motivo por el que el último `start()` no arrancó (para que la UI lo diga
    # en vez de fingir éxito cuando responde `started: false`).
    start_reason: str = ""
    _thread: threading.Thread | None = None
    _stop: threading.Event = field(default_factory=threading.Event)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    # Última purga de `charts/`: se hace al arrancar y luego cada PRUNE_INTERVAL.
    _last_prune: float = 0.0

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
            # `asset_skipped` no entra aquí: lo registra el escáner una sola vez
            # (si se registrara también aquí quedaría duplicado en `events`) y
            # no es un error, así que no debe pisar `last_error`.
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
            self.scanner = Scanner(
                self.cfg,
                self.store,
                market,
                on_event=self._on_event,
                # El barrido se corta en cuanto se pide parar.
                should_stop=lambda: self._stop.is_set(),
                # Sonda sin login: el filtro de OTC con su par real abierto no
                # debe reconectar ni relanzar Chromium por un candidato.
                market_probe=market.probe_chart,
            )

    def start(self) -> bool:
        if self.running:
            # Si el hilo está en proceso de parada (Detener pulsado hace poco),
            # se espera a que termine en vez de negarse a arrancar: era el caso
            # "le doy a Arrancar y sigue detenido".
            if self._stop.is_set():
                self.phase = "stopping"
                self._join_previous(timeout=25.0)
            if self.running:
                self.start_reason = (
                    "motor_deteniendose" if self._stop.is_set() else "motor_ya_en_marcha"
                )
                return False
        # Referencia a un hilo ya terminado: se limpia sin coste.
        self._join_previous(timeout=2.0)
        self.build()
        # `Event` NUEVO por ejecución: reutilizar el mismo permitía que un hilo
        # viejo viera el `clear()` del `start()` y siguiera trabajando.
        self._stop = threading.Event()
        self.start_reason = ""
        # Sin esto el panel mostraba "Motor detenido" con el motor ya activo,
        # porque `phase` se quedaba con el valor que puso `stop()`.
        self.phase = "idle"
        if self.supervisor is not None:
            # Un arranque nuevo no debe heredar la cancelación del anterior.
            self.supervisor.reset_cancel()
        self.started_at = time.time()
        self._thread = threading.Thread(
            target=self._loop, args=(self._stop,), name="engine", daemon=True
        )
        self._thread.start()
        return True

    def stop(self) -> bool:
        was_running = self.running or self._thread is not None
        self._stop.set()
        if self.supervisor is not None:
            # Corta login, reintentos y esperas en curso: sin esto el hilo podía
            # tardar minutos y el panel se quedaba en "Deteniendo…".
            self.supervisor.cancel()
        # Sin join, el hilo seguía vivo dentro de un `_sleep` y `running` mentía.
        self._join_previous()
        # Cerrar el bridge es obligatorio al detener: sin esto el login/stream
        # seguían corriendo y dejaban un Chromium vivo consumiendo CPU con el
        # motor parado (se acumulaban hasta que el OOM mataba el contenedor).
        self._stop_bridge()
        # Chromium del perfil que no cayera con el `killpg` del bridge.
        self._kill_profile_browsers()
        # Si el hilo sigue trabajando (p. ej. esperando al bridge), no se puede
        # decir "detenido": se informa "deteniendo" y el arranque esperará.
        self.phase = "stopping" if self.running else "stopped"
        return was_running

    def _stop_bridge(self) -> None:
        """Apaga stream/login del bridge **conservando Xvfb**.

        Se llama aunque el hilo del motor no haya muerto: el stream se mata
        igual. Xvfb se conserva porque matarlo dejaba el socket X11 huérfano y
        el arranque siguiente fallaba con «Missing X server»; sólo `shutdown()`
        lo apaga.
        """
        if self.supervisor is None:
            return
        try:
            self.supervisor.stop(keep_xvfb=True)
        except Exception as exc:  # noqa: BLE001 - un fallo aquí no deja stop a medias
            self.last_error = f"supervisor.stop: {type(exc).__name__}: {exc}"

    def _kill_profile_browsers(self) -> None:
        """Remata los Chromium del perfil que el `killpg` no alcance."""
        try:
            data_dir = getattr(self.cfg, "data_dir", None)
            if not data_dir:
                return
            kill_chromium_processes(Path(data_dir) / "profiles")
        except Exception:  # noqa: BLE001 - jamás romper la parada por el barrido
            pass

    def _join_previous(self, timeout: float = 15.0) -> None:
        """Espera a que el hilo anterior termine y limpia la referencia."""
        thread = self._thread
        if thread is None:
            return
        if thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=timeout)
        if not thread.is_alive():
            self._thread = None

    def shutdown(self) -> None:
        self.stop()
        if self.supervisor is not None:
            # Cierre definitivo: aquí sí se apaga Xvfb. `stop()` lo conserva
            # para que «Detener → Arrancar» no deje el display muerto.
            closer = getattr(self.supervisor, "shutdown", None)
            if callable(closer):
                closer()
            else:  # supervisores de prueba sin `shutdown()`
                self.supervisor.stop(keep_xvfb=False)

    # --- bucle ------------------------------------------------------------
    def _sleep(self, seconds: float, stop: threading.Event | None = None) -> None:
        (stop or self._stop).wait(max(0.0, seconds))

    def _wait_next_minute(self, stop: threading.Event | None = None) -> None:
        interval = float(self.cfg.engine.get("scan_interval", 60) or 60)
        target = (time.time() // interval + 1) * interval
        self._sleep(target - time.time(), stop)

    def _loop(self, stop: threading.Event) -> None:
        backoff = 5.0
        try:
            while not stop.is_set():
                try:
                    self.build()
                    assert self.scanner is not None
                    # Iteración viva: la espera creciente es sólo para errores.
                    backoff = 5.0
                    self._prune_charts()
                    self.phase = "searching"
                    self._on_event("phase", {"phase": "searching"})
                    resolved = self.scanner.resolve_pending()
                    # Repaso cada 5 ciclos: consultar al bróker cuesta una
                    # petición por señal y no hace falta repetirlo cada minuto.
                    self._cycles = getattr(self, "_cycles", 0) + 1
                    if self._cycles % 5 == 0:
                        reconciled = self.scanner.reconcile_recent(minutes=25)
                        if reconciled:
                            self._on_event("reconcile", {"changed": len(reconciled)})
                    # Con una operación pendiente no se emite otra: se espera a
                    # su resultado (la G1 incluida) antes de volver a barrer.
                    if self.store.pending_signals():
                        self.phase = "waiting"
                        self._on_event(
                            "phase", {"phase": "waiting", "reason": "operacion_pendiente"}
                        )
                        self._await_pending(stop)
                        continue
                    result = self.scanner.cycle()
                    if result.signal:
                        self.phase = "result"
                        self._on_event("phase", {"phase": "result"})
                        # Se espera al resultado (y a la G1) aquí: así deja de
                        # haber dos lógicas de espera y el ciclo no se pisa con
                        # una señal nueva mientras la anterior sigue abierta.
                        self._await_pending(stop)
                        continue
                    elif resolved:
                        self._on_event("phase", {"phase": "idle", "reason": "resuelto"})
                    self._wait_next_minute(stop)
                except Exception as exc:  # noqa: BLE001 - el motor nunca muere
                    if stop.is_set():
                        # La excepción suele ser el corte por parada: no es error.
                        break
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    self.store.log_event(
                        "engine_error",
                        {"error": self.last_error, "trace": traceback.format_exc()[-2000:]},
                    )
                    self._on_event("engine_error", {"error": self.last_error})
                    self.phase = "error"
                    self._sleep(backoff, stop)
                    backoff = min(120.0, backoff * 2)
        finally:
            # El hilo terminó: la fase deja de ser "stopping"/"searching".
            if stop.is_set():
                self.phase = "stopped"

    def _await_pending(self, stop: threading.Event | None = None, timeout: float = 1800.0) -> None:
        """Espera a que no quede ninguna operación pendiente.

        Se resuelve la pendiente y, si sigue abierta, se reintenta cada 2 s. Antes
        se esperaba sólo al último id emitido, así que la G1 (que es otra fila)
        podía tardar minutos en resolverse mientras el bucle ya barría de nuevo.
        """
        stop = stop or self._stop
        deadline = time.time() + timeout
        pending = self.store.pending_signals()
        if pending:
            # Primera espera: hasta que cierre la vela más próxima. Sondear el
            # bróker cada 2 s durante un minuto entero es gastar peticiones.
            period = float(self.cfg.engine.get("timeframe", 60) or 60)
            next_entry = min(float(p.get("entry_ts") or 0.0) for p in pending)
            target = next_entry + period + 1 - time.time()
            self._sleep(min(max(0.0, target), max(0.0, deadline - time.time())), stop)
        while not stop.is_set() and time.time() < deadline:
            if not self.store.pending_signals():
                return
            try:
                assert self.scanner is not None
                self.scanner.resolve_pending()
            except Exception as exc:  # noqa: BLE001 - se reintenta; el motor no cae
                self._on_event("resolve_error", {"error": str(exc)})
            if not self.store.pending_signals():
                return
            self._sleep(2.0, stop)

    def _prune_charts(self) -> None:
        """Purga los PNG caducados de `charts/` (sin purga llenaban el disco)."""
        now = time.time()
        if self._last_prune and now - self._last_prune < PRUNE_INTERVAL:
            return
        self._last_prune = now
        try:
            deleted = chart_mod.prune_charts(self.cfg.charts_dir, max_age_seconds=CHART_MAX_AGE)
        except Exception as exc:  # noqa: BLE001 - la limpieza no rompe el ciclo
            self.last_error = f"prune_charts: {type(exc).__name__}: {exc}"
            return
        if deleted > 0:
            self.store.log_event("charts_pruned", {"deleted": deleted})
            self._on_event("charts_pruned", {"deleted": deleted})

    # --- estado -----------------------------------------------------------
    def status(self) -> dict[str, Any]:
        today = self.store.day_signals(risk_mod.day_start())
        decision = risk_mod.evaluate(self.cfg, today)
        allowed, why = risk_mod.can_trade_real(self.cfg)
        last = self.store.last_signal()
        return {
            "phase": self.phase,
            "running": self.running,
            "start_reason": self.start_reason,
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
