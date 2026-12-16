"""Tests del escáner: emisión, rechazos, gráfico y resolución de resultados.

Usan un `FakeMarket` (sin red ni navegador) que devuelve payloads con la misma
forma que `chart_notification/get` de Quotex.
"""

from __future__ import annotations

import copy
import json
import time

import pytest

from app.store import Store
from engine import scanner as scanner_mod
from engine.config import Config, DEFAULTS
from engine.scanner import Scanner


BASE_TS = 1_796_000_000 - (1_796_000_000 % 60)


def make_candle(from_: int, open_: float, close: float) -> dict:
    return {
        "from": from_,
        "open": open_,
        "close": close,
        "high": max(open_, close) + 0.1,
        "low": min(open_, close) - 0.1,
        "volume": 1.0,
        "to": from_ + 59,
    }


def pattern(green: int, red: int, gray: int = 0):
    """15 velas cerradas + 1 en formación con el patrón de colores pedido."""
    candles = []
    price = 100.0
    for i in range(green + red + gray + 1):
        open_ = price
        if i < green:
            close = open_ + 0.5
        elif i < green + red:
            close = open_ - 0.5
        else:
            close = open_
        candles.append(make_candle(BASE_TS + i * 60, open_, close))
        price = close
    return candles


def payload_from(candles: list[dict], pad: int = 12) -> dict:
    """Payload tipo Quotex: `candles` (más nueva primero) + ticks de los últimos minutos."""
    older = []
    first = candles[0]
    price = first["open"]
    for i in range(pad, 0, -1):
        older.append(make_candle(first["from"] - i * 60, price, price))
    all_candles = older + candles

    rows = []
    for candle in reversed(all_candles):
        rows.append(
            [
                candle["from"],
                candle["open"],
                candle["close"],
                candle["high"],
                candle["low"],
                candle["volume"],
                candle["to"],
            ]
        )

    history = []
    for candle in candles[-11:]:
        for offset, price_point in ((1, candle["open"]), (20, candle["high"]), (40, candle["low"]), (59, candle["close"])):
            history.append([candle["from"] + offset, price_point, 0])
    return {"asset": "TEST_otc", "period": 60, "candles": rows, "history": history}


INSTRUMENT_ROW = [1, "TEST_otc", "TEST (OTC)", "currency", 3, 80, 60, 30, 3, 1, 0, 0, [], 0]
OTHER_ROW = [2, "SLOW_otc", "SLOW (OTC)", "currency", 3, 78, 60, 30, 3, 1, 0, 0, [], 0]
EURUSD_ROW = [3, "EURUSD", "EUR/USD", "currency", 2, 85, 60, 30, 3, 1, 0, 0, [], 0]
EURUSD_OTC_ROW = [4, "EURUSD_otc", "EUR/USD (OTC)", "currency", 2, 82, 60, 30, 3, 1, 0, 0, [], 0]
BTCUSD_OTC_ROW = [5, "BTCUSD_otc", "BTC/USD (OTC)", "cryptocurrency", 4, 79, 60, 30, 3, 1, 0, 0, [], 0]


class FakeMarket:
    def __init__(self, payloads: dict[str, dict], instruments=None):
        self.payloads = payloads
        self._instruments = [INSTRUMENT_ROW] if instruments is None else instruments
        self.chart_calls: list[str] = []
        self.fail_assets: set[str] = set()
        # Buffer en vivo del bridge: ticks `[ts, price]` (formato de `liveTicks`).
        self.live_ticks: dict[str, list] = {}

    def instruments(self):
        return self._instruments

    def chart(self, asset: str, period: int = 60):
        self.chart_calls.append(asset)
        if asset in self.fail_assets:
            raise RuntimeError(f"bridge caído para {asset}")
        return copy.deepcopy(self.payloads[asset])

    def ticks(self, asset: str):
        return copy.deepcopy(self.live_ticks.get(asset, []))


def make_scanner(
    tmp_path, payloads, *, clock_time=None, instruments=None, overrides=None, market_probe=None
):
    data = copy.deepcopy(DEFAULTS)
    data["app"]["charts_dir"] = str(tmp_path / "charts")
    data["app"]["data_dir"] = str(tmp_path / "data")
    data["engine"]["max_assets"] = 10
    for section, values in (overrides or {}).items():
        data[section].update(values)
    cfg = Config(data=data)
    cfg.charts_dir.mkdir(parents=True, exist_ok=True)
    store = Store(tmp_path / "data" / "test.db")
    market = FakeMarket(payloads, instruments)
    now = [clock_time if clock_time is not None else float(BASE_TS + 15 * 60 + 5)]
    events: list[tuple[str, dict]] = []
    scanner = Scanner(
        cfg,
        store,
        market,
        on_event=lambda kind, payload: events.append((kind, payload)),
        clock=lambda: now[0],
        market_probe=market_probe,
    )
    return scanner, store, market, events, now


def test_cycle_emits_signal_with_chart(tmp_path):
    candles = pattern(11, 4)
    payloads = {"TEST_otc": payload_from(candles)}
    scanner, store, market, events, now = make_scanner(tmp_path, payloads)

    result = scanner.cycle()

    assert result.emitted is True
    assert result.scanned == 1
    signal = result.signal
    assert signal["asset"] == "TEST_otc"
    assert signal["direction"] == "CALL"
    assert signal["base"] == pytest.approx(73.33, abs=0.01)
    assert signal["confirmacion"] == pytest.approx(78.33, abs=0.01)
    assert signal["status"] == "pending"
    assert signal["mode"] == "paper"
    assert signal["amount"] == 1.0

    # Fila en SQLite y PNG en disco
    row = store.get_signal(signal["id"])
    assert row is not None and row["status"] == "pending"
    chart_path = tmp_path / "charts" / signal["chart_path"]
    assert chart_path.is_file()
    assert chart_path.stat().st_size > 1000
    assert chart_path.name.startswith("chart_TEST_otc_")

    kinds = [kind for kind, _ in events]
    assert "signal" in kinds
    assert "progress" in kinds


