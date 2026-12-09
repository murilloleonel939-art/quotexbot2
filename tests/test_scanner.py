"""Tests del escáner: emisión, rechazos, gráfico y resolución de resultados.

Usan un `FakeMarket` (sin red ni navegador) que devuelve payloads con la misma
forma que `chart_notification/get` de Quotex.
"""

from __future__ import annotations

import copy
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


class FakeMarket:
    def __init__(self, payloads: dict[str, dict], instruments=None):
        self.payloads = payloads
        self._instruments = [INSTRUMENT_ROW] if instruments is None else instruments
        self.chart_calls: list[str] = []
        self.fail_assets: set[str] = set()

    def instruments(self):
        return self._instruments

    def chart(self, asset: str, period: int = 60):
        self.chart_calls.append(asset)
        if asset in self.fail_assets:
            raise RuntimeError(f"bridge caído para {asset}")
        return copy.deepcopy(self.payloads[asset])


def make_scanner(tmp_path, payloads, *, clock_time=None, instruments=None, overrides=None):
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
    store.add_signal({"asset": "X_otc", "direction": "CALL", "base": 70, "confirmacion": 75, "created_at": time.time()})
    result = scanner.cycle()
    assert result.emitted is False
    assert result.reason == "limite_operaciones_dia"


def test_cycle_without_assets(tmp_path):
    scanner, _, _, _, _ = make_scanner(tmp_path, {}, instruments=[])
    result = scanner.cycle()
    assert result.emitted is False
    assert result.reason == "sin_activos"


def test_martingale_increases_amount_after_loss(tmp_path):
    payloads = {"TEST_otc": payload_from(pattern(12, 3))}
    scanner, store, _, _, _ = make_scanner(
        tmp_path,
        payloads,
        overrides={"risk": {"martingale": True, "martingale_levels": 2, "entry_amount": 1.0}},
    )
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
    assert result.signal["level"] == 1
    assert result.signal["amount"] == 2.0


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
    assert resolved[0]["entry_ref"] == pytest.approx(prev_server_close)
    assert resolved[0]["outcome"] == "LOSS"
    kinds = [e.get("kind") for e in store.recent_events(limit=50)]
    assert "entry_price_corrected" in kinds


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
    _, store, _, _, signal, entry_ts = _resolve_with(tmp_path, 12, 100.0, 99.5)  # CALL pierde
    rows = sorted(store.list_signals(limit=10), key=lambda r: r["id"])
    assert len(rows) == 2
    parent, gale = rows
    assert parent["outcome"] == "LOSS"
    assert gale["level"] == 1
    assert gale["parent_id"] == parent["id"]
    assert gale["entry_ts"] == entry_ts + 60          # vela siguiente
    assert gale["amount"] == pytest.approx(parent["amount"] * 2)
    assert gale["status"] == "pending"


def test_gale_win_cierra_el_ciclo_como_win(tmp_path):
    """G1 gana -> el ciclo de la señal padre se registra como WIN_GALE."""
    scanner, store, market, now, signal, entry_ts = _resolve_with(tmp_path, 12, 100.0, 99.5)
    rows = sorted(store.list_signals(limit=10), key=lambda r: r["id"])
    gale = rows[1]

    # La martingala se resuelve en la vela siguiente y gana.
    payload = dict(market.payloads["TEST_otc"])
    payload["candles"] = payload["candles"] + [
        [gale["entry_ts"], 99.5, 100.2, 100.2, 99.5, 1.0, gale["entry_ts"] + 59]
    ]
    market.payloads["TEST_otc"] = payload
    now[0] = gale["entry_ts"] + 80
    scanner.resolve_pending()

    assert store.get_signal(gale["id"])["outcome"] == "WIN"
    assert store.get_signal(signal["id"])["cycle_outcome"] == "WIN_GALE"


def test_gale_loss_cierra_el_ciclo_como_loss(tmp_path):
    scanner, store, market, now, signal, entry_ts = _resolve_with(tmp_path, 12, 100.0, 99.5)
    gale = sorted(store.list_signals(limit=10), key=lambda r: r["id"])[1]
    payload = dict(market.payloads["TEST_otc"])
    payload["candles"] = payload["candles"] + [
        [gale["entry_ts"], 99.5, 99.0, 99.6, 99.0, 1.0, gale["entry_ts"] + 59]
    ]
    market.payloads["TEST_otc"] = payload
    now[0] = gale["entry_ts"] + 80
    scanner.resolve_pending()
    assert store.get_signal(gale["id"])["outcome"] == "LOSS"
    assert store.get_signal(signal["id"])["cycle_outcome"] == "LOSS"


def test_entry_and_exit_come_from_the_same_source(tmp_path):
    """Si el cierre es de ticks, la apertura también: mezclar invierte resultados."""
    candles = pattern(3, 12)  # PUT
    scanner, store, market, _, now = make_scanner(tmp_path, {"TEST_otc": payload_from(candles)})
    signal = scanner.cycle().signal
    entry_ts = int(signal["entry_ts"])
    assert signal["direction"] == "PUT"

    # El servidor trae la vela previa con un cierre que haría GANAR el PUT...
    prev_server_close = 100.0
    prev = make_candle(entry_ts - 60, prev_server_close, prev_server_close)
    payload = payload_from(candles + [prev])
    # ...pero la vela de la operación sólo está en ticks, y su apertura real es
    # 100.5: con el cierre 100.4 el PUT PIERDE.
    payload["history"] = [
        [entry_ts - 59, 100.2, 0],   # cierre real de la vela previa (ticks)
        [entry_ts + 1, 100.5, 0],
        [entry_ts + 58, 100.4, 0],
        [entry_ts + 61, 100.4, 0],
    ]
    market.payloads["TEST_otc"] = payload
    now[0] = entry_ts + 90

    resolved = scanner.resolve_pending()
    assert len(resolved) == 1
    # Debe comparar 100.2 -> 100.4 (ticks), no 100.0 -> 100.4 (mezclado).
    assert resolved[0]["entry_ref"] == pytest.approx(100.2)
    assert resolved[0]["outcome"] == "LOSS"
