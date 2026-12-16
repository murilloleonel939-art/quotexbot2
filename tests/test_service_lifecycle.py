"""Ciclo de vida del motor: detener y volver a arrancar.

Regresión del síntoma real: pulsar «Detener motor» y enseguida «Arrancar motor»
no arrancaba nada, porque `stop()` no esperaba al hilo y `start()` se negaba a
crear otro mientras `running` seguía siendo True.
"""

from __future__ import annotations

import os
import threading
import time

from engine.service import EngineService


class FakeSupervisor:
    """Contrato mínimo del supervisor que usa el ciclo de vida del motor."""

    def __init__(self, fail_stop: bool = False) -> None:
        self.cancelled = False
        self.stop_calls: list[bool] = []
        self.fail_stop = fail_stop

    def cancel(self) -> None:
        self.cancelled = True

    def reset_cancel(self) -> None:
        self.cancelled = False

    def stop(self, keep_xvfb: bool = False) -> None:
        self.stop_calls.append(keep_xvfb)
        if self.fail_stop:
            raise RuntimeError("supervisor roto")


def make_service(fail_stop: bool = False) -> EngineService:
    """Servicio con bucle trivial y dependencias falsas (sin red ni Chromium)."""
    service = EngineService(cfg=object(), store=object())
    # `build()` sólo crea supervisor/scanner si están a None.
    service.supervisor = FakeSupervisor(fail_stop=fail_stop)
    service.scanner = object()
    # Bucle mínimo: duerme hasta que le pidan parar.
    service._loop = lambda stop: stop.wait(30)
    return service


def test_stop_espera_al_hilo_y_deja_de_estar_running():
    service = make_service()
    assert service.start() is True
    assert service.running is True

    assert service.stop() is True
    # Sin join, `running` seguía True y el siguiente start no arrancaba.
    assert service.running is False
    assert service._thread is None


def test_start_stop_start_arranca_de_nuevo():
    service = make_service()
    assert service.start() is True
    assert service.stop() is True
    assert service.start() is True
    assert service.running is True
    assert service.start_reason == ""
    service.stop()


def test_detener_arrancar_seguido_no_falla():
    """El caso que reportó el usuario, repetido varias veces."""
    service = make_service()
    for _ in range(5):
        assert service.start() is True
        assert service.stop() is True
        assert service.running is False


def test_start_dos_veces_no_duplica_hilo():
    service = make_service()
    assert service.start() is True
    primero = service._thread
    assert service.start() is False
    assert service.start_reason == "motor_ya_en_marcha"
    assert service._thread is primero
    service.stop()


def test_cada_arranque_usa_un_evento_nuevo():
    """Reutilizar el Event permitía que un hilo viejo viera el clear() del nuevo."""
    service = make_service()
    service.start()
    evento_1 = service._stop
    service.stop()
    service.start()
    evento_2 = service._stop
    assert evento_1 is not evento_2
    assert evento_2.is_set() is False
    assert evento_1.is_set() is True
    service.stop()


def test_stop_sin_motor_devuelve_false():
    service = make_service()
    assert service.stop() is False
    assert service.running is False


def test_el_hilo_antiguo_no_revive_tras_parar():
    """Un bucle que respeta su evento debe terminar al parar."""
    service = make_service()
    salidas: list[float] = []

    def loop(stop: threading.Event) -> None:
        while not stop.wait(0.05):
            pass
        salidas.append(1.0)

    service._loop = loop
    service.start()
    service.stop()
    assert salidas == [1.0]
    assert service.running is False


def test_arrancar_tras_detener_espera_a_que_termine():
    """Si el hilo anterior aún se está deteniendo, Arrancar espera y arranca.

    Era el síntoma reportado: el panel mostraba "ACTIVO" (running True, hilo
    viejo muriendo) mientras pulsar Arrancar devolvía False.
    """
    service = make_service()
    viejo = threading.Thread(target=lambda: time.sleep(0.4), daemon=True)
    viejo.start()
    service._thread = viejo
    service._stop.set()  # como si se hubiera pulsado Detener

    assert service.running is True
    assert service.start() is True          # espera y arranca
    assert service.running is True
    assert service.start_reason == ""
    service.stop()


def test_arrancar_no_finge_si_el_viejo_no_muere():
    """Si el hilo no termina, se informa el motivo en vez de decir 'arrancado'."""
    service = make_service()
    vivo = threading.Thread(target=lambda: threading.Event().wait(30), daemon=True)
    vivo.start()
    service._thread = vivo
    service._stop.set()
    # No se esperan 25 s reales en el test.
    service._join_previous = lambda timeout=15.0: None

    assert service.start() is False
    assert service.start_reason == "motor_deteniendose"


def test_arrancar_limpia_el_estado_detenido():
    """El panel no debe seguir diciendo 'Motor detenido' con el motor activo."""
    service = make_service()
    service.start()
    assert service.phase != "stopped"
    service.stop()
    assert service.phase == "stopped"
    service.start()
    assert service.phase == "idle"
    service.stop()


def test_stop_apaga_el_bridge_conservando_xvfb():
    """Al Detener se para el bridge: sin esto quedaba un Chromium vivo.

    `keep_xvfb=True` es obligatorio: apagar Xvfb dejaba el socket X11 huérfano
    y el arranque siguiente fallaba con «Missing X server».
    """
    service = make_service()
    assert service.start() is True

    assert service.stop() is True

    assert service.supervisor.stop_calls == [True]
    assert service.supervisor.stop_calls.count(True) == 1


