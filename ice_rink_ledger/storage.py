"""SQLite persistence and read models for the ice-rink ledger."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from solver import LedgerError


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class Database:
    """One SQLite file plus a process-local write lock.

    The write lock makes check-then-act operations atomic inside this process;
    SQLite's immediate transactions also serialize multiple server processes.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.write_lock = threading.RLock()
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        with self.write_lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def read_conn(self) -> sqlite3.Connection:
        return self.connect()

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cycles (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    edges_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cells (
                    cycle_id TEXT NOT NULL REFERENCES cycles(id) ON DELETE CASCADE,
                    id TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    initial_mm INTEGER NOT NULL CHECK (initial_mm >= 0),
                    open_min_mm INTEGER NOT NULL,
                    open_max_mm INTEGER NOT NULL,
                    PRIMARY KEY (cycle_id, id),
                    CHECK (open_min_mm <= open_max_mm)
                );

                CREATE TABLE IF NOT EXISTS passes (
                    cycle_id TEXT NOT NULL REFERENCES cycles(id) ON DELETE CASCADE,
                    id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    route_json TEXT NOT NULL,
                    delta_mm INTEGER NOT NULL,
                    lengths_json TEXT NOT NULL,
                    multi_length INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    PRIMARY KEY (cycle_id, id),
                    UNIQUE (cycle_id, seq)
                );

                CREATE TABLE IF NOT EXISTS readings (
                    cycle_id TEXT NOT NULL REFERENCES cycles(id) ON DELETE CASCADE,
                    id TEXT NOT NULL,
                    cell_id TEXT NOT NULL,
                    value_mm INTEGER NOT NULL,
                    anchor_type TEXT NOT NULL CHECK (anchor_type IN ('initial', 'pass')),
                    anchor_pass_id TEXT,
                    anchor_seq INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'superseded')),
                    replaces_id TEXT,
                    superseded_by TEXT,
                    created_at TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    PRIMARY KEY (cycle_id, id)
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    cycle_id TEXT NOT NULL REFERENCES cycles(id) ON DELETE CASCADE,
                    group_json TEXT NOT NULL,
                    status TEXT NOT NULL
                        CHECK (status IN ('active', 'pending_clearance', 'cleared')),
                    opened_at TEXT NOT NULL,
                    opened_request_id TEXT NOT NULL,
                    basis_json TEXT NOT NULL,
                    pending_reason_json TEXT,
                    pending_at TEXT,
                    cleared_at TEXT,
                    clear_request_id TEXT,
                    clear_note TEXT
                );

                CREATE TABLE IF NOT EXISTS session_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    cycle_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    at TEXT NOT NULL,
                    request_id TEXT,
                    detail_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    request_id TEXT PRIMARY KEY,
                    method TEXT NOT NULL,
                    path TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    status_code INTEGER NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_cells_cycle ON cells(cycle_id, position);
                CREATE INDEX IF NOT EXISTS idx_passes_cycle_seq ON passes(cycle_id, seq);
                CREATE INDEX IF NOT EXISTS idx_readings_cycle_status
                    ON readings(cycle_id, status);
                CREATE INDEX IF NOT EXISTS idx_sessions_cycle_status
                    ON sessions(cycle_id, status);
                CREATE INDEX IF NOT EXISTS idx_events_session
                    ON session_events(session_id, id);
                """
            )
        finally:
            conn.close()


def parse_json(raw: str | None, default: Any) -> Any:
    if raw is None:
        return default
    return json.loads(raw)


def cycle_exists(conn: sqlite3.Connection, cycle_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM cycles WHERE id = ?", (cycle_id,)).fetchone()
    return row is not None


def require_cycle(conn: sqlite3.Connection, cycle_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM cycles WHERE id = ?", (cycle_id,)).fetchone()
    if row is None:
        raise LedgerError(
            "CYCLE_NOT_FOUND", f"cycle {cycle_id!r} does not exist", status=404
        )
    return row


def load_cycle_model(conn: sqlite3.Connection, cycle_id: str) -> dict[str, Any]:
    cycle = require_cycle(conn, cycle_id)
    cell_rows = conn.execute(
        "SELECT * FROM cells WHERE cycle_id = ? ORDER BY position, id", (cycle_id,)
    ).fetchall()
    cells = {row["id"]: dict(row) for row in cell_rows}

    pass_rows = conn.execute(
        "SELECT * FROM passes WHERE cycle_id = ? ORDER BY seq", (cycle_id,)
    ).fetchall()
    passes = []
    for row in pass_rows:
        item = dict(row)
        item["route"] = parse_json(item.pop("route_json"), [])
        item["lengths"] = parse_json(item.pop("lengths_json"), [])
        item["multi"] = bool(item.pop("multi_length"))
        passes.append(item)

    reading_rows = conn.execute(
        "SELECT * FROM readings WHERE cycle_id = ? ORDER BY created_at, rowid",
        (cycle_id,),
    ).fetchall()
    readings = [dict(row) for row in reading_rows]

    return {
        "id": cycle["id"],
        "name": cycle["name"],
        "edges": parse_json(cycle["edges_json"], []),
        "created_at": cycle["created_at"],
        "cells": cells,
        "passes": passes,
        "readings": readings,
    }


def serialize_reading(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item.pop("cycle_id", None)
    return item


def serialize_session(
    conn: sqlite3.Connection, session_id: str
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    if row is None:
        return None
    session = dict(row)
    group = parse_json(session.pop("group_json"), [])
    basis = parse_json(session.pop("basis_json"), [])
    pending_reason = parse_json(session.pop("pending_reason_json"), None)
    events = [
        {
            "id": event["id"],
            "event_type": event["event_type"],
            "at": event["at"],
            "request_id": event["request_id"],
            "detail": parse_json(event["detail_json"], {}),
        }
        for event in conn.execute(
            "SELECT * FROM session_events WHERE session_id = ? ORDER BY id",
            (session_id,),
        ).fetchall()
    ]
    return {
        "id": session["id"],
        "cycle_id": session["cycle_id"],
        "cell_ids": group,
        "status": session["status"],
        "opened_at": session["opened_at"],
        "opened_request_id": session["opened_request_id"],
        "basis": basis,
        "pending_reason": pending_reason,
        "pending_at": session["pending_at"],
        "cleared_at": session["cleared_at"],
        "clear_request_id": session["clear_request_id"],
        "clear_note": session["clear_note"],
        "events": events,
    }


def list_sessions(conn: sqlite3.Connection, cycle_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id FROM sessions WHERE cycle_id = ? ORDER BY opened_at, rowid",
        (cycle_id,),
    ).fetchall()
    return [serialize_session(conn, row["id"]) for row in rows]  # type: ignore[return-value]
