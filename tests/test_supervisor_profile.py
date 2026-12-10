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