def test_stop_no_propaga_si_el_supervisor_falla():
    """Un fallo del supervisor no deja `stop()` a medias ni rompe la fase."""
    service = make_service(fail_stop=True)
    assert service.start() is True

    # No debe lanzar: el hilo y la fase ya quedaron cerrados.
    assert service.stop() is True

    assert service.supervisor.stop_calls == [True]
    assert service.running is False
    assert service._thread is None
    assert service.phase == "stopped"
    # El fallo se reporta, no se traga en silencio.
    assert "RuntimeError" in (service.last_error or "")


def test_shutdown_pide_apagar_xvfb():
    """El cierre definitivo sí apaga Xvfb (`keep_xvfb=False`)."""
    service = make_service()
    assert service.start() is True

    service.shutdown()

    # `stop()` conserva Xvfb; `shutdown()` además lo apaga.
    assert True in service.supervisor.stop_calls
    assert service.supervisor.stop_calls[-1] is False
    assert service.running is False


# --- espera de la operación pendiente y purga de charts -------------------


class FakeStore:
    """Store mínimo: sólo lo que tocan `_await_pending` y `_prune_charts`."""

    def __init__(self, pending: list[dict] | None = None) -> None:
        self.pending = list(pending or [])
        self.events: list[tuple[str, object]] = []

    def pending_signals(self):
        return list(self.pending)

    def log_event(self, kind, data=None, limit: int = 500):  # noqa: ARG002
        self.events.append((kind, data))


class FakeScanner:
    """Resuelve (o no) la pendiente según `resolve`."""

    def __init__(self, store: FakeStore, resolve: bool = True) -> None:
        self.store = store
        self.resolve = resolve
        self.calls = 0

    def resolve_pending(self):
        self.calls += 1
        if self.resolve:
            self.store.pending = []
        return []


def make_waiting_service(tmp_path, pending, resolve=True):
    from engine.config import Config, DEFAULTS
    import copy

    data = copy.deepcopy(DEFAULTS)
    data["app"]["charts_dir"] = str(tmp_path / "charts")
    cfg = Config(data=data)
    cfg.charts_dir.mkdir(parents=True, exist_ok=True)
    store = FakeStore(pending)
    service = EngineService(cfg=cfg, store=store)
    service.scanner = FakeScanner(store, resolve=resolve)
    return service, store


def test_await_pending_sale_cuando_no_queda_nada_pendiente(tmp_path):
    """Se resuelve la pendiente y la espera termina sin tocar el timeout."""
    service, store = make_waiting_service(
        tmp_path, [{"id": 1, "entry_ts": time.time() - 120}]
    )
    stop = threading.Event()
    started = time.time()
    service._await_pending(stop, timeout=30)

    assert store.pending == []
    assert service.scanner.calls >= 1
    assert time.time() - started < 10


def test_await_pending_respeta_el_timeout_si_no_se_resuelve(tmp_path):
    """Sin resolución no se cuelga: sale al agotar el timeout."""
    service, store = make_waiting_service(
        tmp_path, [{"id": 1, "entry_ts": time.time() - 120}], resolve=False
    )
    started = time.time()
    service._await_pending(threading.Event(), timeout=0.3)

    assert store.pending != []
    assert time.time() - started < 10


def test_prune_charts_borra_y_registra(tmp_path):
    service, store = make_waiting_service(tmp_path, [])
    old = tmp_path / "charts" / "chart_TEST_otc_1.png"
    old.write_bytes(b"\x89PNG\r\n\x1a\n")
    ancient = time.time() - 4 * 3600
    os.utime(old, (ancient, ancient))

    service._prune_charts()

    assert not old.exists()
    assert ("charts_pruned", {"deleted": 1}) in store.events
    assert service._last_prune > 0


def test_prune_charts_no_repite_antes_de_diez_minutos(tmp_path):
    service, store = make_waiting_service(tmp_path, [])
    service._prune_charts()          # fija `_last_prune` (no hay nada que borrar)
    old = tmp_path / "charts" / "chart_TEST_otc_2.png"
    old.write_bytes(b"\x89PNG\r\n\x1a\n")
    ancient = time.time() - 4 * 3600
    os.utime(old, (ancient, ancient))

    service._prune_charts()

    assert old.exists()              # todavía no toca purgar
    assert store.events == []


def test_on_event_asset_skipped_no_duplica_log_ni_pisa_last_error():
    """El escáner es el único que registra `asset_skipped`; el servicio sólo publica."""
    class StoreSinLog:
        def __init__(self):
            self.logged = []

        def log_event(self, kind, data=None, limit=500):  # noqa: ARG002
            self.logged.append((kind, data))

    store = StoreSinLog()
    service = EngineService(cfg=object(), store=store)
    service.last_error = "error_previo"

    service._on_event(
        "asset_skipped", {"asset": "EURUSD_otc", "reason": "mercado_abierto", "real": "EURUSD"}
    )

    assert store.logged == []                    # no duplica la fila en `events`
    assert service.last_error == "error_previo"  # no es un error: no pisa el último
    events = service.bus.drain()
    assert [e["type"] for e in events] == ["asset_skipped"]
    assert events[0]["data"]["real"] == "EURUSD"
