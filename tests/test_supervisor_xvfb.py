"""Xvfb sobrevive a «Detener» y los Chromium no quedan colgados.

Regresión del fallo real en producción: al pulsar Detener y luego Arrancar,
`stop()` mataba Xvfb pero dejaba el socket `/tmp/.X11-unix/X99`. `ensure_display`
veía el socket huérfano, creía que el display vivía, no relanzaba Xvfb y Chromium
moría con `Missing X server to start the headful browser` (exit 4).

Reglas que fija esta suite:

1. `stop()` **no** apaga Xvfb; sólo `shutdown()` lo hace.
2. Un socket sin proceso Xvfb detrás se borra y se relanza Xvfb.
3. La limpieza de procesos Chromium huérfanos no falla cuando no hay ninguno.
"""

from __future__ import annotations

import copy
import json
import subprocess

from engine import supervisor as supervisor_mod
from engine.config import DEFAULTS, Config
from engine.supervisor import BridgeSupervisor


class _FakeProc:
    """Proceso falso: `pid` inexistente para que `os.getpgid` no toque nada real."""

    pid = 999_999

    def __init__(self) -> None:
        self.terminated = False
        self.killed = False
        self.waited = False

    def poll(self):
        return None

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout=None):
        self.waited = True
        return 0


def _cfg(tmp_path):
    data = copy.deepcopy(DEFAULTS)
    data["app"]["data_dir"] = str(tmp_path)
    data["app"]["charts_dir"] = str(tmp_path / "charts")
    data["broker"]["email"] = "persona@ejemplo.com"
    data["broker"]["password"] = "secreto"
    return Config(data=data)


def _supervisor(tmp_path):
    return BridgeSupervisor(_cfg(tmp_path), store=None)


# --- Xvfb ------------------------------------------------------------------
def test_ensure_display_relanza_xvfb_si_el_socket_es_huerfano(tmp_path, monkeypatch):
    """Socket presente pero sin proceso Xvfb: se borra y se vuelve a lanzar."""
    supervisor = _supervisor(tmp_path)
    monkeypatch.setattr(supervisor_mod, "_xvfb_alive", lambda display: False)
    monkeypatch.setattr(supervisor_mod.shutil, "which", lambda name: "/usr/bin/Xvfb")

    borrados: list[str] = []
    monkeypatch.setattr(supervisor, "_drop_stale_socket", lambda path: borrados.append(path))

    # El socket "aparece" en cuanto Xvfb se lanza.
    monkeypatch.setattr(supervisor, "_socket_exists", lambda path: True)

    lanzados: list = []
    monkeypatch.setattr(
        supervisor_mod.subprocess,
        "Popen",
        lambda cmd, **kwargs: lanzados.append(cmd) or _FakeProc(),
    )

    assert supervisor.ensure_display() == supervisor_mod.DISPLAY
    assert lanzados, "debía relanzar Xvfb"
    assert lanzados[0][0] == "/usr/bin/Xvfb"
    assert lanzados[0][1] == supervisor_mod.DISPLAY
    assert borrados, "debía borrar el socket huérfano"
    assert borrados[0] == f"/tmp/.X11-unix/X{supervisor_mod.DISPLAY.lstrip(':')}"


def test_ensure_display_no_relanza_si_hay_xvfb_vivo(tmp_path, monkeypatch):
    supervisor = _supervisor(tmp_path)
    monkeypatch.setattr(supervisor_mod, "_xvfb_alive", lambda display: True)

    lanzados: list = []
    monkeypatch.setattr(
        supervisor_mod.subprocess,
        "Popen",
        lambda cmd, **kwargs: lanzados.append(cmd) or _FakeProc(),
    )

    assert supervisor.ensure_display() == supervisor_mod.DISPLAY
    assert lanzados == []


