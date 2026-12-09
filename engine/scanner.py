"""Barrido de activos y emisión de señales (`SPEC_CONSTRUCCION.md` §4.4).

Un ciclo:

1. Pedir `instruments/list` al bridge y filtrar el universo OTC configurable.
2. Por cada activo, **una** petición de chart y cálculo sobre las 15 velas
   cerradas (RSI Cutler, DI por sumas, ADX aproximado, base por color).
3. Quedarse con el de **mayor base** que cumpla `base >= min_base` y pase la
   guarda de sanidad; empate → mayor confirmación.
4. Emitir la señal: fila en SQLite + PNG, precio de entrada = cierre de la
   última vela cerrada, entrada en la vela siguiente.
5. Resolver el resultado comparando el cierre de la vela de entrada.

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
from engine.market import Instrument, parse_instruments, select_assets

Event = Callable[[str, dict], None]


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
    ):
        self.cfg = cfg
        self.store = store
        self.market = market
        self.on_event = on_event or _noop
        self.clock = clock
        self.renderer = renderer

    # --- universo ---------------------------------------------------------
    def assets(self) -> list[Instrument]:
        engine_cfg = self.cfg.engine
        rows = self.market.instruments()
        instruments = parse_instruments(rows)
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

    def best_candidate(self, instruments: Sequence[Instrument]) -> tuple[Candidate | None, list[dict], int]:
        best: Candidate | None = None
        summaries: list[dict] = []
        scanned = 0
        total = len(instruments)
        for index, instrument in enumerate(instruments, start=1):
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
                if best is None or (candidate.score.base, candidate.score.confirmacion) > (
                    best.score.base,
                    best.score.confirmacion,
                ):
                    best = candidate
        summaries.sort(key=lambda s: (-s["base"], -s["confirmacion"], s["asset"]))
        return best, summaries, scanned

    # --- ciclo ------------------------------------------------------------
    def cycle(self) -> CycleResult:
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
        best, summaries, scanned = self.best_candidate(instruments)
        if best is None:
            self.on_event("phase", {"phase": "idle", "reason": "sin_candidato"})
            return CycleResult(
                emitted=False, scanned=scanned, candidates=summaries, reason="sin_candidato"
            )

        self.on_event("phase", {"phase": "confirming", "asset": best.instrument.symbol})
        signal = self.emit(best, decision)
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
            "level": decision.level,
            "amount": decision.amount,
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
            if not entry_ts or now < float(entry_ts) + period + grace:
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
            ticks = candles_mod.rebuild_from_ticks(history)
            last_tick_ts = max(
                (float(t[0]) for t in history if isinstance(t, (list, tuple)) and t),
                default=0.0,
            )
            # Último tick DENTRO de la vela de la operación. Que existan ticks
            # posteriores no basta: pueden pertenecer ya al minuto siguiente y
            # la vela quedaría a medias (su "cierre" sería un tick intermedio).
            last_in_candle = max(
                (
                    float(t[0])
                    for t in history
                    if isinstance(t, (list, tuple))
                    and t
                    and int(float(t[0]) // period * period) == int(entry_ts)
                ),
                default=0.0,
            )
            # Para resolver, la vela ya está CERRADA y el cierre autoritativo es el
            # del servidor. El `history` de ticks puede venir truncado y su último
            # tick no coincide con el cierre real: si se le deja pisar al servidor
            # se inventan DOJI y se invierten resultados (medido: 11% de las velas
            # diferían). Por eso aquí el servidor tiene prioridad y los ticks sólo
            # sirven de respaldo cuando el servidor no tiene esa vela.
            server_by_from: dict[int, dict] = {c["from"]: c for c in series}
            # Quotex publica las velas cerradas con varios minutos de retraso
            # (medido: hasta 4 velas por detrás del presente). Si se espera a
            # `candles`, la señal queda "pendiente" 4-5 minutos.
            #
            # Los ticks de la misma respuesta sí son actuales, pero sólo son
            # fiables si YA cubren el minuto completo: dentro del minuto su
            # último tick no es el cierre y luego el resultado cambia. Por eso se
            # usan únicamente cuando hay ticks posteriores al cierre de la vela.
            candle = server_by_from.get(int(entry_ts))
            ticks_cover = (
                last_tick_ts > float(entry_ts) + period
                and last_in_candle >= float(entry_ts) + period - 6
            )
            using_ticks = False
            if candle is None and ticks_cover:
                candle = ticks.get(int(entry_ts))
                using_ticks = True
            if candle is None:
                if now > float(entry_ts) + give_up:
                    self.store.log_event(
                        "resolve_missing", {"id": signal["id"], "entry_ts": int(entry_ts)}
                    )
                    self.store.mark_unresolved(
                        int(signal["id"]), "vela de expiración no disponible", now
                    )
                continue
            # Precio de entrada de referencia, de la MISMA fuente que el cierre,
            # para que la comparación no mezcle un close de ticks con uno de servidor.
            entry_ref = signal.get("entry_price")
            # Entrada y cierre deben venir de la MISMA fuente: mezclar el cierre
            # de ticks con la apertura del servidor inventa diferencias de varios
            # pips y puede invertir el resultado (CHFJPY 19:21: 187.001 vs 187.008).
            prev = server_by_from.get(int(entry_ts) - period)
            if (using_ticks or prev is None) and ticks_cover:
                prev = ticks.get(int(entry_ts) - period)
            if using_ticks and prev is None:
                # El cierre vino de ticks pero falta la apertura en la misma
                # fuente: mejor esperar a que el servidor publique la vela que
                # comparar contra el precio de emisión (otra fuente distinta).
                continue
            if prev is not None and prev.get("close") is not None:
                entry_ref = prev["close"]
            if (
                signal.get("entry_price") is not None
                and entry_ref is not None
                and abs(float(entry_ref) - float(signal["entry_price"])) > 0
            ):
                self.store.log_event(
                    "entry_price_corrected",
                    {
                        "id": signal["id"],
                        "stored": signal["entry_price"],
                        "server": entry_ref,
                    },
                )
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
                    "source": "server" if int(entry_ts) in server_by_from else "ticks",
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
        if not self.cfg.risk.get("martingale", False) or levels < 1:
            self.store.set_cycle_outcome(signal_id, "LOSS")
            self.on_event("cycle_closed", {"id": signal_id, "cycle": "LOSS"})
            return

        multiplier = float(self.cfg.risk.get("martingale_multiplier", 2.0) or 2.0)
        amount = float(signal.get("amount") or self.cfg.risk.get("entry_amount", 1.0) or 1.0)
        gale = {
            "created_at": self.clock(),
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
            "entry_ts": int(signal["entry_ts"]) + 60,
            "entry_time": signal.get("entry_time"),
            "chart_path": signal.get("chart_path"),
            "level": 1,
            "amount": round(amount * multiplier, 2),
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