def test_cycle_picks_highest_base(tmp_path):
    strong = pattern(13, 2)   # 86.67
    weak = pattern(10, 5)     # 66.67
    payloads = {"TEST_otc": payload_from(weak), "SLOW_otc": payload_from(strong)}
    scanner, store, market, _, _ = make_scanner(
        tmp_path, payloads, instruments=[INSTRUMENT_ROW, OTHER_ROW]
    )
    result = scanner.cycle()
    assert result.emitted is True
    assert result.signal["asset"] == "SLOW_otc"
    assert result.signal["base"] == pytest.approx(86.67, abs=0.01)
    assert result.scanned == 2


def test_cycle_without_candidates_does_not_emit(tmp_path):
    payloads = {"TEST_otc": payload_from(pattern(9, 6))}  # 60 % < 66.67
    scanner, store, _, _, _ = make_scanner(tmp_path, payloads)
    result = scanner.cycle()
    assert result.emitted is False
    assert result.reason == "sin_candidato"
    assert store.list_signals() == []


def test_cycle_skips_broken_asset(tmp_path):
    payloads = {"TEST_otc": payload_from(pattern(12, 3)), "SLOW_otc": payload_from(pattern(12, 3))}
    scanner, store, market, events, _ = make_scanner(
        tmp_path, payloads, instruments=[INSTRUMENT_ROW, OTHER_ROW]
    )
    market.fail_assets.add("TEST_otc")
    result = scanner.cycle()
    assert result.emitted is True
    assert result.signal["asset"] == "SLOW_otc"
    assert any(kind == "asset_error" for kind, _ in events)


def test_cycle_respects_risk_limits(tmp_path):
    payloads = {"TEST_otc": payload_from(pattern(12, 3))}
    scanner, store, _, _, _ = make_scanner(
        tmp_path, payloads, overrides={"risk": {"max_ops_per_day": 1}}
    )
    # Resuelta a propósito: con una pendiente el ciclo ni barre (una operación a
    # la vez), así que aquí se prueba el corte por número de operaciones.
    store.add_signal({"asset": "X_otc", "direction": "CALL", "base": 70, "confirmacion": 75, "created_at": time.time(), "status": "resolved"})
    result = scanner.cycle()
    assert result.emitted is False
    assert result.reason == "limite_operaciones_dia"


def test_cycle_without_assets(tmp_path):
    scanner, _, _, _, _ = make_scanner(tmp_path, {}, instruments=[])
    result = scanner.cycle()
    assert result.emitted is False
    assert result.reason == "sin_activos"


def test_cycle_no_emite_si_hay_una_operacion_pendiente(tmp_path):
    """Una operación a la vez: con una pendiente no se barre ni se emite."""
    payloads = {"TEST_otc": payload_from(pattern(12, 3))}
    scanner, store, market, events, now = make_scanner(tmp_path, payloads)
    pending_id = store.add_signal(
        {
            "asset": "X_otc",
            "direction": "CALL",
            "base": 70,
            "confirmacion": 75,
            "created_at": now[0],
            "entry_ts": int(now[0]) + 60,
            "amount": 1.0,
            # Explícito: `add_signal` graba NULL si no se pasa `status`.
            "status": "pending",
        }
    )

    result = scanner.cycle()

    assert result.emitted is False
    assert result.scanned == 0
    assert result.reason == "operacion_pendiente"
    assert result.signal is None
    # No se consultó el mercado y no se creó ninguna fila nueva.
    assert market.chart_calls == []
    assert [row["id"] for row in store.list_signals()] == [pending_id]
    waiting = [data for kind, data in events if kind == "phase" and data.get("phase") == "waiting"]
    assert waiting and waiting[0]["reason"] == "operacion_pendiente"
    assert waiting[0]["asset"] == "X_otc"


def test_el_barrido_emite_siempre_la_entrada_base(tmp_path):
    """Tras LOSS previos la señal de análisis NO nace marcada G1 al doble.

    Antes se grababa el importe de `risk.evaluate`, que cuenta las pérdidas
    consecutivas: después de LOSS+LOSS la señal salía `level: 1` y al doble, y la
    G1 real volvía a doblar sobre ese importe. La escalera es sólo de la G1, que
    es una fila aparte.
    """
    payloads = {"TEST_otc": payload_from(pattern(12, 3))}
    scanner, store, _, _, _ = make_scanner(
        tmp_path,
        payloads,
        overrides={"risk": {"martingale": True, "martingale_levels": 2, "entry_amount": 1.0}},
    )
    for _ in range(2):
        signal_id = store.add_signal(
            {
                "asset": "X_otc",
                "direction": "CALL",
                "base": 70,
                "confirmacion": 75,
                "created_at": time.time(),
                "amount": 1.0,
            }
        )
        store.resolve_signal(signal_id, "LOSS", 1.0)

    result = scanner.cycle()
    assert result.emitted is True
    assert result.signal["level"] == 0
    assert result.signal["amount"] == 1.0


@pytest.mark.parametrize(
    "direction,entry,close,expected",
    [
        ("CALL", 1.0, 1.1, "WIN"),
        ("CALL", 1.0, 0.9, "LOSS"),
        ("PUT", 1.0, 0.9, "WIN"),
        ("PUT", 1.0, 1.1, "LOSS"),
        ("CALL", 1.0, 1.0, "DOJI"),
        ("CALL", None, 1.0, "UNKNOWN"),
    ],
)
def test_outcome(direction, entry, close, expected):
    assert Scanner.outcome(direction, entry, close) == expected


