"""API FastAPI + UI estática de quotexbot.

Endpoints:

    GET  /                    UI (mobile-first, tema oscuro)
    GET  /api/health          liveness + estado del bridge (sin secretos)
    GET  /api/status          estado completo del ciclo (idempotente)
    GET  /api/signals         historial de señales
    GET  /api/signals/{id}    una señal
    GET  /api/stats           win rate global y por confirmación
    GET  /api/settings        ajustes (SIN credenciales)
    PUT  /api/settings        cambia ajustes permitidos
    POST /api/mode            paper | real (real exige confirmación explícita)
    POST /api/engine/start    arranca el barrido
    POST /api/engine/stop     detiene el barrido
    GET  /api/charts/{name}   PNG de la señal
    WS   /ws                  eventos del motor en vivo

Las credenciales del broker **nunca** salen por la API (`Config.sanitized()`).
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import json
import os
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.store import Store
from engine import candles as candles_mod
from engine import risk as risk_mod
from engine.config import Config, apply_overrides, load_config, save_settings
from engine.service import EngineService

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
VERSION = "1.0.0"
REAL_CONFIRMATION_TOKEN = "ENTIENDO EL RIESGO"


class ModeBody(BaseModel):
    mode: str
    confirm: str | None = None


class SsidBody(BaseModel):
    ssid: str


class OutcomeBody(BaseModel):
    outcome: str
    exit_price: float | None = None
    entry_price: float | None = None
    reason: str | None = None


class SettingsBody(BaseModel):
    engine: dict = Field(default_factory=dict)
    risk: dict = Field(default_factory=dict)


def create_app(
    config_path: str | os.PathLike | None = None,
    *,
    autostart: bool | None = None,
    cfg: Config | None = None,
) -> FastAPI:
    config = cfg or load_config(config_path)
    store = Store(config.data_dir / "quotexbot.db")

    # Los ajustes guardados desde la UI sobreviven al reinicio del contenedor.
    # Sin esto, cada redespliegue devolvía los valores por defecto (el límite
    # diario volvía a 20 y el motor se detenía solo en mitad de la sesión).
    _saved = store.get_setting("overrides")
    if isinstance(_saved, dict) and _saved:
        with contextlib.suppress(Exception):
            apply_overrides(config, _saved)
    config.charts_dir.mkdir(parents=True, exist_ok=True)
    service = EngineService(config, store)
    should_autostart = (
        bool(config.app.get("autostart_engine", True)) if autostart is None else autostart
    )
    sockets: list[WebSocket] = []

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        if should_autostart:
            service.start()
        task = asyncio.create_task(_broadcast_loop(app))
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            service.shutdown()

    app = FastAPI(title="quotexbot", version=VERSION, lifespan=lifespan)
    app.state.cfg = config
    app.state.store = store
    app.state.service = service

    # --- estáticos --------------------------------------------------------
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        page = STATIC_DIR / "index.html"
        if not page.exists():
            raise HTTPException(status_code=500, detail="UI no encontrada")
        return FileResponse(page)

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        icon = STATIC_DIR / "favicon.svg"
        if icon.exists():
            return FileResponse(icon, media_type="image/svg+xml")
        return JSONResponse(status_code=204, content=None)

    # --- salud / estado ---------------------------------------------------
    @app.get("/api/health")
    def health() -> dict:
        return {
            "status": "ok",
            "version": VERSION,
            "uptime": round(max(0.0, time.time() - service.started_at), 1) if service.started_at else 0.0,
            "engine_running": service.running,
            "bridge_phase": service.bridge_phase,
            "bridge_ready": bool(
                service.supervisor is not None
                and service.supervisor.client is not None
                and service.supervisor.client.connected
            ),
            "mode": config.mode,
            "credentials_configured": config.has_credentials(),
            "ts": time.time(),
        }

    @app.get("/api/status")
    def status() -> dict:
        return service.status()

    # --- señales ----------------------------------------------------------
    @app.get("/api/signals")
    def signals(limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)) -> dict:
        rows = store.list_signals(limit=limit, offset=offset)
        return {"count": len(rows), "signals": rows}

    @app.get("/api/signals/{signal_id}")
    def signal_detail(signal_id: int) -> dict:
        row = store.get_signal(signal_id)
        if row is None:
            raise HTTPException(status_code=404, detail="señal no encontrada")
        return row

    @app.get("/api/stats")
    def stats() -> dict:
        return store.stats()

    @app.post("/api/signals/{signal_id}/outcome")
    def correct_outcome(signal_id: int, body: OutcomeBody) -> dict:
        """Corrige el resultado de una señal con lo que diga el broker.

        El modo papel estima el resultado con el cierre de la vela, pero el
        bróker es la fuente de verdad: si una operación se cerró distinto, se
        corrige aquí para que el historial y las estadísticas no mientan.
        """
        row = store.get_signal(signal_id)
        if row is None:
            raise HTTPException(status_code=404, detail="señal no encontrada")
        outcome = (body.outcome or "").strip().upper()
        if outcome not in {"WIN", "LOSS", "DOJI", "VOID"}:
            raise HTTPException(status_code=400, detail="outcome debe ser WIN, LOSS, DOJI o VOID")
        exit_price = body.exit_price if body.exit_price is not None else row.get("exit_price")
        entry_price = body.entry_price if body.entry_price is not None else row.get("entry_price")
        store.resolve_signal(signal_id, outcome, exit_price, time.time(), entry_price=entry_price)
        store.log_event(
            "outcome_corrected",
            {
                "id": signal_id,
                "from": row.get("outcome"),
                "to": outcome,
                "exit": exit_price,
                "reason": body.reason,
            },
        )
        return {"ok": True, "signal": store.get_signal(signal_id)}

    @app.get("/api/events")
    def events(limit: int = Query(50, ge=1, le=500)) -> dict:
        return {"events": store.recent_events(limit=limit)}

    @app.post("/api/ssid")
    def set_ssid(body: SsidBody) -> dict:
        """Inyecta a mano la sesión de Quotex (SSID) capturada en el navegador.

        Evita depender de que Cloudflare acepte el login desde el servidor: el
        usuario entra a Quotex en su navegador, copia el `session` del frame
        `authorization` y lo pega aquí. El bridge reutiliza esa sesión.
        """
        ssid = (body.ssid or "").strip()
        if len(ssid) < 10 or not all(c.isalnum() or c in "-_" for c in ssid):
            raise HTTPException(
                status_code=400, detail="SSID inválido (alfanumérico, '-' y '_')"
            )
        store.save_ssid(ssid)
        store.log_event("ssid_manual", {"len": len(ssid)})
        if service.supervisor is not None:
            # El reinicio puede tardar decenas de segundos: se hace en segundo
            # plano para no bloquear la respuesta HTTP.
            def _restart() -> None:
                # Sin forzar login: el stream arranca con el SSID nuevo.
                with contextlib.suppress(Exception):
                    service.supervisor.stop()
                    service.supervisor.ensure()

            threading.Thread(target=_restart, daemon=True).start()
        return {"ok": True, "note": "sesión guardada; el bridge la reutilizará"}

    @app.get("/api/bridge-log")
    def bridge_log(lines: int = Query(200, ge=1, le=2000)) -> dict:
        """Últimas líneas del log del bridge (por qué falló el login, etc.)."""
        path = Path(config.data_dir) / "bridge.log"
        if not path.exists():
            return {"exists": False, "lines": []}
        try:
            raw = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {"exists": True, "total": len(raw), "lines": raw[-lines:]}

    @app.get("/api/instruments")
    def instruments() -> dict:
        """Universo OTC con payout y el recorte que aplica el motor."""
        scanner = service.scanner
        if scanner is None:
            raise HTTPException(status_code=503, detail="motor no inicializado")
        try:
            rows = scanner.market.instruments()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"bróker: {exc}") from exc
        all_otc = [r for r in rows if getattr(r, "is_otc", False)]
        selected = scanner.assets()
        chosen = {i.symbol for i in selected}
        return {
            "otc_total": len(all_otc),
            "selected_count": len(selected),
            "selected": [
                {"symbol": i.symbol, "payout": i.payout, "klass": i.klass} for i in selected
            ],
            "all_otc": sorted(
                (
                    {"symbol": r.symbol, "payout": r.payout, "klass": r.klass,
                     "selected": r.symbol in chosen}
                    for r in all_otc
                ),
                key=lambda x: (-x["payout"], x["symbol"]),
            ),
        }

    @app.get("/api/chart/{asset}")
    def chart_debug(asset: str, period: int = Query(60, ge=5, le=3600)) -> dict:
        """Velas crudas del activo tal como las sirve el bróker (sólo lectura).

        Sirve para auditar una señal: comparar el precio de entrada y el cierre
        de la vela de expiración contra lo que realmente cotizó el mercado.
        """
        scanner = service.scanner
        if scanner is None:
            raise HTTPException(status_code=503, detail="motor no inicializado")
        try:
            payload = scanner.market.chart(asset, period)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"bróker: {exc}") from exc
        candles = candles_mod.parse_server_candles(payload.get("candles") or [])
        history = payload.get("history") or []
        ticks = candles_mod.rebuild_from_ticks(history, period)
        return {
            "asset": asset,
            "period": period,
            "count": len(candles),
            "candles": candles,
            # Velas reconstruidas desde los ticks de la misma respuesta: son las
            # únicas que reflejan el último minuto (las `candles` del servidor
            # llegan con minutos de retraso).
            "tick_candles": [ticks[k] for k in sorted(ticks)],
            "tick_count": len(history),
            "last_tick_ts": max(
                (float(t[0]) for t in history if isinstance(t, (list, tuple)) and t),
                default=None,
            ),
            "server_ts": time.time(),
        }

    @app.post("/api/signals/recalc")
    def recalc_signals(limit: int = Query(200, ge=1, le=1000)) -> dict:
        """Recalcula el historial con el precio real de apertura del bróker."""
        scanner = service.scanner
        if scanner is None:
            raise HTTPException(status_code=503, detail="motor no inicializado")
        changed = scanner.recalc_resolved(limit=limit)
        return {"ok": True, "changed": len(changed), "signals": changed}

    # --- ajustes ----------------------------------------------------------
    @app.get("/api/settings")
    def get_settings() -> dict:
        return config.sanitized()

    @app.put("/api/settings")
    def put_settings(body: SettingsBody) -> dict:
        apply_overrides(config, body.model_dump())
        store.set_setting("overrides", body.model_dump())
        with contextlib.suppress(OSError):
            save_settings(config)
        service._on_event("settings", {"updated": True})
        return {"ok": True, "settings": config.sanitized()}

    @app.post("/api/mode")
    def set_mode(body: ModeBody) -> dict:
        mode = (body.mode or "").strip().lower()
        if mode not in {"paper", "real"}:
            raise HTTPException(status_code=400, detail="mode debe ser 'paper' o 'real'")
        if mode == "paper":
            config.data["risk"]["mode"] = "paper"
            config.real_mode_armed = False
            service._on_event("mode", {"mode": "paper"})
            return {"ok": True, "mode": "paper", "armed": False}
        if not config.risk.get("allow_real"):
            raise HTTPException(
                status_code=409,
                detail="modo real deshabilitado: falta `risk.allow_real: true` en config.yaml",
            )
        if (body.confirm or "").strip().upper() != REAL_CONFIRMATION_TOKEN:
            raise HTTPException(
                status_code=400,
                detail=f"confirmación requerida: escribe '{REAL_CONFIRMATION_TOKEN}'",
            )
        config.data["risk"]["mode"] = "real"
        config.real_mode_armed = True
        service._on_event("mode", {"mode": "real", "armed": True})
        store.log_event("mode_real_armed", {"ts": time.time()})
        return {
            "ok": True,
            "mode": "real",
            "armed": True,
            "note": risk_mod.can_trade_real(config)[1],
        }

    # --- motor ------------------------------------------------------------
    @app.post("/api/engine/start")
    def engine_start() -> dict:
        started = service.start()
        return {
            "ok": True,
            "started": started,
            "running": service.running,
            # Cuando no arranca, la UI debe poder decir POR QUÉ.
            "reason": service.start_reason,
        }

    @app.post("/api/engine/stop")
    def engine_stop() -> dict:
        stopped = service.stop()
        return {"ok": True, "stopped": stopped, "running": service.running}

    # --- gráficos ---------------------------------------------------------
    @app.get("/api/charts/{name}")
    def chart(name: str):
        if "/" in name or "\\" in name or name.startswith(".") or ".." in name:
            raise HTTPException(status_code=400, detail="nombre inválido")
        path = (config.charts_dir / name).resolve()
        if not str(path).startswith(str(config.charts_dir.resolve())):
            raise HTTPException(status_code=400, detail="ruta inválida")
        if not path.is_file():
            raise HTTPException(status_code=404, detail="gráfico no encontrado")
        return FileResponse(path, media_type="image/png")

    # --- websocket --------------------------------------------------------
    @app.websocket("/ws")
    async def websocket(ws: WebSocket) -> None:
        await ws.accept()
        sockets.append(ws)
        await ws.send_text(json.dumps({"type": "status", "data": service.status()}, default=str))
        try:
            while True:
                try:
                    message = await asyncio.wait_for(ws.receive_text(), timeout=0.5)
                except asyncio.TimeoutError:
                    message = None
                if message is not None:
                    with contextlib.suppress(json.JSONDecodeError):
                        payload = json.loads(message)
                        if payload.get("type") == "ping":
                            await ws.send_text(json.dumps({"type": "pong", "ts": time.time()}))
        except WebSocketDisconnect:
            return
        except Exception:  # noqa: BLE001
            return
        finally:
            with contextlib.suppress(ValueError):
                sockets.remove(ws)

    async def _broadcast_loop(application: FastAPI) -> None:
        while True:
            await asyncio.sleep(0.5)
            events = service.bus.drain()
            if not events:
                continue
            for event in events:
                for socket in list(sockets):
                    with contextlib.suppress(Exception):
                        await socket.send_text(json.dumps(event, default=str))

    return app


app = create_app()
