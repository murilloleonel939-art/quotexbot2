"""El login del supervisor pasa por Python (bridge/login_http.py), no por Node.

Regla dura del dueño: Chrome **sólo** para el WebSocket. El login es HTTP con
`curl_cffi`; si falla por red, el SSID guardado se queda como está (no se
invalida la sesión por un problema de proxy).
"""

from __future__ import annotations

import copy
import json
import sys

import pytest

from engine import supervisor as supervisor_mod
from engine.config import DEFAULTS, Config
from engine.supervisor import BridgeSupervisor, SupervisorError


class _FakeProc:
    pid = 31337

    def poll(self):
        return None


def _cfg(tmp_path, **broker):
    data = copy.deepcopy(DEFAULTS)
    data["app"]["data_dir"] = str(tmp_path)
    data["app"]["charts_dir"] = str(tmp_path / "charts")
    data["broker"].update({"email": "a@b.c", "password": "secreto"})
    data["broker"].update(broker)
    return Config(data=data)


class _FakeStore:
    def __init__(self):
        self.saved: list[str] = []

    def save_ssid(self, value):
        self.saved.append(value)


def _fake_run(returncode: int, payload_out: str | None = None, ssid: str = ""):
    """Simula `subprocess.run(...)` del login y captura el comando."""

    def runner(cmd, **kwargs):
        runner.cmd = cmd
        if payload_out and ssid:
            with open(payload_out, "w", encoding="utf-8") as handle:
                json.dump({"ssid": ssid, "ts": 1.0, "cookies": [], "user_agent": "UA"}, handle)
        return type(
            "Result",
            (),
            {"returncode": returncode, "stdout": "", "stderr": ""},
        )()

    return runner


def test_login_invoca_python_y_no_node(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    out = str(cfg.data_dir / "ssid.json")
    runner = _fake_run(0, payload_out=out, ssid="SSID_PY")
    monkeypatch.setattr(supervisor_mod.subprocess, "run", runner)

    store = _FakeStore()
    supervisor = BridgeSupervisor(cfg, store=store)
    assert supervisor.login() == "SSID_PY"
    assert store.saved == ["SSID_PY"]

    cmd = runner.cmd
    assert cmd[0] == sys.executable
    assert cmd[1] == str(supervisor_mod.LOGIN_HTTP_SCRIPT)
    assert cmd[1].endswith("login_http.py")
    payload = json.loads(cmd[3])
    assert payload["email"] == "a@b.c"
    assert payload["password"] == "secreto"
    assert payload["out"] == out


def test_login_no_levanta_display_ni_toca_chromium(tmp_path, monkeypatch):
    """Sin navegador: el login HTTP no necesita Xvfb."""
    cfg = _cfg(tmp_path)
    supervisor = BridgeSupervisor(cfg, store=_FakeStore())
    out = str(cfg.data_dir / "ssid.json")

    def boom(*args, **kwargs):
        raise AssertionError("el login HTTP no debe preparar display ni matar navegadores")

    monkeypatch.setattr(supervisor, "ensure_display", boom)
    monkeypatch.setattr(supervisor, "_kill_orphan_browsers", boom)
    monkeypatch.setattr(
        supervisor_mod.subprocess, "run", _fake_run(0, payload_out=out, ssid="SSID_PY")
    )

    assert supervisor.login() == "SSID_PY"


def test_login_sin_red_no_invalida_el_ssid_guardado(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    ssid_path = cfg.data_dir / "ssid.json"
    previo = json.dumps({"ssid": "SSID_ANTERIOR", "ts": 1.0})
    ssid_path.write_text(previo, encoding="utf-8")

    monkeypatch.setattr(supervisor_mod.subprocess, "run", _fake_run(2))
    guardados: list[str] = []
    store = type("Store", (), {"save_ssid": lambda self, value: guardados.append(value)})()

    supervisor = BridgeSupervisor(cfg, store=store)
    with pytest.raises(SupervisorError) as excinfo:
        supervisor.login()

    motivo = str(excinfo.value).lower()
    # `ensure()` sólo descarta el SSID con estos marcadores; una caída de red
    # no puede contenerlos.
    for marcador in ("rechaz", "unauthorized", "caduc"):
        assert marcador not in motivo
    assert ssid_path.read_text(encoding="utf-8") == previo
    assert guardados == []


def test_login_rechazado_por_credenciales_se_reconoce(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(supervisor_mod.subprocess, "run", _fake_run(3))

    supervisor = BridgeSupervisor(cfg, store=None)
    with pytest.raises(SupervisorError) as excinfo:
        supervisor.login()
    assert "rechaz" in str(excinfo.value).lower()


def test_start_stream_propaga_cookies_y_user_agent(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cookies = [
        {"name": "laravel_session", "value": "abc", "domain": ".quotex.com"},
        {"name": "cf_clearance", "value": "xyz", "domain": ".quotex.com"},
    ]
    (cfg.data_dir / "ssid.json").write_text(
        json.dumps({"ssid": "S", "cookies": cookies, "user_agent": "UA_DE_PRUEBA"}),
        encoding="utf-8",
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
    assert payload["cookies"] == cookies
    assert payload["user_agent"] == "UA_DE_PRUEBA"


def test_start_stream_sin_ssid_json_no_falla(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    captured: dict = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        return _FakeProc()

    monkeypatch.setattr(supervisor_mod.subprocess, "Popen", fake_popen)
    supervisor = BridgeSupervisor(cfg, store=None)
    monkeypatch.setattr(supervisor, "ensure_display", lambda: ":99")

    supervisor._start_stream("SSID_DE_PRUEBA")

    payload = json.loads(captured["cmd"][3])
    assert payload["cookies"] == []
    assert payload["user_agent"] == ""