def test_resolve_pending_win(tmp_path):
    candles = pattern(12, 3)
    payload = payload_from(candles)
    scanner, store, market, events, now = make_scanner(tmp_path, {"TEST_otc": payload})
    result = scanner.cycle()
    signal = result.signal
    assert signal["status"] == "pending"

    # Cerramos la vela de entrada: sube (CALL -> WIN).
    entry_ts = int(signal["entry_ts"])
    entry_candle = make_candle(entry_ts, signal["entry_price"], signal["entry_price"] + 0.4)
    new_payload = payload_from(candles + [entry_candle])
    market.payloads["TEST_otc"] = new_payload
    now[0] = entry_ts + 90

    resolved = scanner.resolve_pending()
    assert len(resolved) == 1
    assert resolved[0]["outcome"] == "WIN"
    row = store.get_signal(signal["id"])
    assert row["status"] == "resolved"
    assert row["outcome"] == "WIN"
    assert row["exit_price"] == pytest.approx(signal["entry_price"] + 0.4)
    assert any(kind == "outcome" for kind, _ in events)


def test_resolve_pending_waits_for_candle_close(tmp_path):
    payloads = {"TEST_otc": payload_from(pattern(12, 3))}
    scanner, store, market, _, now = make_scanner(tmp_path, payloads)
    result = scanner.cycle()
    now[0] = result.signal["entry_ts"] + 10  # aún no cerró
    assert scanner.resolve_pending() == []
    assert store.get_signal(result.signal["id"])["status"] == "pending"


def test_resolve_waits_for_grace_after_close(tmp_path):
    """No se resuelve en el instante exacto: el servidor puede dar cierre parcial."""
    candles = pattern(12, 3)
    scanner, store, market, _, now = make_scanner(tmp_path, {"TEST_otc": payload_from(candles)})
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])
    closed_at = entry_ts + 60

    # La vela de expiración ya está en el payload del servidor.
    entry_candle = make_candle(entry_ts, signal["entry_price"], signal["entry_price"] + 0.4)
    market.payloads["TEST_otc"] = payload_from(candles + [entry_candle])

    now[0] = closed_at + 1  # acaba de cerrar
    assert scanner.resolve_pending() == []
    assert store.get_signal(signal["id"])["status"] == "pending"

    now[0] = closed_at + 25  # pasado el margen
    assert scanner.resolve_pending() != []


def test_resolve_con_ticks_del_bridge_no_espera_el_margen(tmp_path):
    """Con los ticks del bridge cubriendo el minuto se resuelve al cerrar la vela.

    El margen `resolve_grace` sólo hace falta para las velas del servidor. Antes
    se esperaba siempre y la G1 nacía con su vela ya empezada o terminada.
    """
    candles = pattern(12, 3)  # CALL
    scanner, store, market, events, now = make_scanner(
        tmp_path, {"TEST_otc": payload_from(candles)}
    )
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])

    # El servidor todavía no publicó la vela de la operación: sólo hay ticks, en
    # el formato de 2 elementos que entrega `liveTicks` del bridge.
    payload = payload_from(candles[:-1])
    payload["history"] = []
    market.payloads["TEST_otc"] = payload
    market.live_ticks["TEST_otc"] = [
        [entry_ts - 59, 100.0],   # cierre de la vela previa (misma fuente)
        [entry_ts + 1, 100.0],
        [entry_ts + 40, 100.2],
        [entry_ts + 59, 100.4],   # último tick del minuto (casi el cierre)
        [entry_ts + 61, 100.5],   # ya del minuto siguiente: el minuto está cerrado
    ]

    # 2 s después del cierre: dentro del margen del servidor (8 s), así que con
    # la lógica anterior esta llamada no resolvía nada.
    now[0] = entry_ts + 62
    resolved = scanner.resolve_pending()

    assert len(resolved) == 1
    assert resolved[0]["status"] == "resolved"
    assert resolved[0]["outcome"] == "WIN"
    assert resolved[0]["exit_price"] == pytest.approx(100.4)
    assert resolved[0]["entry_ref"] == pytest.approx(100.0)
    # La vela de la operación salió de los ticks, no del servidor (que aún no la
    # tenía): queda registrada la fuente en el evento `outcome`.
    outcomes = [e for e in store.recent_events(limit=20) if e["kind"] == "outcome"]
    assert outcomes and json.loads(outcomes[0]["data"])["source"] == "ticks"


def test_stuck_signal_becomes_unresolved_not_pending_forever(tmp_path):
    """Si el activo desaparece, la señal no debe quedarse `pending` para siempre."""
    payloads = {"TEST_otc": payload_from(pattern(12, 3))}
    scanner, store, market, _, now = make_scanner(tmp_path, payloads)
    signal = scanner.cycle().signal
    market.fail_assets.add("TEST_otc")  # el chart deja de responder
    now[0] = int(signal["entry_ts"]) + 60 + 25
    assert scanner.resolve_pending() == []
    assert store.get_signal(signal["id"])["status"] == "pending"

    now[0] = int(signal["entry_ts"]) + 60 + 1000  # pasado el give_up
    scanner.resolve_pending()
    row = store.get_signal(signal["id"])
    assert row["status"] == "unresolved"
    assert row["outcome"] == "UNKNOWN"


