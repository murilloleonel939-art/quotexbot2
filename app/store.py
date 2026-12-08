"""Persistencia SQLite del motor (stdlib `sqlite3`, sin aiosqlite).

Tablas:

* `signals`  — una fila por señal emitida + su resultado.
* `settings` — ajustes editables desde la UI (clave/valor JSON).
* `ssid`     — último SSID de Quotex (se reutiliza hasta que falle).
* `events`   — log corto de eventos del motor para diagnóstico.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at     REAL    NOT NULL,
    asset          TEXT    NOT NULL,
    display        TEXT,
    direction      TEXT    NOT NULL,
    base           REAL    NOT NULL,
    confirmacion   REAL    NOT NULL,
    rsi            REAL,
    adx            REAL,
    adx_approx     INTEGER DEFAULT 1,
    plus_di        REAL,
    minus_di       REAL,
    adx_ok         INTEGER DEFAULT 0,
    rsi_ok         INTEGER DEFAULT 0,
    entry_price    REAL,
    entry_ts       INTEGER,
    entry_time     TEXT,
    chart_path     TEXT,
    level          INTEGER DEFAULT 0,
    amount         REAL,
    status         TEXT    DEFAULT 'pending',
    outcome        TEXT,
    exit_price     REAL,
    resolved_at    REAL,
    parent_id      INTEGER,
    cycle_outcome  TEXT,
    mode           TEXT    DEFAULT 'paper',
    reason         TEXT,
    notes          TEXT
);
CREATE INDEX IF NOT EXISTS idx_signals_created ON signals(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_signals_status ON signals(status);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS ssid (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    ssid       TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    ts   REAL NOT NULL,
    kind TEXT NOT NULL,
    data TEXT
);
"""

SIGNAL_FIELDS = (
    "created_at",
    "asset",
    "display",
    "direction",
    "base",
    "confirmacion",
    "rsi",
    "adx",
    "adx_approx",
    "plus_di",
    "minus_di",
    "adx_ok",
    "rsi_ok",
    "entry_price",
    "entry_ts",
    "entry_time",
    "chart_path",
    "level",
    "amount",
    "status",
    "outcome",
    "exit_price",
    "resolved_at",
    "parent_id",
    "cycle_outcome",
    "mode",
    "reason",
    "notes",
)