def test_stop_mantiene_xvfb_y_shutdown_lo_apaga(tmp_path):
    supervisor = _supervisor(tmp_path)
    xvfb, stream = _FakeProc(), _FakeProc()
    supervisor._xvfb = xvfb
    supervisor._stream = stream

    supervisor.stop()

    # El display se queda vivo: el siguiente arranque no repite Xvfb.
    assert supervisor._xvfb is xvfb
    assert xvfb.terminated is False
    # El stream sí se cierra.
    assert stream.terminated is True
    assert supervisor._stream is None

    supervisor.shutdown()

    assert xvfb.terminated is True
    assert supervisor._xvfb is None


def test_stop_explicito_con_keep_xvfb_false_apaga_xvfb(tmp_path):
    supervisor = _supervisor(tmp_path)
    xvfb = _FakeProc()
    supervisor._xvfb = xvfb

    supervisor.stop(keep_xvfb=False)

    assert xvfb.terminated is True
    assert supervisor._xvfb is None


# --- procesos Chromium -----------------------------------------------------
def test_limpieza_de_chromium_sin_procesos_no_falla(tmp_path):
    """Sin nada que matar devuelve 0 y no lanza (no rompe el arranque)."""
    assert supervisor_mod.kill_chromium_processes(tmp_path / "profiles") == 0


def test_limpieza_de_chromium_mata_solo_los_del_perfil(tmp_path, monkeypatch):
    root = tmp_path / "profiles"
    monkeypatch.setattr(
        supervisor_mod,
        "_proc_cmdlines",
        lambda: [
            (111, ["/opt/chrome/chrome", f"--user-data-dir={root}/login-1", "--no-sandbox"]),
            (222, ["/opt/chrome/chrome", "--user-data-dir=/otro/perfil"]),
            (333, ["/usr/bin/Xvfb", ":99"]),
        ],
    )
    senales: list = []
    monkeypatch.setattr(
        supervisor_mod, "_send_signal", lambda pid, sig: senales.append((pid, sig))
    )
    monkeypatch.setattr(supervisor_mod, "_pid_alive", lambda pid: False)

    assert supervisor_mod.kill_chromium_processes(root) == 1
    assert [pid for pid, _sig in senales] == [111]


def test_login_http_no_abre_ni_barre_chromium(tmp_path, monkeypatch):
    """El login ya no usa navegador: Chrome sólo se abre para el WebSocket.

    Antes este caso comprobaba que `login.js` mataba su Chromium al salir; con
    el login HTTP (`bridge/login_http.py`) no hay navegador que matar.
    """
    supervisor = _supervisor(tmp_path)

    out_path = supervisor.cfg.data_dir / "ssid.json"

    def fake_run(cmd, **kwargs):
        out_path.write_text(json.dumps({"ssid": "SSID_NUEVO"}), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(supervisor_mod.subprocess, "run", fake_run)
    muertes: list = []
    monkeypatch.setattr(
        supervisor_mod, "kill_chromium_processes", lambda root: muertes.append(root) or 0
    )

    class Store:
        ssid = ""

        def save_ssid(self, ssid):
            self.ssid = ssid

    store = Store()
    supervisor.store = store

    assert supervisor.login() == "SSID_NUEVO"
    assert store.ssid == "SSID_NUEVO"
    assert muertes == [], "el login HTTP no debe barrer navegadores"


def test_start_stream_mata_chromium_huerfano_antes_de_lanzar(tmp_path, monkeypatch):
    supervisor = _supervisor(tmp_path)
    monkeypatch.setattr(supervisor, "ensure_display", lambda: ":99")

    muertes: list = []
    monkeypatch.setattr(
        supervisor_mod, "kill_chromium_processes", lambda root: muertes.append(root) or 0
    )
    monkeypatch.setattr(
        supervisor_mod.subprocess, "Popen", lambda cmd, **kwargs: _FakeProc()
    )

    supervisor._start_stream("SSID")

    assert muertes, "debía matar Chromium huérfanos antes de abrir uno nuevo"