def test_resolve_uses_server_close_not_truncated_ticks(tmp_path):
    """El `history` de ticks viene truncado y su último tick no es el cierre real.

    Caso real: una señal PUT cuya vela de expiración cerró por encima del precio
    de entrada (LOSS) quedaba registrada como DOJI porque el último tick
    disponible coincidía con la entrada. El servidor manda.
    """
    candles = pattern(3, 12)  # 12 rojas -> PUT
    scanner, store, market, events, now = make_scanner(
        tmp_path, {"TEST_otc": payload_from(candles)}
    )
    signal = scanner.cycle().signal
    assert signal["direction"] == "PUT"
    entry_price = signal["entry_price"]
    entry_ts = int(signal["entry_ts"])

    # La vela de expiración CIERRA POR ENCIMA de la entrada -> PUT pierde.
    real_close = entry_price + 0.25
    expiring = make_candle(entry_ts, entry_price, real_close)
    new_payload = payload_from(candles + [expiring])

    # …pero los ticks se cortan antes del cierre y el último vale lo mismo que
    # la entrada, que es lo que producía el DOJI falso.
    new_payload["history"] = [
        [entry_ts + 1, entry_price, 0],
        [entry_ts + 30, entry_price, 0],
        [entry_ts + 40, entry_price, 0],
    ]
    market.payloads["TEST_otc"] = new_payload
    now[0] = entry_ts + 90

    resolved = scanner.resolve_pending()
    assert len(resolved) == 1
    assert resolved[0]["outcome"] == "LOSS"
    assert store.get_signal(signal["id"])["outcome"] == "LOSS"
    # El cierre guardado es el del servidor, no el último tick truncado.
    assert resolved[0]["exit_price"] == pytest.approx(real_close)
    assert store.get_signal(signal["id"])["exit_price"] == pytest.approx(real_close)


def test_resolve_entry_price_comes_from_same_source_as_close(tmp_path):
    """Entrada y cierre se leen del servidor: mezclar fuentes invierte resultados."""
    candles = pattern(12, 3)  # 12 verdes -> CALL
    scanner, store, market, events, now = make_scanner(
        tmp_path, {"TEST_otc": payload_from(candles)}
    )
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])

    # El servidor dice que la vela previa cerró 0.3 POR ENCIMA de lo guardado al
    # emitir. Con el precio guardado esta CALL ganaría; con el del servidor pierde.
    stored_entry = float(signal["entry_price"])
    prev_server_close = stored_entry + 0.3
    expiring_close = stored_entry + 0.1
    prev_candle = make_candle(entry_ts - 60, prev_server_close, prev_server_close)
    expiring = make_candle(entry_ts, prev_server_close, expiring_close)
    payload = payload_from(candles + [prev_candle, expiring])
    payload["history"] = []
    market.payloads["TEST_otc"] = payload
    now[0] = entry_ts + 90

    resolved = scanner.resolve_pending()
    # Entrada y cierre de la MISMA fuente (servidor), sin mezclar.
    assert resolved[0]["entry_ref"] == pytest.approx(prev_server_close)
    assert resolved[0]["outcome"] == "LOSS"


def test_emit_without_renderer_keeps_signal(tmp_path):
    payloads = {"TEST_otc": payload_from(pattern(12, 3))}

    def broken_renderer(*args, **kwargs):
        raise RuntimeError("PIL explotó")

    data = copy.deepcopy(DEFAULTS)
    data["app"]["charts_dir"] = str(tmp_path / "charts")
    data["app"]["data_dir"] = str(tmp_path / "data")
    cfg = Config(data=data)
    cfg.charts_dir.mkdir(parents=True, exist_ok=True)
    store = Store(tmp_path / "data" / "test.db")
    events = []
    scanner = Scanner(
        cfg,
        store,
        FakeMarket(payloads),
        on_event=lambda kind, payload: events.append((kind, payload)),
        clock=lambda: float(BASE_TS + 15 * 60 + 5),
        renderer=broken_renderer,
    )
    result = scanner.cycle()
    assert result.emitted is True
    assert result.signal["chart_path"] == ""
    assert any(kind == "chart_error" for kind, _ in events)


def test_recalc_resolved_fixes_offset_entry(tmp_path):
    """El historial guardado con el precio desfasado se corrige al real."""
    candles = pattern(12, 3)  # CALL
    scanner, store, market, _, now = make_scanner(tmp_path, {"TEST_otc": payload_from(candles)})
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])

    # Resultado guardado a mano con el precio de dos velas atrás.
    store.resolve_signal(signal["id"], "LOSS", 100.5, now[0], entry_price=100.0)

    # El servidor dice que la vela previa cerró en 100.8 y la operación cerró en 100.5:
    # con el precio real (100.8) un CALL pierde; con el viejo (100.0) también, así que
    # para que el test discrimine hacemos que con el real gane.
    prev_close = 100.2
    expiring_close = 100.5
    prev_candle = make_candle(entry_ts - 60, prev_close, prev_close)
    expiring = make_candle(entry_ts, prev_close, expiring_close)
    market.payloads["TEST_otc"] = payload_from(candles + [prev_candle, expiring])
    now[0] = entry_ts + 120

    changed = scanner.recalc_resolved()
    assert len(changed) == 1
    row = store.get_signal(signal["id"])
    assert row["outcome"] == "WIN"
    assert row["entry_price"] == pytest.approx(prev_close)

    # Idempotente: una segunda pasada no cambia nada.
    assert scanner.recalc_resolved() == []


def test_resolve_ignores_unconsolidated_ticks_until_server_has_candle(tmp_path):
    """Si el servidor aún no publicó la vela, se espera: los ticks mienten."""
    candles = pattern(12, 3)
    scanner, store, market, _, now = make_scanner(tmp_path, {"TEST_otc": payload_from(candles)})
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])

    # El servidor todavía NO tiene la vela de expiración (es la que se estaba
    # formando al emitir); sólo hay ticks, que no sirven para el resultado.
    payload = payload_from(candles[:-1])
    payload["history"] = [[entry_ts + 5, 99.0, 0], [entry_ts + 40, 120.0, 0]]
    market.payloads["TEST_otc"] = payload
    now[0] = entry_ts + 60 + 25
    assert scanner.resolve_pending() == []
    assert store.get_signal(signal["id"])["status"] == "pending"

    # Cuando el servidor publica la vela, se resuelve con SU cierre.
    real = make_candle(entry_ts, signal["entry_price"], signal["entry_price"] + 0.4)
    market.payloads["TEST_otc"] = payload_from(candles + [real])
    now[0] = entry_ts + 60 + 60
    resolved = scanner.resolve_pending()
    assert len(resolved) == 1
    assert resolved[0]["exit_price"] == pytest.approx(signal["entry_price"] + 0.4)


