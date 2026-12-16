"""Barrido de activos y emisión de señales (`SPEC_CONSTRUCCION.md` §4.4).

Un ciclo:

1. Pedir `instruments/list` al bridge y filtrar el universo OTC configurable.
2. Por cada activo, **una** petición de chart y cálculo sobre las 15 velas
   cerradas (RSI Cutler, DI por sumas, ADX aproximado, base por color).
3. Quedarse con el de **mayor base** que cumpla `base >= min_base` y pase la
   guarda de sanidad; empate → mayor confirmación.
4. Emitir la señal: fila en SQLite + PNG, precio de entrada = cierre de la
   última vela cerrada, entrada en la vela siguiente.
5. Resolver el resultado comparando el cierre de la vela de entrada. Mientras
   una operación siga sin resolver **no se emite otra**: una operación a la vez.

En modo papel no se envía **ninguna** orden al broker (el adaptador de
ejecución real no está implementado: ver `engine/risk.can_trade_real`).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from engine import candles as candles_mod
from engine import chart as chart_mod
from engine import indicators as ind
from engine import risk as risk_mod
from engine import scorer
from engine.market import (
    OTC_SUFFIX,
    Instrument,
    last_activity_ts,
    market_is_open,
    parse_instruments,
    select_assets,
)

Event = Callable[[str, dict], None]

# Cuántos segundos se acepta entrar en la vela siguiente a la del padre. El
# resultado no se conoce hasta que esa vela cierra, así que la G1 nace siempre
# con la vela ya empezada; estos 15 s de margen son los que se dan de cortesía
# antes de considerar que la entrada llega tarde.
GALE_MAX_LATE = 15


def _noop(kind: str, data: dict) -> None:  # pragma: no cover - por defecto
    return None


@dataclass
class Candidate:
    instrument: Instrument
    score: scorer.Score
    window: candles_mod.Window

    def summary(self) -> dict:
        return {
            "asset": self.instrument.symbol,
            "display": self.instrument.display,
            "payout": self.instrument.payout,
            **self.score.as_dict(),
        }


@dataclass
class CycleResult:
    emitted: bool
    scanned: int
    candidates: list[dict] = field(default_factory=list)
    signal: dict | None = None
    reason: str = "ok"


class Scanner:
    def __init__(
        self,
        cfg,
        store,
        market,
        on_event: Event | None = None,
        *,
        clock: Callable[[], float] = time.time,
        renderer: Callable[..., str] = chart_mod.render_signal_chart,
        should_stop: Callable[[], bool] | None = None,
        market_probe: Callable[[str], dict | None] | None = None,
        market_open_ttl: float = 300.0,
    ):
        self.cfg = cfg
        self.store = store
        self.market = market
        self.on_event = on_event or _noop
        # Permite abortar el barrido al detener el motor: recorrer 20 activos
        # contra el bróker puede tardar minutos y bloqueaba la parada.
        self.should_stop = should_stop or (lambda: False)
        self.clock = clock
        self.renderer = renderer
        # Sonda del chart del par real (sin login). Si no se inyecta, se usa
        # `market.chart` dentro de try/except (en pruebas con dobles).
        self.market_probe = market_probe
        # El estado del mercado real no cambia cada segundo: 300 s de cache
        # evitan pedir el chart de la contraparte en cada barrido.
        self.market_open_ttl = float(market_open_ttl)
        self._market_open_cache: dict[str, tuple[float, bool]] = {}
        # Símbolos reales de la última respuesta de `instruments/list`, de donde
        # sale la contraparte real de cada OTC.
        self._real_symbols: set[str] = set()

    # --- universo ---------------------------------------------------------
    def assets(self) -> list[Instrument]:
        engine_cfg = self.cfg.engine
        rows = self.market.instruments()
        instruments = parse_instruments(rows)
        # Se guardan los reales de ESTA misma respuesta: pedir la lista otra vez
        # por cada candidato sería duplicar peticiones al bridge.
        self._real_symbols = {i.symbol for i in instruments if not i.is_otc}
        return select_assets(
            instruments,
            min_payout=float(engine_cfg.get("min_payout", 0) or 0),
            max_assets=int(engine_cfg.get("max_assets", 20) or 0),
            excluded=engine_cfg.get("excluded_assets") or [],
            classes=engine_cfg.get("asset_classes") or [],
        )

    # --- evaluación -------------------------------------------------------
    def evaluate(self, instrument: Instrument) -> Candidate | None:
        period = int(self.cfg.engine.get("timeframe", 60) or 60)
        window = int(self.cfg.engine.get("window", 15) or 15)
        payload = self.market.chart(instrument.symbol, period)
        win = candles_mod.window_from_payload(payload, window=window)
        if not win.closed:
            return None
        series = candles_mod.history_series(
            win, candles_mod.parse_server_candles(payload.get("candles") or [])
        )
        adx = ind.adx_wilder(
            [c["high"] for c in series],
            [c["low"] for c in series],
            [c["close"] for c in series],
        )
        score = scorer.score_window(
            win.closed,
            adx,
            window=window,
            min_base=float(self.cfg.engine.get("min_base", scorer.MIN_BASE) or scorer.MIN_BASE),
        )
        return Candidate(instrument=instrument, score=score, window=win)

    def best_candidate(
        self, instruments: Sequence[Instrument]
    ) -> tuple[Candidate | None, list[dict], int, list[Candidate]]:
        best: Candidate | None = None
        summaries: list[dict] = []
        emit_candidates: list[Candidate] = []
        scanned = 0
        total = len(instruments)
        for index, instrument in enumerate(instruments, start=1):
            if self.should_stop():
                break
            self.on_event(
                "progress",
                {"current": index, "total": total, "asset": instrument.symbol},
            )
            try:
                candidate = self.evaluate(instrument)
            except Exception as exc:  # noqa: BLE001 - un activo roto no aborta el barrido
                self.on_event("asset_error", {"asset": instrument.symbol, "error": str(exc)})
                continue
            if candidate is None:
                continue
            scanned += 1
            summaries.append(candidate.summary())
            if candidate.score.emit:
                emit_candidates.append(candidate)
                if best is None or (candidate.score.base, candidate.score.confirmacion) > (
                    best.score.base,
                    best.score.confirmacion,
                ):
                    best = candidate
        summaries.sort(key=lambda s: (-s["base"], -s["confirmacion"], s["asset"]))
        emit_candidates.sort(
            key=lambda c: (-c.score.base, -c.score.confirmacion, c.instrument.symbol)
        )
        return best, summaries, scanned, emit_candidates

    # --- filtro de OTC con su par real abierto ----------------------------
    def _otc_counterpart(self, symbol: str) -> str | None:
        """Símbolo real de un OTC (`EURUSD_otc` → `EURUSD`) si existe.

        Se preservan las mayúsculas: el listado del bróker trae los reales sin
        sufijo y los OTC con `_otc`. Un OTC sin contraparte real (crypto,
        exóticos como `USDBDT_otc`) devuelve `None` y nunca se filtra.
        """
        if not isinstance(symbol, str) or not symbol.lower().endswith(OTC_SUFFIX):
            return None
        real = symbol[: -len(OTC_SUFFIX)]
        if not real or real not in self._real_symbols:
            return None
        return real

    def _real_market_open(self, real_symbol: str) -> bool:
        """True si el par real tiene actividad reciente (mercado abierto).

        La frescura del chart es la única señal disponible (el listado no trae
        flag de abierto). Se consulta con cache para no pedir el chart real en
        cada barrido; sin datos o con la sonda fallando se considera CERRADO y
        el OTC se permite, que es lo conservador.
        """
        now = self.clock()
        cached = self._market_open_cache.get(real_symbol)
        if cached is not None and 0 <= now - cached[0] < self.market_open_ttl:
            return cached[1]

        payload = None
        error = ""
        try:
            if self.market_probe is not None:
                payload = self.market_probe(real_symbol)
            else:
                period = int(self.cfg.engine.get("timeframe", 60) or 60)
                payload = self.market.chart(real_symbol, period)
        except Exception as exc:  # noqa: BLE001 - la sonda no tumba el barrido
            payload = None
            error = str(exc)
        if not isinstance(payload, dict) or not payload:
            self.on_event(
                "market_probe_error",
                {"asset": real_symbol, "error": error or "sin datos"},
            )
            is_open = False
        else:
            # Los ticks en vivo son casi inmediatos: 120 s de margen. Las velas
            # del servidor llegan 3-5 min tarde, así que cuando la única señal
            # son velas se da 240 s (si no, un par abierto con el chart del
            # servidor aún sin la última vela parecería cerrado).
            has_ticks = any(
                candles_mod.tick_time(tick) is not None
                for tick in (payload.get("history") or [])
            )
            max_age = 120.0 if has_ticks else 240.0
            is_open = market_is_open(now, last_activity_ts(payload), max_age=max_age)
        self._market_open_cache[real_symbol] = (now, is_open)
        return is_open

    # --- ciclo ------------------------------------------------------------
    def cycle(self) -> CycleResult:
        # Una operación a la vez. Antes se emitía una señal nueva cada minuto
        # aunque hubiera una pendiente: la G1 se creaba pero nunca era la
        # operación accionable (siempre había una recién emitida por encima), y
        # el ciclo quedaba abierto con la martingala sin ejecutar.
        pending = self.store.pending_signals()
        if pending:
            self.on_event(
                "phase",
                {
                    "phase": "waiting",
                    "reason": "operacion_pendiente",
                    "asset": pending[0].get("asset"),
                },
            )
            return CycleResult(emitted=False, scanned=0, reason="operacion_pendiente")

        self.on_event("phase", {"phase": "searching"})
        instruments = self.assets()
        if not instruments:
            return CycleResult(emitted=False, scanned=0, reason="sin_activos")

        today = self.store.day_signals(risk_mod.day_start(self.clock()))
        decision = risk_mod.evaluate(self.cfg, today)
        if not decision.allowed:
            self.on_event("phase", {"phase": "idle", "reason": decision.reason})
            return CycleResult(emitted=False, scanned=0, reason=decision.reason)

        self.on_event("phase", {"phase": "analyzing", "total": len(instruments)})
        best, summaries, scanned, ranked = self.best_candidate(instruments)
        if best is None:
            self.on_event("phase", {"phase": "idle", "reason": "sin_candidato"})
            return CycleResult(
                emitted=False, scanned=scanned, candidates=summaries, reason="sin_candidato"
            )

        # Un OTC cuya contraparte real está cotizando se descarta y se pasa al
        # siguiente candidato: el activo no se cambia, se elige otro.
        chosen: Candidate | None = None
        for candidate in ranked:
            symbol = candidate.instrument.symbol
            real = self._otc_counterpart(symbol)
            if real is not None and self._real_market_open(real):
                skipped = {
                    "asset": symbol,
                    "reason": "mercado_abierto",
                    "real": real,
                }
                self.on_event("asset_skipped", skipped)
                self.store.log_event("asset_skipped", skipped)
                continue
            chosen = candidate
            break
        if chosen is None:
            self.on_event("phase", {"phase": "idle", "reason": "mercado_abierto"})
            return CycleResult(
                emitted=False,
                scanned=scanned,
                candidates=summaries,
                reason="mercado_abierto",
            )

        self.on_event("phase", {"phase": "confirming", "asset": chosen.instrument.symbol})
        signal = self.emit(chosen, decision)
        if signal is None:
            return CycleResult(
                emitted=False, scanned=scanned, candidates=summaries, reason="sin_tiempo_entrada"
            )
        return CycleResult(
            emitted=True,
            scanned=scanned,
            candidates=summaries,
            signal=signal,
            reason="emitida",
        )

    def emit(self, candidate: Candidate, decision: risk_mod.RiskDecision) -> dict:
        asset = candidate.instrument
        score = candidate.score
        now = self.clock()
        entry_price = candidate.window.last_close
        entry_ts, entry_time = candles_mod.next_entry_ts(
            candidate.window.forming["from"] if candidate.window.forming else None,
            now,
        )
        if entry_ts is None:
            self.on_event("phase", {"phase": "idle", "reason": "sin_tiempo_entrada"})
            return None
        chart_series = list(candidate.window.closed)
        if candidate.window.forming:
            chart_series.append(candidate.window.forming)
        filename = chart_mod.chart_filename(asset.symbol, now)
        chart_path = Path(self.cfg.charts_dir) / filename
        try:
            self.renderer(
                chart_series,
                asset=asset.symbol,
                display=asset.display,
                direction=score.direction,
                confirmacion=score.confirmacion,
                entry_price=entry_price or 0.0,
                out_path=str(chart_path),
                timeframe=f"M{int(self.cfg.engine.get('timeframe', 60) or 60) // 60 or 1}",
                adx_note="ADX aprox." if score.adx_approx else None,
                title_suffix=f"payout {asset.payout:g}%",
            )
            chart_name = chart_path.name
        except Exception as exc:  # noqa: BLE001 - sin PNG la señal sigue siendo válida
            self.on_event("chart_error", {"asset": asset.symbol, "error": str(exc)})
            chart_name = ""

        record = {
            "created_at": now,
            "asset": asset.symbol,
            "display": asset.display,
            "direction": score.direction,
            "base": round(score.base, 2),
            "confirmacion": round(score.confirmacion, 2),
            "rsi": None if score.rsi is None else round(score.rsi, 2),
            "adx": None if score.adx is None else round(score.adx, 2),
            "adx_approx": 1 if score.adx_approx else 0,
            "plus_di": None if score.plus_di is None else round(score.plus_di, 2),
            "minus_di": None if score.minus_di is None else round(score.minus_di, 2),
            "adx_ok": 1 if score.adx_ok else 0,
            "rsi_ok": 1 if score.rsi_ok else 0,
            "entry_price": entry_price,
            "entry_ts": entry_ts,
            "entry_time": entry_time,
            "chart_path": chart_name,
            # El barrido emite SIEMPRE la entrada base: la escalera de martingala
            # la lleva sólo la G1 (`_apply_martingale`). Si se grabara aquí el
            # nivel de `risk.evaluate` (que cuenta las pérdidas consecutivas de
            # toda la sesión), tras LOSS+LOSS la siguiente señal nacería marcada
            # G1 al doble y la G1 real volvería a doblar (4x), saltándose
            # `martingale_levels`.
            "level": 0,
            "amount": float(self.cfg.risk.get("entry_amount", 1.0) or 1.0),
            "status": "pending",
            "mode": decision.mode,
            "reason": f"payout={asset.payout:g}",
            "notes": "; ".join(score.warnings) if score.warnings else "",
        }
        signal_id = self.store.add_signal(record)
        record["id"] = signal_id
        self.store.log_event("signal", {k: record[k] for k in ("id", "asset", "direction", "confirmacion")})
        self.on_event("signal", record)
        if decision.mode == "real":
            # Nunca se envía orden: el protocolo de ejecución no está verificado.
            self.store.log_event(
                "execution_blocked",
                {"id": signal_id, "reason": risk_mod.can_trade_real(self.cfg)[1]},
            )
        return record

    # --- resultados -------------------------------------------------------
    @staticmethod
    def outcome(direction: str, entry_price: float | None, close_price: float | None) -> str:
        if entry_price is None or close_price is None:
            return "UNKNOWN"
        if abs(close_price - entry_price) < 1e-12:
            return "DOJI"
        if direction == "CALL":
            return "WIN" if close_price > entry_price else "LOSS"
        return "WIN" if close_price < entry_price else "LOSS"

    def resolve_pending(self, now: float | None = None) -> list[dict]:
        now = self.clock() if now is None else now
        period = int(self.cfg.engine.get("timeframe", 60) or 60)
        # Margen tras el cierre: si se consulta en el instante exacto, el servidor
        # puede devolver la vela con un cierre todavía parcial. Se espera un poco
        # para leer el cierre definitivo.
        grace = float(self.cfg.engine.get("resolve_grace", 20) or 20)
        # Si en este plazo no se pudo resolver, se marca `unresolved` en vez de
        # dejarla `pending` eternamente contaminando el historial.
        give_up = float(self.cfg.engine.get("resolve_give_up", 900) or 900)
        resolved: list[dict] = []
        for signal in self.store.pending_signals():
            entry_ts = signal.get("entry_ts")
            # La vela de la operación tiene que haber cerrado (+1 s para no leer
            # un cierre todavía parcial). El margen `resolve_grace` se aplica más
            # abajo y SÓLO cuando hay que esperar a las velas del servidor.
            if not entry_ts or now < float(entry_ts) + period + 1:
                continue
            try:
                payload = self.market.chart(signal["asset"], period)
            except Exception as exc:  # noqa: BLE001
                self.on_event("resolve_error", {"id": signal["id"], "error": str(exc)})
                if now > float(entry_ts) + give_up:
                    self.store.mark_unresolved(int(signal["id"]), f"sin datos: {exc}", now)
                continue
            series = candles_mod.parse_server_candles(payload.get("candles") or [])
            history = payload.get("history") or []
            # Ticks en vivo del bridge (~1 s de retraso): permiten cerrar la
            # operación al instante en vez de esperar 3-5 min a que el servidor
            # publique la vela.
            try:
                live = self.market.ticks(signal["asset"])
            except Exception:  # noqa: BLE001
                live = []
            if live:
                history = list(live) + list(history)
            ticks = candles_mod.rebuild_from_ticks(history)
            # `tick_time` acepta los ticks de 2 elementos `[ts, price]` del
            # buffer en vivo del bridge (antes se descartaban) y también los de
            # 3/4 con el activo delante, donde `float(t[0])` no era el timestamp.
            tick_times = [
                ts for ts in (candles_mod.tick_time(t) for t in history) if ts is not None
            ]
            last_tick_ts = max(tick_times, default=0.0)
            # Último tick DENTRO de la vela de la operación. Que existan ticks
            # posteriores no basta: pueden pertenecer ya al minuto siguiente y
            # la vela quedaría a medias (su "cierre" sería un tick intermedio).
            last_in_candle = max(
                (ts for ts in tick_times if int(ts // period * period) == int(entry_ts)),
                default=0.0,
            )
            server_by_from: dict[int, dict] = {c["from"]: c for c in series}
            # Dos fuentes posibles y NO se mezclan:
            #  - ticks en vivo: ~1 s de retraso, pero sólo valen si el minuto
            #    está completo (último tick a menos de 6 s del cierre).
            #  - velas del servidor: autoritativas, pero llegan 3-5 min tarde.
            # Se elige una para la entrada Y el cierre; antes se cogía el cierre
            # de una y la apertura de otra y el resultado se invertía.
            ticks_ready = (
                last_tick_ts > float(entry_ts) + period
                and last_in_candle >= float(entry_ts) + period - 6
            )
            # Con los ticks en vivo cubriendo el minuto se resuelve en cuanto
            # cierra la vela. El margen `resolve_grace` sólo hace falta para la
            # fuente servidor: ahí sí puede venir un cierre parcial, y esperar
            # 8 s de más dejaba a la G1 naciendo con su vela ya empezada.
            if not ticks_ready and now < float(entry_ts) + period + grace:
                continue
            candle = None
            prev = None
            source = ""
            if ticks_ready:
                candle = ticks.get(int(entry_ts))
                prev = ticks.get(int(entry_ts) - period)
                source = "ticks"
            if candle is None or prev is None:
                candle = server_by_from.get(int(entry_ts))
                prev = server_by_from.get(int(entry_ts) - period)
                source = "server"
            if candle is None or prev is None:
                if now > float(entry_ts) + give_up:
                    self.store.log_event(
                        "resolve_missing", {"id": signal["id"], "entry_ts": int(entry_ts)}
                    )
                    self.store.mark_unresolved(
                        int(signal["id"]), "vela de expiración no disponible", now
                    )
                continue
            entry_ref = prev["close"]
            result = self.outcome(signal["direction"], entry_ref, candle["close"])
            self.store.resolve_signal(
                int(signal["id"]), result, candle["close"], now, entry_price=entry_ref
            )
            updated = dict(signal)
            updated.update(
                {
                    "status": "resolved",
                    "outcome": result,
                    "exit_price": candle["close"],
                    "entry_ref": entry_ref,
                    "entry_price": entry_ref,
                }
            )
            resolved.append(updated)
            self.store.log_event(
                "outcome",
                {
                    "id": signal["id"],
                    "outcome": result,
                    "entry": entry_ref,
                    "exit": candle["close"],
                    # La fuente real de la vela, no dónde apareció el minuto: con
                    # ticks completos el servidor también puede tener esa vela (a
                    # medias) y el log mentía sobre el origen del resultado.
                    "source": source,
                },
            )
            self.on_event("outcome", updated)
            self._apply_martingale(signal, result)
        return resolved

    def _apply_martingale(self, signal: dict, result: str) -> None:
        """Cierra el ciclo de la señal: G1 sólo si la entrada perdió.

        Del Rey consolida hasta G1: si la entrada gana, el ciclo termina ahí y
        **no** se abre martingala; si pierde, se dobla en la vela siguiente y el
        ciclo se cierra con el resultado de esa segunda operación.
        """
        level = int(signal.get("level") or 0)
        signal_id = int(signal["id"])
        parent = signal.get("parent_id")

        if level > 0:
            # Es la martingala: cierra el ciclo de la señal padre.
            target = int(parent) if parent else signal_id
            cycle = "WIN_GALE" if result == "WIN" else "LOSS"
            self.store.set_cycle_outcome(target, cycle)
            self.on_event(
                "cycle_closed", {"id": target, "gale": signal_id, "cycle": cycle}
            )
            return

        if result == "WIN":
            self.store.set_cycle_outcome(signal_id, "WIN")
            self.on_event("cycle_closed", {"id": signal_id, "cycle": "WIN"})
            return
        if result != "LOSS":
            self.store.set_cycle_outcome(signal_id, result)
            return

        levels = int(self.cfg.risk.get("martingale_levels", 0) or 0)
        # `level + 1` es el nivel de la G1 que se va a crear: con
        # `martingale_levels: 1` sólo cabe una martingala y el ciclo se cierra.
        if not self.cfg.risk.get("martingale", False) or levels < 1 or level + 1 > levels:
            self.store.set_cycle_outcome(signal_id, "LOSS")
            self.on_event("cycle_closed", {"id": signal_id, "cycle": "LOSS"})
            return

        multiplier = float(self.cfg.risk.get("martingale_multiplier", 2.0) or 2.0)
        # El importe se calcula desde la entrada BASE y el nivel, no desde el
        # importe del padre: el padre pudo grabarse ya doblado y la G1 volvería
        # a doblar (4x en lugar de 2x).
        entry_amount = float(self.cfg.risk.get("entry_amount", 1.0) or 1.0)
        amount = round(entry_amount * multiplier ** (level + 1), 2)

        # Vela de la G1: la siguiente a la del padre. El resultado se conoce al
        # cerrar su vela, así que la G1 nace con esa vela ya empezada; se acepta
        # mientras no hayan pasado más de `GALE_MAX_LATE` segundos de su inicio.
        # Si la resolución llega más tarde (lo normal cuando hay que esperar a las
        # velas del servidor), se salta a la siguiente alineada al minuto con al
        # menos 5 s de antelación, en vez de operar sobre una vela en curso.
        now = self.clock()
        parent_entry = float(signal["entry_ts"])
        gale_entry_ts = int(parent_entry) + 60
        delayed = now > gale_entry_ts + GALE_MAX_LATE
        if delayed:
            gale_entry_ts, _ = candles_mod.next_entry_ts(None, now)
            if gale_entry_ts - now < 5:
                gale_entry_ts += 60
        entry_time = time.strftime("%H:%M", time.gmtime(gale_entry_ts))
        gale = {
            "created_at": now,
            "asset": signal["asset"],
            "display": signal.get("display"),
            "direction": signal["direction"],
            "base": signal.get("base"),
            "confirmacion": signal.get("confirmacion"),
            "rsi": signal.get("rsi"),
            "adx": signal.get("adx"),
            "adx_approx": signal.get("adx_approx"),
            "plus_di": signal.get("plus_di"),
            "minus_di": signal.get("minus_di"),
            "adx_ok": signal.get("adx_ok"),
            "rsi_ok": signal.get("rsi_ok"),
            "entry_price": None,
            "entry_ts": gale_entry_ts,
            "entry_time": entry_time,
            "chart_path": signal.get("chart_path"),
            "level": 1,
            "amount": amount,
            "status": "pending",
            "mode": signal.get("mode", "paper"),
            "reason": f"gale de {signal_id}",
            "parent_id": signal_id,
            "notes": "martingala G1",
        }
        gale_id = self.store.add_signal(gale)
        self.store.log_event(
            "gale_created",
            {"parent": signal_id, "gale": gale_id, "amount": gale["amount"],
             "entry_ts": gale["entry_ts"]},
        )
        if delayed:
            # Se deja constancia de por qué la G1 no entró en la vela inmediata.
            self.store.log_event(
                "gale_delayed",
                {"parent": signal_id, "gale": gale_id, "entry_ts": gale["entry_ts"]},
            )
        self.on_event("gale_created", {"parent": signal_id, "gale": gale_id})
        gale["id"] = gale_id
        return

    def recalc_resolved(self, limit: int = 200) -> list[dict]:
        """Recalcula resultados ya guardados con el precio real de apertura.

        Las señales resueltas antes del arreglo comparaban el cierre contra el
        precio de dos velas atrás (`last_close`), lo que invertía resultados
        cuando el movimiento era pequeño. Aquí se rehace la cuenta con el cierre
        de la vela inmediatamente anterior a la operación, que es el precio al
        que realmente se abre.
        """
        period = int(self.cfg.engine.get("timeframe", 60) or 60)
        changed: list[dict] = []
        for signal in self.store.resolved_signals(limit=limit):
            entry_ts = signal.get("entry_ts")
            if not entry_ts:
                continue
            try:
                payload = self.market.chart(signal["asset"], period)
            except Exception:  # noqa: BLE001 - se deja como está si el bróker no responde
                continue
            series = candles_mod.parse_server_candles(payload.get("candles") or [])
            rows = {c["from"]: c for c in series}
            candle = rows.get(int(entry_ts))
            prev = rows.get(int(entry_ts) - period)
            if candle is None or prev is None:
                continue
            entry_ref = prev["close"]
            result = self.outcome(signal["direction"], entry_ref, candle["close"])
            if (
                result == signal.get("outcome")
                and abs(float(signal.get("entry_price") or 0) - float(entry_ref)) < 1e-12
            ):
                continue
            before = signal.get("outcome")
            self.store.resolve_signal(
                int(signal["id"]), result, candle["close"], entry_price=entry_ref
            )
            self.store.log_event(
                "outcome_recalculated",
                {
                    "id": signal["id"],
                    "from": before,
                    "to": result,
                    "entry_before": signal.get("entry_price"),
                    "entry_now": entry_ref,
                    "exit": candle["close"],
                },
            )
            updated = dict(signal)
            updated.update({"outcome": result, "entry_price": entry_ref, "exit_price": candle["close"]})
            changed.append(updated)
        return changed

    def reconcile_recent(self, minutes: float = 20) -> list[dict]:
        """Repasa las señales resueltas hace poco por si el servidor consolidó
        las velas después de haberlas leído.

        Quotex no publica el cierre definitivo de una vela en el instante en que
        termina: minutos más tarde puede corregirlo. Este repaso garantiza que el
        historial termine reflejando el cierre consolidado.
        """
        period = int(self.cfg.engine.get("timeframe", 60) or 60)
        now = self.clock()
        cutoff = now - float(minutes) * 60
        changed: list[dict] = []
        for signal in self.store.resolved_signals(limit=100):
            resolved_at = signal.get("resolved_at") or 0
            if float(resolved_at) < cutoff:
                continue
            entry_ts = signal.get("entry_ts")
            if not entry_ts:
                continue
            try:
                payload = self.market.chart(signal["asset"], period)
            except Exception:  # noqa: BLE001
                continue
            rows = {c["from"]: c for c in candles_mod.parse_server_candles(payload.get("candles") or [])}
            candle = rows.get(int(entry_ts))
            prev = rows.get(int(entry_ts) - period)
            if candle is None or prev is None:
                continue
            entry_ref = prev["close"]
            result = self.outcome(signal["direction"], entry_ref, candle["close"])
            if (
                result == signal.get("outcome")
                and abs(float(signal.get("entry_price") or 0) - float(entry_ref)) < 1e-9
                and abs(float(signal.get("exit_price") or 0) - float(candle["close"])) < 1e-9
            ):
                continue
            self.store.resolve_signal(
                int(signal["id"]), result, candle["close"], entry_price=entry_ref
            )
            self.store.log_event(
                "outcome_reconciled",
                {
                    "id": signal["id"],
                    "from": signal.get("outcome"),
                    "to": result,
                    "entry_before": signal.get("entry_price"),
                    "entry_now": entry_ref,
                    "exit_before": signal.get("exit_price"),
                    "exit_now": candle["close"],
                },
            )
            updated = dict(signal)
            updated.update({"outcome": result, "entry_price": entry_ref, "exit_price": candle["close"]})
            changed.append(updated)
        return changed
