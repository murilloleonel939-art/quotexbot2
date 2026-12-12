"""Ciclo de vida del motor: detener y volver a arrancar.

Regresión del síntoma real: pulsar «Detener motor» y enseguida «Arrancar motor»
no arrancaba nada, porque `stop()` no esperaba al hilo y `start()` se negaba a
crear otro mientras `running` seguía siendo True.
"""

from __future__ import annotations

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