def test_reconcile_recent_corrects_late_consolidation(tmp_path):
    """El servidor corrige una vela minutos después; el repaso lo refleja."""
    candles = pattern(12, 3)  # CALL
    scanner, store, market, _, now = make_scanner(tmp_path, {"TEST_otc": payload_from(candles)})
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])

    # Primera lectura (aún no consolidada): el cierre da WIN.
    entry_a = 100.0
    exit_a = 100.4
    prev_a = make_candle(entry_ts - 60, entry_a, entry_a)
    cur_a = make_candle(entry_ts, entry_a, exit_a)
    market.payloads["TEST_otc"] = payload_from(candles + [prev_a, cur_a])
    now[0] = entry_ts + 80
    scanner.resolve_pending()
    assert store.get_signal(signal["id"])["outcome"] == "WIN"

    # Consolidación posterior: la apertura real era más alta y el cierre más
    # bajo, así que un CALL pierde.
    entry_b = 100.8
    exit_b = 100.5
    prev_b = make_candle(entry_ts - 60, entry_b, entry_b)
    cur_b = make_candle(entry_ts, entry_b, exit_b)
    market.payloads["TEST_otc"] = payload_from(candles + [prev_b, cur_b])
    now[0] = entry_ts + 200
    changed = scanner.reconcile_recent(minutes=20)
    assert len(changed) == 1
    row = store.get_signal(signal["id"])
    assert row["outcome"] == "LOSS"
    assert row["entry_price"] == pytest.approx(entry_b)
    assert row["exit_price"] == pytest.approx(exit_b)


def test_resolve_falls_back_to_ticks_only_when_minute_complete(tmp_path):
    """Si el servidor aún no publicó la vela pero los ticks ya cubren el minuto,
    se resuelve con los ticks en vez de dejar la señal 'pendiente' 4 minutos."""
    candles = pattern(12, 3)  # CALL
    scanner, store, market, _, now = make_scanner(tmp_path, {"TEST_otc": payload_from(candles)})
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])

    # El servidor no tiene la vela de la operación (llega con retraso), pero los
    # ticks ya pasan del cierre: open 100, close 100.4 -> CALL gana.
    payload = payload_from(candles[:-1])
    payload["history"] = [
        [entry_ts - 59, 100.0, 0],   # cierre de la vela previa (misma fuente)
        [entry_ts + 1, 100.0, 0],
        [entry_ts + 40, 100.2, 0],
        [entry_ts + 58, 100.4, 0],   # último tick del minuto (casi al cierre)
        [entry_ts + 61, 100.4, 0],   # y ya del minuto siguiente
    ]
    market.payloads["TEST_otc"] = payload
    now[0] = entry_ts + 90

    resolved = scanner.resolve_pending()
    assert len(resolved) == 1
    assert resolved[0]["exit_price"] == pytest.approx(100.4)


def test_log_outcome_dice_la_fuente_real_cuando_estan_las_dos(tmp_path):
    """Con ticks completos y vela del servidor a la vez, el log debe decir `ticks`.

    Antes se deducía la fuente por "¿tiene el servidor esa vela?", así que en este
    caso el evento `outcome` decía `server` aunque el cierre viniera de los ticks.
    """
    candles = pattern(12, 3)  # CALL
    scanner, store, market, _, now = make_scanner(tmp_path, {"TEST_otc": payload_from(candles)})
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])

    # El servidor ya publicó la vela de la operación… con un cierre distinto del
    # de los ticks (que cubren el minuto completo y por eso mandan).
    payload = payload_from(candles + [make_candle(entry_ts, 100.0, 100.4)])
    payload["history"] = []
    market.payloads["TEST_otc"] = payload
    market.live_ticks["TEST_otc"] = [
        [entry_ts - 59, 100.0],
        [entry_ts + 1, 100.0],
        [entry_ts + 40, 100.2],
        [entry_ts + 59, 100.4],
        [entry_ts + 61, 100.5],
    ]
    now[0] = entry_ts + 62

    resolved = scanner.resolve_pending()
    assert len(resolved) == 1
    outcomes = [e for e in store.recent_events(limit=20) if e["kind"] == "outcome"]
    assert outcomes and json.loads(outcomes[0]["data"])["source"] == "ticks"


def test_resolve_waits_when_ticks_do_not_cover_the_minute(tmp_path):
    """Con ticks incompletos no se resuelve: el último tick no es el cierre."""
    candles = pattern(12, 3)
    scanner, store, market, _, now = make_scanner(tmp_path, {"TEST_otc": payload_from(candles)})
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])

    payload = payload_from(candles[:-1])
    payload["history"] = [[entry_ts + 1, 100.0, 0], [entry_ts + 30, 100.2, 0]]
    market.payloads["TEST_otc"] = payload
    now[0] = entry_ts + 90
    assert scanner.resolve_pending() == []


def _resolve_with(tmp_path, direction_green, prev_close, close):
    """Emite una señal y la resuelve con precios concretos."""
    candles = pattern(direction_green, 15 - direction_green)
    scanner, store, market, events, now = make_scanner(tmp_path, {"TEST_otc": payload_from(candles)})
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])
    prev = make_candle(entry_ts - 60, prev_close, prev_close)
    cur = make_candle(entry_ts, prev_close, close)
    market.payloads["TEST_otc"] = payload_from(candles + [prev, cur])
    now[0] = entry_ts + 80
    scanner.resolve_pending()
    return scanner, store, market, now, signal, entry_ts


