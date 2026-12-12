"""Supervisor del bridge Node: Xvfb, login y stream, con reintentos.

El bridge vive fuera del proceso Python (Node + Chromium). Este módulo lo
levanta y lo vigila:

1. Asegura un display X (Xvfb) porque Chromium **headful** es obligatorio:
   headless muere en el desafío de Cloudflare (`qx/QX_ACCESO.md` §2).
2. Si no hay SSID válido en SQLite, ejecuta `bridge/login_http.py` (HTTP con
   `curl_cffi`, sin navegador) y guarda el SSID devuelto.
3. Arranca `bridge/stream.js` con ese SSID y espera a que el WS local responda.
4. Si el stream muere por `unauthorized` (exit code 3), rehace login y reintenta
   con backoff. Nunca martillea.

Sobre el navegador: **Chrome es sólo para el WebSocket**. El login ya no abre
Chromium (lo hace `bridge/login_http.py`), y antes de abrir uno nuevo aquí se
rematan los procesos huérfanos del perfil.

Sobre Xvfb: es caro de levantar y barato de conservar, así que «Detener motor»
**no** lo apaga (`stop()` -> `keep_xvfb=True`). Sólo el cierre definitivo del
proceso (`shutdown()`) lo apaga. Un socket `/tmp/.X11-unix/X99` huérfano (Xvfb
muerto) se borra antes de relanzar: creer que el display vive fue el fallo que
dejaba `Missing X server to start the headful browser`.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from engine.bridge_client import BridgeClient, BridgeError
from engine.config import Config

ROOT = Path(__file__).resolve().parent.parent
BRIDGE_DIR = ROOT / "bridge"
LOGIN_HTTP_SCRIPT = BRIDGE_DIR / "login_http.py"
# `bridge/login.js` (login headful con Chromium) queda huérfano en el
# repositorio: ya nadie lo ejecuta. No se borra porque el dueño pidió
# conservarlo.
STREAM_SCRIPT = BRIDGE_DIR / "stream.js"

# Códigos de salida del stream (contrato con bridge/stream.js)
EXIT_AUTH_FAILED = 3
EXIT_BROWSER_FAILED = 4

# Códigos de salida del login HTTP (contrato con bridge/login_http.py)
LOGIN_EXIT_NETWORK = 2   # red/proxy: NO invalida el SSID guardado
LOGIN_EXIT_AUTH = 3      # credenciales rechazadas o 2FA manual pendiente

CLOUDFLARE_EXIT_CODE = 5  # bridge/stream.js: challenge de Cloudflare sin ceder
AUTH_EXIT_CODE = 3        # bridge/stream.js: SSID inválido o caducado
DISPLAY = os.environ.get("QB_DISPLAY", ":99")
SCREEN = os.environ.get("QB_SCREEN", "1366x900x24")


class SupervisorError(RuntimeError):
    pass


# --- procesos del sistema (sin `pgrep`: no existe en la imagen) -----------
def _proc_cmdlines() -> list[tuple[int, list[str]]]:
    """(pid, argv) de los procesos vivos, leídos de `/proc/*/cmdline`."""
    out: list[tuple[int, list[str]]] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return out
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as handle:
                raw = handle.read()
        except OSError:
            continue
        if not raw:
            continue
        argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        if argv:
            out.append((int(entry), argv))
    return out


def _send_signal(pid: int, sig: int) -> None:
    """Punto único de envío de señales (las pruebas lo interceptan)."""
    os.kill(pid, sig)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _xvfb_alive(display: str) -> bool:
    """¿Hay un proceso **Xvfb vivo** sirviendo `display`?

    El socket `/tmp/.X11-unix/X99` sobrevive a la muerte de Xvfb: comprobarlo
    sólo con `os.path.exists` hacía que Chromium arrancase contra un display
    muerto (`Missing X server to start the headful browser`).
    """
    wanted = display if display.startswith(":") else f":{display}"
    for _pid, argv in _proc_cmdlines():
        if os.path.basename(argv[0]) != "Xvfb":
            continue
        if any(argument == wanted for argument in argv[1:]):
            return True
    return False


def kill_chromium_processes(profile_root: Path | str) -> int:
    """Mata los Chromium/Chrome cuyo perfil vive bajo `profile_root`.

    No toca navegadores de otros perfiles. Devuelve cuántos procesos alcanzó.
    """
    root = str(Path(profile_root).resolve())
    victims: list[int] = []
    for pid, argv in _proc_cmdlines():
        if pid == os.getpid():
            continue
        if "chrom" not in os.path.basename(argv[0]).lower():
            continue
        for argument in argv:
            if not argument.startswith("--user-data-dir="):
                continue
            target = argument.split("=", 1)[1]
            try:
                resolved = str(Path(target).resolve())
            except OSError:
                resolved = target
            if resolved == root or resolved.startswith(root + os.sep):
                victims.append(pid)
                break
    for pid in victims:
        try:
            _send_signal(pid, signal.SIGTERM)
        except OSError:
            pass
    if not victims:
        return 0
    # Margen corto para que salgan solos; los que se resistan, SIGKILL.
    deadline = time.time() + 1.5
    while time.time() < deadline and any(_pid_alive(pid) for pid in victims):
        time.sleep(0.1)
    for pid in victims:
        if _pid_alive(pid):
            try:
                _send_signal(pid, signal.SIGKILL)
            except OSError:
                pass
    return len(victims)


class BridgeSupervisor:
    def __init__(
        self,
        cfg: Config,
        store,
        on_event: Callable[[str, dict], None] | None = None,
        log_path: Path | None = None,
    ):
        self.cfg = cfg
        self.store = store
        self._on_event = on_event or (lambda kind, data: None)
        self.log_path = log_path or (cfg.data_dir / "bridge.log")
        self.client: BridgeClient | None = None
        self._restart_lock = threading.RLock()
        self._fresh_profile = False
        # Señal de cancelación: al detener el motor se setea para cortar login,
        # reintentos y esperas. Sin esto el hilo quedaba atrapado minutos y el
        # panel se quedaba en "Deteniendo…" para siempre.
        self._cancel = threading.Event()
        self._stream: subprocess.Popen | None = None
        self._xvfb: subprocess.Popen | None = None
        self._login_proc: subprocess.Popen | None = None
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        # Al morir el proceso Python sí se apaga Xvfb; «Detener motor» no.
        atexit.register(self.shutdown)

    # --- utilidades -------------------------------------------------------
    def _event(self, kind: str, data: dict | None = None) -> None:
        try:
            self._on_event(kind, data or {})
        except Exception:  # noqa: BLE001 - nunca romper el motor por un callback
            pass

    def _log(self, message: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n"
        try:
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError:
            pass
        self._event("bridge_log", {"message": message})

    def _append_output(self, proc: subprocess.Popen, prefix: str) -> None:
        """Vuelca stdout/stderr del proceso al log del bridge (sin credenciales)."""
        try:
            out, err = proc.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            return
        for chunk, tag in ((out, "out"), (err, "err")):
            if chunk:
                text = chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else str(chunk)
                for line in text.strip().splitlines()[-40:]:
                    self._log(f"{prefix}[{tag}] {line}")

    # --- display ----------------------------------------------------------
    @staticmethod
    def _display_socket_path(display: str) -> str:
        return f"/tmp/.X11-unix/X{display.lstrip(':')}"

    @staticmethod
    def _socket_exists(path: str) -> bool:
        return os.path.exists(path)

    def _drop_stale_socket(self, path: str) -> None:
        """Borra el socket de un Xvfb muerto: si no, parece que el display vive."""
        try:
            os.unlink(path)
        except OSError:
            return
        self._log(f"Xvfb: socket huérfano borrado ({path})")

    def ensure_display(self) -> str:
        display = DISPLAY
        socket_path = self._display_socket_path(display)
        # El socket NO prueba que Xvfb viva: sobrevive a su muerte y dejaba
        # Chromium sin servidor X (exit 4 «Missing X server»).
        if _xvfb_alive(display):
            os.environ["DISPLAY"] = display
            return display
        if self._socket_exists(socket_path):
            self._drop_stale_socket(socket_path)
        xvfb = shutil.which("Xvfb")
        if not xvfb:
            raise SupervisorError("Xvfb no está instalado: Chromium headful no puede arrancar")
        self._xvfb = subprocess.Popen(
            [xvfb, display, "-screen", "0", SCREEN],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        for _ in range(40):
            if self._socket_exists(socket_path):
                break
            time.sleep(0.25)
        if not self._socket_exists(socket_path):
            raise SupervisorError(f"Xvfb no levantó en {display}")
        os.environ["DISPLAY"] = display
        self._log(f"Xvfb levantado en {display} ({SCREEN})")
        return display

    def _node(self) -> str:
        node = os.environ.get("QB_NODE") or shutil.which("node")
        if not node:
            raise SupervisorError("node no está en PATH")
        return node

    def _python(self) -> str:
        """Intérprete para el login HTTP (el mismo que corre el motor)."""
        python = os.environ.get("QB_PYTHON") or sys.executable or shutil.which("python3")
        if not python:
            raise SupervisorError("python3 no está disponible para el login HTTP")
        return python

    # --- cancelación ------------------------------------------------------
    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def reset_cancel(self) -> None:
        self._cancel.clear()

    def cancel(self) -> None:
        """Pide abortar cualquier operación en curso (login, reintentos, esperas)."""
        self._cancel.set()

    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise SupervisorError("cancelado")

    def _wait_cancel(self, seconds: float) -> None:
        """Igual que `time.sleep`, pero despierta al instante si se cancela."""
        if self._cancel.wait(max(0.0, seconds)):
            raise SupervisorError("cancelado")

    # --- login ------------------------------------------------------------
    def _kill_orphan_browsers(self) -> None:
        """Remata Chromium huérfanos del perfil antes de abrir uno nuevo."""
        muertos = kill_chromium_processes(self.cfg.data_dir / "profiles")
        if muertos:
            self._log(f"navegador: {muertos} proceso(s) Chromium huérfano(s) cerrados")

    def login(self, timeout: float = 180.0) -> str:
        """Ejecuta `bridge/login_http.py` (HTTP, sin navegador) y devuelve el SSID."""
        self._check_cancel()
        if not self.cfg.has_credentials():
            raise SupervisorError("faltan credenciales del broker en config.yaml o entorno")
        out_path = self.cfg.data_dir / "ssid.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "email": self.cfg.broker.get("email"),
            "password": self.cfg.broker.get("password"),
            "proxy": self.cfg.broker.get("proxy") or "",
            "proxy_user": self.cfg.broker.get("proxy_user") or "",
            "proxy_pass": self.cfg.broker.get("proxy_pass") or "",
            "impersonate": os.environ.get("QB_IMPERSONATE") or "",
            # Sin variable, `null` deja que login_http use su UA por defecto
            # (el mismo que bridge/stream.js) para que las cookies sirvan.
            "user_agent": os.environ.get("QB_USER_AGENT"),
            "is_demo": int(self.cfg.broker.get("is_demo", 0)),
            "out": str(out_path),
        }
        self._log("login: POST HTTP con curl_cffi (sin navegador)…")
        self._event("bridge_phase", {"phase": "login"})
        # Sin navegador no hay perfil que limpiar ni Xvfb que preparar: Chrome
        # sólo se abre después, para el WebSocket.
        env = dict(os.environ)
        try:
            proc = subprocess.run(
                [self._python(), str(LOGIN_HTTP_SCRIPT), "--json", json.dumps(payload)],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            # Un cuelgue del login HTTP no dice nada sobre la validez del SSID.
            raise SupervisorError(
                f"el login HTTP no terminó en {timeout:.0f}s (red lenta o proxy colgado)"
            ) from exc
        if proc.stdout:
            for line in proc.stdout.strip().splitlines()[-10:]:
                self._log(f"login[out] {line}")
        if proc.stderr:
            for line in proc.stderr.strip().splitlines()[-10:]:
                self._log(f"login[err] {line}")
        if proc.returncode == LOGIN_EXIT_AUTH:
            # Aquí el servidor sí rechazó la sesión (o pide 2FA manual): el SSID
            # guardado no vale y `ensure()` puede pedir login otra vez.
            raise SupervisorError(
                f"login rechazado por Quotex (credenciales o 2FA manual); "
                f"ver {self.log_path}"
            )
        if proc.returncode != 0:
            # Red, proxy o respuesta rara: **no** se invalida el SSID guardado
            # (`ensure()` descarta el SSID sólo con "rechaz"/"unauthorized"/
            # "caduc" en el mensaje, y este mensaje no los lleva).
            raise SupervisorError(
                f"el login HTTP falló sin respuesta válida del servidor "
                f"(exit {proc.returncode}): red o proxy; el SSID guardado se "
                f"conserva; ver {self.log_path}"
            )
        ssid = ""
        try:
            ssid = (json.loads(out_path.read_text(encoding="utf-8")) or {}).get("ssid", "")
        except (OSError, ValueError):
            ssid = ""
        if not ssid:
            raise SupervisorError("login terminó sin SSID")
        self.store.save_ssid(ssid)
        self._log(f"login: SSID obtenido (len={len(ssid)})")
        return ssid

    # --- stream -----------------------------------------------------------
    def _start_stream(self, ssid: str, profile: str | None = None) -> None:
        self.ensure_display()
        # Ningún navegador del perfil debe seguir vivo: el stream pide por WS.
        self._kill_orphan_browsers()
        port = int(self.cfg.broker.get("bridge_port") or 8899)
        # Lo que dejó el login HTTP: cookies y user_agent para que Chromium abra
        # el WS con la misma sesión, sin volver a pedir credenciales.
        saved: dict = {}
        try:
            saved = json.loads((self.cfg.data_dir / "ssid.json").read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            saved = {}
        # Perfil de Chromium: sólo lo deja el login headful antiguo. Con el
        # login HTTP viene vacío -> perfil nuevo por proceso, con las cookies
        # inyectadas por el propio stream.
        # `profile=None`  -> el que haya guardado en ssid.json.
        # `profile=""`    -> perfil nuevo por proceso (lo pide `ensure()` cuando
        #                    Cloudflare bloquea el persistente).
        if profile is None:
            profile = str(saved.get("profile") or "")
        payload = {
            "ssid": ssid,
            "port": port,
            "host": "127.0.0.1",
            "profile": profile,
            "cookies": saved.get("cookies") or [],
            "user_agent": saved.get("user_agent") or "",
            "is_demo": int(self.cfg.broker.get("is_demo", 0)),
            "proxy": self.cfg.broker.get("proxy") or "",
            "proxy_user": self.cfg.broker.get("proxy_user") or "",
            "proxy_pass": self.cfg.broker.get("proxy_pass") or "",
            "profile_root": str(self.cfg.data_dir / "profiles"),
            "log": str(self.log_path),
            "period": int(self.cfg.engine.get("timeframe", 60)),
        }
        env = dict(os.environ)
        env["DISPLAY"] = os.environ.get("DISPLAY", DISPLAY)
        log_handle = self.log_path.open("a", encoding="utf-8")
        self._stream = subprocess.Popen(
            [self._node(), str(STREAM_SCRIPT), "--json", json.dumps(payload)],
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
        self._log(f"stream: proceso node arrancado (pid {self._stream.pid}), puerto {port}")

    def wait_ready(self, timeout: float = 300.0) -> BridgeClient:
        """Espera a que el bridge local esté autorizado contra Quotex."""
        port = int(self.cfg.broker.get("bridge_port") or 8899)
        deadline = time.time() + timeout
        client = BridgeClient(port=port, logger=self._log)
        while time.time() < deadline:
            self._check_cancel()
            if self._stream is not None and self._stream.poll() is not None:
                code = self._stream.returncode
                if code == CLOUDFLARE_EXIT_CODE:
                    raise SupervisorError("cloudflare no cedió")
                if code == AUTH_EXIT_CODE:
                    # El servidor cerró el socket sin autorizar: el SSID no vale
                    # y hay que rehacer login (antes se reintentaba en bucle con
                    # la misma sesión muerta).
                    raise SupervisorError("sesión rechazada por Quotex (SSID caducado)")
                raise SupervisorError(f"el stream murió (exit {code})")
            try:
                if not client.connected:
                    client.connect(retries=1, delay=0)
                status = client.status()
                if status.get("authorized"):
                    self.client = client
                    self._log("stream: bridge autorizado")
                    self._event("bridge_phase", {"phase": "ready"})
                    return client
            except BridgeError:
                client.close()
            self._wait_cancel(1.0)
        client.close()
        raise SupervisorError(f"el bridge no quedó listo en {timeout:.0f}s")

    # --- API --------------------------------------------------------------
    def ensure(self, attempts: int = 6) -> BridgeClient:
        """Garantiza un bridge autorizado, rehaciendo login si hace falta."""
        with self._restart_lock:
            ssid = self.store.get_ssid()
            last_error: Exception | None = None
            for attempt in range(1, attempts + 1):
                self._check_cancel()
                try:
                    if not ssid:
                        ssid = self.login()
                    if self._stream is None or self._stream.poll() is not None:
                        # Tras un fallo de Cloudflare se prueba con perfil NUEVO:
                        # un perfil con cf_clearance caducada no cede nunca.
                        self._start_stream(
                            ssid, profile="" if self._fresh_profile else None
                        )
                    return self.wait_ready()
                except (SupervisorError, BridgeError) as exc:
                    if self.cancelled:
                        # Parada pedida: no seguir reintentando.
                        self.stop()
                        raise SupervisorError("cancelado") from exc
                    last_error = exc
                    self._log(f"bridge: intento {attempt}/{attempts} falló: {exc}")
                    if "cloudflare" in str(exc).lower():
                        # Alterna: persistente -> nuevo -> persistente ...
                        self._fresh_profile = not self._fresh_profile
                        self._log(
                            "cloudflare bloqueó el perfil; el siguiente intento usará "
                            + ("un perfil NUEVO" if self._fresh_profile else "el persistente")
                        )
                    # Sólo se pide login nuevo si el servidor RECHAZÓ la sesión.
                    # Un fallo de arranque o de Cloudflare no invalida el SSID, y
                    # borrarlo forzaba un login (minutos) en cada reintento.
                    motivo = str(exc).lower()
                    if any(
                        clave in motivo
                        for clave in ("reject", "unauthorized", "rechaz", "caduc")
                    ):
                        ssid = ""
                    self.stop()
                    self._wait_cancel(min(30, 5 * attempt))
            raise SupervisorError(f"bridge no disponible: {last_error}")

    def restart_stream(self, timeout: float = 240.0) -> BridgeClient:
        """Relanza SÓLO el stream con el SSID guardado (sin login).

        Es la recuperación correcta cuando el navegador o el WebSocket mueren:
        la sesión de Quotex sigue siendo válida aunque el proceso local caiga.
        Si el stream rechaza el SSID, entonces sí se hace login.
        """
        with self._restart_lock:
            ssid = self.store.get_ssid()
            if not ssid:
                return self.restart_with_login()
            self.stop(keep_xvfb=True)
            try:
                self._start_stream(ssid)
                return self.wait_ready(timeout=timeout)
            except (SupervisorError, BridgeError) as exc:
                self._log(f"stream: relanzar con el SSID guardado falló: {exc}")
                self.stop(keep_xvfb=True)
                # La sesión caducó de verdad: aquí sí toca login.
                return self.restart_with_login()

    def restart_with_login(self) -> BridgeClient:
        self.stop()
        return self.ensure()

    def stop(self, keep_xvfb: bool = True) -> None:
        """Para bridge/login y deja el display listo para el siguiente arranque.

        Por defecto **no** apaga Xvfb: matarlo dejaba el socket huérfano y el
        arranque siguiente fallaba con «Missing X server». El apagado definitivo
        es `shutdown()`.
        """
        names = ["_stream", "_login_proc"]
        if not keep_xvfb:
            names.append("_xvfb")
        for proc_name in names:
            proc: subprocess.Popen | None = getattr(self, proc_name, None)
            if proc is None:
                continue
            try:
                if proc.poll() is None:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    except (ProcessLookupError, PermissionError):
                        proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except Exception:  # noqa: BLE001
                pass
            setattr(self, proc_name, None)
        if self.client is not None:
            self.client.close()
            self.client = None

    def shutdown(self) -> None:
        """Cierre definitivo del proceso: bridge cerrado y Xvfb apagado."""
        self.stop(keep_xvfb=False)