class Store:
    """Acceso a SQLite. Cada operación abre su propia conexión (WAL)."""

    _EXTRA_COLUMNS = {
        "parent_id": "INTEGER",
        "cycle_outcome": "TEXT",
    }

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    # --- infraestructura --------------------------------------------------
    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Añade columnas nuevas a bases creadas con una versión anterior."""
        have = {row[1] for row in conn.execute("PRAGMA table_info(signals)")}
        for name, sql_type in self._EXTRA_COLUMNS.items():
            if name not in have:
                conn.execute(f"ALTER TABLE signals ADD COLUMN {name} {sql_type}")
        conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)
        with self._connect() as conn:
            self._migrate(conn)

    # --- señales ----------------------------------------------------------

    def add_signal(self, data: dict[str, Any]) -> int:
        record = {key: data.get(key) for key in SIGNAL_FIELDS}
        record.setdefault("created_at", time.time())
        for flag in ("adx_approx", "adx_ok", "rsi_ok"):
            if record.get(flag) is not None:
                record[flag] = 1 if record[flag] else 0
        record.setdefault("status", "pending")
        record.setdefault("mode", "paper")
        placeholders = ", ".join(f":{key}" for key in SIGNAL_FIELDS)
        columns = ", ".join(SIGNAL_FIELDS)
        with self._connect() as conn:
            cur = conn.execute(f"INSERT INTO signals ({columns}) VALUES ({placeholders})", record)
            return int(cur.lastrowid)

    def get_signal(self, signal_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM signals WHERE id = ?", (signal_id,)).fetchone()
        return dict(row) if row else None

    def list_signals(self, limit: int = 50, offset: int = 0) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM signals ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [dict(r) for r in rows]

    def pending_signals(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM signals WHERE status = 'pending' ORDER BY entry_ts ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def resolved_signals(self, limit: int = 200) -> list[dict]:
        limit = max(1, min(int(limit), 1000))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM signals WHERE status = 'resolved' ORDER BY entry_ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def resolve_signal(
        self,
        signal_id: int,
        outcome: str,
        exit_price: float | None,
        resolved_at: float | None = None,
        entry_price: float | None = None,
    ) -> None:
        with self._connect() as conn:
            if entry_price is None:
                conn.execute(
                    "UPDATE signals SET status='resolved', outcome=?, exit_price=?, resolved_at=? WHERE id=?",
                    (outcome, exit_price, resolved_at or time.time(), signal_id),
                )
            else:
                # El precio de entrada se corrige al del broker para que el
                # registro no muestre un precio que nunca existió.
                conn.execute(
                    "UPDATE signals SET status='resolved', outcome=?, exit_price=?, resolved_at=?, entry_price=? WHERE id=?",
                    (outcome, exit_price, resolved_at or time.time(), entry_price, signal_id),
                )

    def mark_unresolved(self, signal_id: int, reason: str, resolved_at: float | None = None) -> None:
        """Cierra una señal que ya no se puede resolver sin dejarla `pending` para siempre."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE signals SET status='unresolved', outcome='UNKNOWN', resolved_at=?, notes = COALESCE(notes,'') || ? WHERE id=?",
                (resolved_at or time.time(), f"; no resuelta: {reason}", signal_id),
            )

    def set_cycle_outcome(self, signal_id: int, cycle_outcome: str) -> None:
        """Resultado del CICLO de una señal (entrada + martingala si la hubo)."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE signals SET cycle_outcome=? WHERE id=?", (cycle_outcome, signal_id)
            )

    def last_signal(self) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM signals ORDER BY created_at DESC, id DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    # --- estadísticas -----------------------------------------------------
    def day_signals(self, day_start: float) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM signals WHERE created_at >= ? ORDER BY created_at DESC",
                (day_start,),
            ).fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT confirmacion, outcome, cycle_outcome, level, amount FROM signals WHERE status='resolved'"
            ).fetchall()
        buckets: dict[str, dict[str, int]] = {}
        wins = losses = dojis = 0
        for row in rows:
            key = f"{float(row['confirmacion']):.2f}"
            bucket = buckets.setdefault(key, {"win": 0, "loss": 0, "doji": 0, "total": 0})
            outcome = (row["outcome"] or "").upper()
            if outcome == "WIN":
                bucket["win"] += 1
                wins += 1
            elif outcome == "LOSS":
                bucket["loss"] += 1
                losses += 1
            elif outcome == "DOJI":
                bucket["doji"] += 1
                dojis += 1
            bucket["total"] += 1
        # Resultado del CICLO (entrada + G1): es el criterio con el que Del Rey
        # publica su 74%, no el acierto de la entrada suelta.
        cycles = {"win": 0, "win_gale": 0, "loss": 0, "total": 0, "pnl": 0.0}
        for row in rows:
            cycle = (row["cycle_outcome"] or "").upper()
            amount = float(row["amount"] or 0.0)
            if cycle == "WIN":
                cycles["win"] += 1
                cycles["total"] += 1
                cycles["pnl"] += amount * 0.85
            elif cycle == "WIN_GALE":
                cycles["win_gale"] += 1
                cycles["total"] += 1
                cycles["pnl"] += amount * 0.85
            elif cycle == "LOSS":
                cycles["loss"] += 1
                cycles["total"] += 1
                cycles["pnl"] -= amount
        cycle_rate = (
            100 * (cycles["win"] + cycles["win_gale"]) / cycles["total"] if cycles["total"] else None
        )

        by_confirmation = []
        for key in sorted(buckets, key=lambda k: float(k)):
            b = buckets[key]
            decided = b["win"] + b["loss"]
            by_confirmation.append(
                {
                    "confirmacion": float(key),
                    "win": b["win"],
                    "loss": b["loss"],
                    "doji": b["doji"],
                    "total": b["total"],
                    "win_rate": round(100.0 * b["win"] / decided, 2) if decided else None,
                }
            )
        decided_total = wins + losses
        return {
            "resolved": len(rows),
            "win": wins,
            "loss": losses,
            "doji": dojis,
            "win_rate": round(100.0 * wins / decided_total, 2) if decided_total else None,
            "by_confirmation": by_confirmation,
            # Criterio Del Rey: entrada + martingala = un ciclo.
            "cycles": {
                "win": cycles["win"],
                "win_gale": cycles["win_gale"],
                "loss": cycles["loss"],
                "total": cycles["total"],
                "win_rate": round(cycle_rate, 2) if cycle_rate is not None else None,
                "pnl": round(cycles["pnl"], 2),
            },
        }

    # --- ajustes ----------------------------------------------------------
    def set_setting(self, key: str, value: Any) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, json.dumps(value), time.time()),
            )

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except (TypeError, ValueError):
            return default

    def all_settings(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        out: dict[str, Any] = {}
        for row in rows:
            try:
                out[row["key"]] = json.loads(row["value"])
            except (TypeError, ValueError):
                out[row["key"]] = row["value"]
        return out

    # --- ssid -------------------------------------------------------------
    def save_ssid(self, ssid: str) -> None:
        if not ssid:
            return
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO ssid (id, ssid, updated_at) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET ssid=excluded.ssid, updated_at=excluded.updated_at",
                (ssid, time.time()),
            )

    def get_ssid(self) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT ssid FROM ssid WHERE id = 1").fetchone()
        return row["ssid"] if row else None

    # --- log --------------------------------------------------------------
    def log_event(self, kind: str, data: Any = None, limit: int = 500) -> None:
        payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, default=str)
        with self._connect() as conn:
            conn.execute("INSERT INTO events (ts, kind, data) VALUES (?, ?, ?)", (time.time(), kind, payload))
            conn.execute(
                "DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT ?)",
                (limit,),
            )

    def recent_events(self, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (max(1, min(limit, 500)),)
            ).fetchall()
        return [dict(r) for r in rows]