def test_win_no_abre_martingala(tmp_path):
    """Si la entrada gana, el ciclo cierra y NO se abre G1."""
    _, store, _, _, signal, _ = _resolve_with(tmp_path, 12, 100.0, 100.5)  # CALL gana
    rows = store.list_signals(limit=10)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "WIN"
    assert rows[0]["cycle_outcome"] == "WIN"


def test_loss_abre_martingala_al_doble(tmp_path):
    """La G1 es una fila aparte, al doble de la entrada base."""
    _, store, _, _, signal, entry_ts = _resolve_with(tmp_path, 12, 100.0, 99.5)  # CALL pierde
    rows = sorted(store.list_signals(limit=10), key=lambda r: r["id"])
    assert len(rows) == 2
    parent, gale = rows
    assert parent["outcome"] == "LOSS"
    assert gale["level"] == 1
    assert gale["parent_id"] == parent["id"]
    # La resolución llega 20 s después del inicio de la vela siguiente (más de
    # `GALE_MAX_LATE` = 15 s): la G1 salta a la siguiente alineada al minuto
    # (ventana de 40 s).
    assert gale["entry_ts"] == entry_ts + 120
    assert gale["entry_ts"] % 60 == 0
    assert gale["amount"] == pytest.approx(2.0)
    assert gale["status"] == "pending"


def test_g1_en_la_vela_inmediata_con_resolucion_puntual(tmp_path):
    """Resolución al cerrar la vela (ticks en vivo): la G1 entra en la siguiente.

    La resolución no puede llegar antes del cierre de la vela, así que la G1
    nace siempre con su vela ya empezada. Mientras pasen menos de `GALE_MAX_LATE`
    segundos desde ese inicio, se acepta la vela inmediata y no se desplaza.
    """
    candles = pattern(12, 3)  # CALL
    scanner, store, market, _, now = make_scanner(
        tmp_path,
        {"TEST_otc": payload_from(candles)},
        overrides={"risk": {"martingale": True, "martingale_levels": 1, "entry_amount": 1.0}},
    )
    signal = scanner.cycle().signal
    parent_entry = int(signal["entry_ts"])

    # El servidor aún no publicó la vela de la operación: se resuelve con los
    # ticks de 2 elementos del bridge, y la CALL pierde (100.0 -> 99.5).
    payload = payload_from(candles[:-1])
    payload["history"] = []
    market.payloads["TEST_otc"] = payload
    market.live_ticks["TEST_otc"] = [
        [parent_entry - 59, 100.0],   # cierre de la vela previa (misma fuente)
        [parent_entry + 1, 100.0],
        [parent_entry + 40, 99.7],
        [parent_entry + 59, 99.5],    # último tick del minuto
        [parent_entry + 61, 99.6],    # ya del minuto siguiente: minuto cerrado
    ]

    now[0] = parent_entry + 62        # 2 s después de que empiece la vela de la G1
    assert len(scanner.resolve_pending()) == 1

    gale = sorted(store.list_signals(limit=10), key=lambda r: r["id"])[1]
    assert gale["parent_id"] == signal["id"]
    assert gale["entry_ts"] == parent_entry + 60      # la vela inmediata, sin desplazar
    assert gale["entry_ts"] % 60 == 0
    assert not [e for e in store.recent_events(limit=20) if e["kind"] == "gale_delayed"]


def test_g1_importe_desde_la_entrada_base_no_del_padre(tmp_path):
    """El importe de la G1 sale de `entry_amount · multiplicador`, no del padre.

    Si el padre quedó grabado al doble (lo que hacía `risk.evaluate`), doblar
    sobre su importe daba 4x y se saltaba `martingale_levels`.
    """
    scanner, store, _, _, now = make_scanner(
        tmp_path,
        {"TEST_otc": payload_from(pattern(12, 3))},
        overrides={"risk": {"martingale": True, "martingale_levels": 1, "entry_amount": 1.0}},
    )
    entry_ts = int(now[0]) + 60
    parent_id = store.add_signal(
        {
            "asset": "X_otc",
            "direction": "CALL",
            "base": 70,
            "confirmacion": 75,
            "created_at": now[0],
            "entry_ts": entry_ts,
            "entry_time": "12:00",
            "amount": 4.0,  # padre ya doblado: NO debe propagarse
            "level": 0,
        }
    )
    # Se resuelve antes de que empiece la vela de la G1: queda ventana de sobra.
    now[0] = entry_ts + 40
    scanner._apply_martingale(store.get_signal(parent_id), "LOSS")

    rows = sorted(store.list_signals(limit=10), key=lambda r: r["id"])
    assert len(rows) == 2
    gale = rows[1]
    assert gale["level"] == 1
    assert gale["amount"] == pytest.approx(2.0)      # 1.0 · 2, no 4.0 · 2
    assert gale["entry_ts"] == entry_ts + 60         # vela siguiente con ventana
    assert gale["status"] == "pending"
    assert gale["parent_id"] == parent_id
    assert gale["notes"] == "martingala G1"


