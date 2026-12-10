"""El stream reutiliza el perfil de Chromium del login.

Antes cada proceso abría un Chromium con perfil nuevo y repetía el challenge de
Cloudflare. Compartir el perfil permite heredar `cf_clearance` y ahorrar el
único paso que tarda minutos.
"""

from __future__ import annotations

import copy
import json

from engine import supervisor as supervisor_mod
from engine.config import DEFAULTS, Config
from engine.supervisor import BridgeSupervisor


class _FakeProc:
    pid = 4242

    def poll(self):
        return None


def test_start_stream_reutiliza_el_perfil_del_login(tmp_path, monkeypatch):
    data = copy.deepcopy(DEFAULTS)
    data["app"]["data_dir"] = str(tmp_path)
    data["app"]["charts_dir"] = str(tmp_path / "charts")
    cfg = Config(data=data)
    (cfg.data_dir / "ssid.json").write_text(
        json.dumps({"profile": str(tmp_path / "profiles" / "persistent")}), encoding="utf-8"
    )

    captured: dict = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        return _FakeProc()

    monkeypatch.setattr(supervisor_mod.subprocess, "Popen", fake_popen)
    supervisor = BridgeSupervisor(cfg, store=None)
    monkeypatch.setattr(supervisor, "ensure_display", lambda: ":99")

    supervisor._start_stream("SSID_DE_PRUEBA")

    payload = json.loads(captured["cmd"][3])
    assert payload["profile"] == str(tmp_path / "profiles" / "persistent")
    assert payload["ssid"] == "SSID_DE_PRUEBA"


def test_start_stream_sin_perfil_guardado_no_falla(tmp_path, monkeypatch):
    data = copy.deepcopy(DEFAULTS)
    data["app"]["data_dir"] = str(tmp_path)
    data["app"]["charts_dir"] = str(tmp_path / "charts")
    cfg = Config(data=data)

    captured: dict = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        return _FakeProc()

    monkeypatch.setattr(supervisor_mod.subprocess, "Popen", fake_popen)
    supervisor = BridgeSupervisor(cfg, store=None)
    monkeypatch.setattr(supervisor, "ensure_display", lambda: ":99")

    supervisor._start_stream("SSID")

    payload = json.loads(captured["cmd"][3])
    assert payload["profile"] == ""  # el script usará su perfil por defecto


def test_cancelacion_corta_reintentos():
    """Al detener el motor, el supervisor no debe seguir reintentando."""
    from engine.supervisor import SupervisorError

    supervisor = BridgeSupervisor.__new__(BridgeSupervisor)
    import threading

    supervisor._cancel = threading.Event()
    assert supervisor.cancelled is False
    supervisor.cancel()
    assert supervisor.cancelled is True
    try:
        supervisor._check_cancel()
    except SupervisorError as exc:
        assert "cancelado" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("debía lanzar SupervisorError")

    supervisor.reset_cancel()
    assert supervisor.cancelled is False


def _cfg(tmp_path):
    data = copy.deepcopy(DEFAULTS)
    data["app"]["data_dir"] = str(tmp_path)
    data["app"]["charts_dir"] = str(tmp_path / "charts")
    return Config(data=data)


def test_start_stream_con_perfil_vacio_usa_perfil_nuevo(tmp_path, monkeypatch):
    """profile="" debe llegar vacío al script, que entonces crea un perfil nuevo."""
    cfg = _cfg(tmp_path)
    captured: dict = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        return _FakeProc()

    monkeypatch.setattr(supervisor_mod.subprocess, "Popen", fake_popen)
    supervisor = BridgeSupervisor(cfg, store=None)
    monkeypatch.setattr(supervisor, "ensure_display", lambda: ":99")

    supervisor._start_stream("SSID", profile="")

    assert json.loads(captured["cmd"][3])["profile"] == ""


def test_ensure_prueba_perfil_nuevo_tras_bloqueo_de_cloudflare(tmp_path, monkeypatch):
    """Si Cloudflare bloquea el perfil persistente, el intento siguiente usa otro."""
    from engine.supervisor import SupervisorError

    cfg = _cfg(tmp_path)

    class Store:
        def get_ssid(self):
            return "SSID"

    supervisor = BridgeSupervisor(cfg, store=Store())
    monkeypatch.setattr(supervisor, "ensure_display", lambda: ":99")
    monkeypatch.setattr(supervisor, "_wait_cancel", lambda seconds: None)
    monkeypatch.setattr(supervisor, "stop", lambda **kw: None)

    perfiles: list = []
    monkeypatch.setattr(
        supervisor, "_start_stream", lambda ssid, profile=None: perfiles.append(profile)
    )

    intentos = {"n": 0}

    def fake_wait_ready(timeout: float = 300.0):
        intentos["n"] += 1
        if intentos["n"] == 1:
            raise SupervisorError("cloudflare no cedió")
        return "cliente"

    monkeypatch.setattr(supervisor, "wait_ready", fake_wait_ready)

    assert supervisor.ensure() == "cliente"
    assert perfiles[0] is None    # primero el persistente del login
    assert perfiles[1] == ""      # después, perfil nuevo


def test_ensure_hace_login_si_la_sesion_fue_rechazada(tmp_path, monkeypatch):
    """Exit 3 (SSID caducado) debe disparar login, no reintentar con la sesión muerta."""
    from engine.supervisor import SupervisorError

    cfg = _cfg(tmp_path)

    class Store:
        def __init__(self):
            self.ssid = "SSID_VIEJO"

        def get_ssid(self):
            return self.ssid

        def save_ssid(self, ssid):
            self.ssid = ssid

    store = Store()
    supervisor = BridgeSupervisor(cfg, store=store)
    monkeypatch.setattr(supervisor, "ensure_display", lambda: ":99")
    monkeypatch.setattr(supervisor, "_wait_cancel", lambda seconds: None)
    monkeypatch.setattr(supervisor, "stop", lambda **kw: None)
    monkeypatch.setattr(supervisor, "_start_stream", lambda ssid, profile=None: None)

    logins = {"n": 0}

    def fake_login(timeout: float = 180.0):
        logins["n"] += 1
        # `login()` real persiste el SSID; el falso debe imitarlo.
        store.save_ssid("SSID_NUEVO")
        return "SSID_NUEVO"

    monkeypatch.setattr(supervisor, "login", fake_login)

    intentos = {"n": 0}

    def fake_wait_ready(timeout: float = 300.0):
        intentos["n"] += 1
        if intentos["n"] == 1:
            raise SupervisorError("sesión rechazada por Quotex (SSID caducado)")
        return "cliente"

    monkeypatch.setattr(supervisor, "wait_ready", fake_wait_ready)

    assert supervisor.ensure() == "cliente"
    assert logins["n"] == 1          # hizo login nuevo
    assert store.ssid == "SSID_NUEVO"