@pytest.mark.parametrize(
    "risk_overrides",
    [
        {"martingale": False, "martingale_levels": 1},
        {"martingale": True, "martingale_levels": 0},
    ],
)
def test_sin_martingala_el_ciclo_cierra_en_loss(tmp_path, risk_overrides):
    """Sin martingala o con 0 niveles no se crea G1: el ciclo cierra como LOSS."""
    candles = pattern(12, 3)  # CALL
    scanner, store, market, _, now = make_scanner(
        tmp_path,
        {"TEST_otc": payload_from(candles)},
        overrides={"risk": {**risk_overrides, "entry_amount": 1.0}},
    )
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])
    prev = make_candle(entry_ts - 60, 100.0, 100.0)
    cur = make_candle(entry_ts, 100.0, 99.5)  # CALL pierde
    market.payloads["TEST_otc"] = payload_from(candles + [prev, cur])
    now[0] = entry_ts + 80
    assert len(scanner.resolve_pending()) == 1

    rows = store.list_signals(limit=10)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "LOSS"
    assert rows[0]["cycle_outcome"] == "LOSS"


def test_g1_desplazada_cuando_la_resolucion_llega_tarde(tmp_path):
    """Resolución tardía: la G1 entra en una vela futura y se registra el motivo."""
    candles = pattern(12, 3)  # CALL
    scanner, store, market, _, now = make_scanner(
        tmp_path,
        {"TEST_otc": payload_from(candles)},
        overrides={"risk": {"martingale": True, "martingale_levels": 1, "entry_amount": 1.0}},
    )
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])
    prev = make_candle(entry_ts - 60, 100.0, 100.0)
    cur = make_candle(entry_ts, 100.0, 99.5)  # CALL pierde
    market.payloads["TEST_otc"] = payload_from(candles + [prev, cur])

    now[0] = entry_ts + 130  # muy tarde: la vela inmediata ya empezó hace rato
    assert len(scanner.resolve_pending()) == 1

    gale = sorted(store.list_signals(limit=10), key=lambda r: r["id"])[1]
    assert gale["entry_ts"] % 60 == 0                  # alineada al minuto
    assert gale["entry_ts"] > now[0]                   # vela futura
    assert gale["entry_ts"] - now[0] >= 5              # con ventana para entrar
    assert gale["entry_time"] == time.strftime("%H:%M", time.gmtime(gale["entry_ts"]))
    delayed = [e for e in store.recent_events(limit=20) if e["kind"] == "gale_delayed"]
    assert delayed
    payload = json.loads(delayed[0]["data"])
    assert payload["parent"] == gale["parent_id"]
    assert payload["gale"] == gale["id"]
    assert payload["entry_ts"] == gale["entry_ts"]


def test_gale_win_cierra_el_ciclo_como_win(tmp_path):
    """G1 gana -> el ciclo de la señal padre se registra como WIN_GALE."""
    scanner, store, market, now, signal, entry_ts = _resolve_with(tmp_path, 12, 100.0, 99.5)
    rows = sorted(store.list_signals(limit=10), key=lambda r: r["id"])
    gale = rows[1]

    # La martingala se resuelve en su vela (desplazada) y gana.
    candles = pattern(12, 3)
    filler = make_candle(gale["entry_ts"] - 60, 99.5, 99.5)
    gale_candle = make_candle(gale["entry_ts"], 99.5, 100.2)
    market.payloads["TEST_otc"] = payload_from(candles + [filler, gale_candle])
    now[0] = gale["entry_ts"] + 80
    scanner.resolve_pending()

    assert store.get_signal(gale["id"])["outcome"] == "WIN"
    assert store.get_signal(signal["id"])["cycle_outcome"] == "WIN_GALE"


def test_gale_loss_cierra_el_ciclo_como_loss(tmp_path):
    scanner, store, market, now, signal, entry_ts = _resolve_with(tmp_path, 12, 100.0, 99.5)
    gale = sorted(store.list_signals(limit=10), key=lambda r: r["id"])[1]
    candles = pattern(12, 3)
    filler = make_candle(gale["entry_ts"] - 60, 99.5, 99.5)
    gale_candle = make_candle(gale["entry_ts"], 99.5, 99.0)
    market.payloads["TEST_otc"] = payload_from(candles + [filler, gale_candle])
    now[0] = gale["entry_ts"] + 80
    scanner.resolve_pending()
    assert store.get_signal(gale["id"])["outcome"] == "LOSS"
    assert store.get_signal(signal["id"])["cycle_outcome"] == "LOSS"


# --- filtro de OTC con su par real abierto --------------------------------


def real_chart(now: float, age: float) -> dict:
    """Chart del par real con su última actividad a `age` segundos de `now`."""
    return {"asset": "EURUSD", "period": 60, "candles": [], "history": [[now - age, 1.1]]}


class CountingProbe:
    """Sonda falsa: devuelve el payload por símbolo y cuenta las llamadas."""

    def __init__(self, payloads: dict[str, dict | None], fail: bool = False):
        self.payloads = payloads
        self.fail = fail
        self.calls: list[str] = []

    def __call__(self, asset: str):
        self.calls.append(asset)
        if self.fail:
            raise RuntimeError("bridge caído en la sonda")
        return self.payloads.get(asset)


def test_otc_con_par_real_abierto_se_descarta_y_sigue_el_siguiente(tmp_path):
    now_ts = float(BASE_TS + 15 * 60 + 5)
    payloads = {
        "EURUSD_otc": payload_from(pattern(13, 2)),   # mejor candidato
        "BTCUSD_otc": payload_from(pattern(12, 3)),
        "EURUSD": real_chart(now_ts, 10),             # par real cotizando ahora
    }
    probe = CountingProbe({"EURUSD": payloads["EURUSD"]})
    scanner, store, market, events, now = make_scanner(
        tmp_path,
        payloads,
        clock_time=now_ts,
        instruments=[EURUSD_ROW, EURUSD_OTC_ROW, BTCUSD_OTC_ROW],
        market_probe=probe,
    )

    result = scanner.cycle()

    assert result.emitted is True
    assert result.signal["asset"] == "BTCUSD_otc"
    skipped = [data for kind, data in events if kind == "asset_skipped"]
    assert skipped == [
        {"asset": "EURUSD_otc", "reason": "mercado_abierto", "real": "EURUSD"}
    ]
    logged = [e for e in store.recent_events(limit=30) if e["kind"] == "asset_skipped"]
    assert logged and json.loads(logged[0]["data"])["asset"] == "EURUSD_otc"
    # Exactamente una fila por candidato descartado (el log lo hace sólo el
    # escáner; si el servicio lo registrara también quedaría duplicada).
    assert len(logged) == 1
    assert probe.calls == ["EURUSD"]


def test_otc_no_se_filtra_si_el_par_real_esta_viejo(tmp_path):
    now_ts = float(BASE_TS + 15 * 60 + 5)
    payloads = {
        "EURUSD_otc": payload_from(pattern(13, 2)),
        "EURUSD": real_chart(now_ts, 3600),          # ticks de hace 1 h
    }
    probe = CountingProbe({"EURUSD": payloads["EURUSD"]})
    scanner, store, market, events, now = make_scanner(
        tmp_path,
        payloads,
        clock_time=now_ts,
        instruments=[EURUSD_ROW, EURUSD_OTC_ROW],
        market_probe=probe,
    )

    result = scanner.cycle()

    assert result.emitted is True
    assert result.signal["asset"] == "EURUSD_otc"
    assert not [kind for kind, _ in events if kind == "asset_skipped"]


def test_otc_sin_contraparte_real_no_gasta_sonda(tmp_path):
    """Crypto OTC (BTCUSD_otc sin BTCUSD en el listado) nunca se filtra."""
    now_ts = float(BASE_TS + 15 * 60 + 5)
    payloads = {"BTCUSD_otc": payload_from(pattern(12, 3))}
    probe = CountingProbe({})
    scanner, store, market, events, now = make_scanner(
        tmp_path,
        payloads,
        clock_time=now_ts,
        instruments=[BTCUSD_OTC_ROW],
        market_probe=probe,
    )

    result = scanner.cycle()

    assert result.emitted is True
    assert result.signal["asset"] == "BTCUSD_otc"
    assert probe.calls == []
    assert "BTCUSD" not in market.chart_calls


def test_probe_cache_no_repite_la_sonda_dentro_del_ttl(tmp_path):
    now_ts = float(BASE_TS + 15 * 60 + 5)
    payloads = {
        "EURUSD_otc": payload_from(pattern(13, 2)),
        "EURUSD": real_chart(now_ts, 10),
    }
    probe = CountingProbe({"EURUSD": payloads["EURUSD"]})
    scanner, store, market, _, now = make_scanner(
        tmp_path,
        payloads,
        clock_time=now_ts,
        instruments=[EURUSD_ROW, EURUSD_OTC_ROW],
        market_probe=probe,
    )

    first = scanner.cycle()
    second = scanner.cycle()

    assert first.emitted is False and first.reason == "mercado_abierto"
    assert second.emitted is False and second.reason == "mercado_abierto"
    assert probe.calls == ["EURUSD"]                  # una sola sonda
    assert store.pending_signals() == []


def test_sonda_que_falla_permite_el_otc(tmp_path):
    now_ts = float(BASE_TS + 15 * 60 + 5)
    payloads = {"EURUSD_otc": payload_from(pattern(13, 2))}
    for index, probe in enumerate(
        (
            CountingProbe({}, fail=True),          # lanza
            CountingProbe({}),                     # devuelve None
        )
    ):
        scanner, store, market, events, now = make_scanner(
            tmp_path / f"caso{index}",
            payloads,
            clock_time=now_ts,
            instruments=[EURUSD_ROW, EURUSD_OTC_ROW],
            market_probe=probe,
        )
        result = scanner.cycle()
        assert result.emitted is True
        assert result.signal["asset"] == "EURUSD_otc"
        assert [kind for kind, _ in events if kind == "market_probe_error"]


def test_todos_los_otc_con_mercado_abierto_no_emiten(tmp_path):
    now_ts = float(BASE_TS + 15 * 60 + 5)
    payloads = {
        "EURUSD_otc": payload_from(pattern(13, 2)),
        "EURUSD": real_chart(now_ts, 5),
    }
    probe = CountingProbe({"EURUSD": payloads["EURUSD"]})
    scanner, store, market, events, now = make_scanner(
        tmp_path,
        payloads,
        clock_time=now_ts,
        instruments=[EURUSD_ROW, EURUSD_OTC_ROW],
        market_probe=probe,
    )

    result = scanner.cycle()

    assert result.emitted is False
    assert result.reason == "mercado_abierto"
    assert result.signal is None
    idle = [
        data for kind, data in events
        if kind == "phase" and data.get("phase") == "idle"
    ]
    assert idle and idle[-1]["reason"] == "mercado_abierto"
    assert store.pending_signals() == []


def test_otc_se_filtra_con_solo_vela_reciente_del_par_real(tmp_path):
    """Sin ticks, la última vela del real con `to` <= 240 s también indica abierto."""
    now_ts = float(BASE_TS + 15 * 60 + 5)
    payloads = {"EURUSD_otc": payload_from(pattern(13, 2))}
    real = {
        "asset": "EURUSD",
        "period": 60,
        "history": [],
        "candles": [[now_ts - 260, 1.1, 1.1, 1.1, 1.1, 1, now_ts - 200]],
    }
    probe = CountingProbe({"EURUSD": real})
    scanner, store, market, events, now = make_scanner(
        tmp_path,
        payloads,
        clock_time=now_ts,
        instruments=[EURUSD_ROW, EURUSD_OTC_ROW],
        market_probe=probe,
    )

    result = scanner.cycle()

    # 200 s > 120 s (margen de ticks) pero <= 240 s (margen de velas): abierto.
    assert result.emitted is False
    assert result.reason == "mercado_abierto"
    assert probe.calls == ["EURUSD"]
