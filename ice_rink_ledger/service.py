"""Business operations and idempotent request handling."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any

from solver import LedgerError, as_int, check_group_openable, evaluate_cycle, normalize_lengths
from storage import (
    Database,
    canonical_json,
    list_sessions,
    load_cycle_model,
    now_iso,
    require_cycle,
    serialize_reading,
    serialize_session,
)

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")


@dataclass
class Result:
    status: int
    body: dict[str, Any]
    replayed: bool = False


def _id_value(value: Any, field: str, *, default: str | None = None) -> str:
    if value is None:
        if default is not None:
            return default
        raise LedgerError("VALIDATION_ERROR", f"{field} is required", details={"field": field})
    if not isinstance(value, str) or not ID_RE.match(value):
        raise LedgerError(
            "VALIDATION_ERROR",
            f"{field} must be 1-64 characters from letters, digits, '_', '.', ':', '-'",
            details={"field": field, "received": value},
        )
    return value


def _object(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise LedgerError("VALIDATION_ERROR", "JSON request body must be an object")
    return payload


class LedgerService:
    def __init__(self, db_path: str, db: Database | None = None) -> None:
        # The rental subsystem shares the same Database (and therefore the
        # same process write lock and SQLite file) when hosted in one server.
        self.db = db if db is not None else Database(db_path)

    def close(self) -> None:
        # Connections are short-lived; this hook exists for graceful shutdown.
        return None

    @staticmethod
    def _hash_payload(payload: dict[str, Any]) -> str:
        return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()

    def _replay(
        self,
        conn: sqlite3.Connection,
        request_id: str,
        method: str,
        path: str,
        payload_hash: str,
    ) -> Result | None:
        row = conn.execute(
            "SELECT * FROM idempotency_keys WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            return None
        if (
            row["payload_hash"] != payload_hash
            or row["method"] != method
            or row["path"] != path
        ):
            raise LedgerError(
                "IDEMPOTENCY_CONFLICT",
                "request_id was already used with a different request content",
                status=409,
                details={
                    "request_id": request_id,
                    "original_method": row["method"],
                    "original_path": row["path"],
                    "original_status": row["status_code"],
                },
            )
        return Result(
            int(row["status_code"]),
            json.loads(row["response_json"]),
            replayed=True,
        )

    @staticmethod
    def _store_result(
        conn: sqlite3.Connection,
        request_id: str,
        method: str,
        path: str,
        payload_hash: str,
        result: Result,
    ) -> None:
        conn.execute(
            """
            INSERT INTO idempotency_keys
                (request_id, method, path, payload_hash, status_code,
                 response_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request_id,
                method,
                path,
                payload_hash,
                result.status,
                canonical_json(result.body),
                now_iso(),
            ),
        )

    @staticmethod
    def _add_event(
        conn: sqlite3.Connection,
        session_id: str,
        cycle_id: str,
        event_type: str,
        request_id: str | None,
        detail: dict[str, Any],
        at: str | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO session_events
                (session_id, cycle_id, event_type, at, request_id, detail_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id, cycle_id, event_type, at or now_iso(), request_id,
             canonical_json(detail)),
        )

    @staticmethod
    def _public_pass(pass_row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": pass_row["id"],
            "seq": pass_row["seq"],
            "route": pass_row["route"],
            "delta_mm": pass_row["delta_mm"],
            "possible_lengths": pass_row["lengths"],
            "multi_length": bool(pass_row["multi"]),
            "created_at": pass_row["created_at"],
            "request_id": pass_row["request_id"],
        }

    def _cycle_detail(self, conn: sqlite3.Connection, model: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": model["id"],
            "name": model["name"],
            "created_at": model["created_at"],
            "edges": model["edges"],
            "cells": [
                {
                    "id": cell["id"],
                    "position": cell["position"],
                    "initial_mm": cell["initial_mm"],
                    "open_min_mm": cell["open_min_mm"],
                    "open_max_mm": cell["open_max_mm"],
                }
                for cell in sorted(model["cells"].values(), key=lambda c: c["position"])
            ],
            "passes": [self._public_pass(p) for p in model["passes"]],
            "readings": [serialize_reading(r) for r in model["readings"]],
            "sessions": list_sessions(conn, model["id"]),
        }

    # ------------------------------------------------------------------ cycles

    def list_cycles(self) -> Result:
        conn = self.db.read_conn()
        try:
            rows = conn.execute(
                "SELECT id, name, created_at FROM cycles ORDER BY created_at, id"
            ).fetchall()
            return Result(
                200,
                {
                    "cycles": [
                        {"id": r["id"], "name": r["name"], "created_at": r["created_at"]}
                        for r in rows
                    ]
                },
            )
        finally:
            conn.close()

    def create_cycle(self, request_id: str, payload: dict[str, Any]) -> Result:
        payload = _object(payload)
        path = "/api/cycles"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            cycle_id = _id_value(payload.get("id"), "cycle id",
                                default=f"C-{uuid.uuid4().hex[:10]}")
            if conn.execute("SELECT 1 FROM cycles WHERE id=?", (cycle_id,)).fetchone():
                raise LedgerError(
                    "CYCLE_EXISTS", f"cycle {cycle_id!r} already exists", status=409
                )

            name = payload.get("name") or cycle_id
            if not isinstance(name, str) or not name.strip() or len(name) > 120:
                raise LedgerError("VALIDATION_ERROR", "name must be a non-empty string <= 120 chars")

            raw_cells = payload.get("cells")
            if not isinstance(raw_cells, list) or not 1 <= len(raw_cells) <= 8:
                raise LedgerError(
                    "VALIDATION_ERROR", "cells must be a list of 1..8 cell registrations"
                )

            cells: list[dict[str, Any]] = []
            seen: set[str] = set()
            for position, raw_cell in enumerate(raw_cells):
                if not isinstance(raw_cell, dict):
                    raise LedgerError("VALIDATION_ERROR", "each cell must be an object")
                cell_id = _id_value(raw_cell.get("id"), "cell id")
                if cell_id in seen:
                    raise LedgerError("VALIDATION_ERROR", f"duplicate cell id {cell_id!r}")
                seen.add(cell_id)
                initial = as_int(raw_cell.get("initial_mm"), "initial_mm")
                open_min = as_int(raw_cell.get("open_min_mm"), "open_min_mm")
                open_max = as_int(raw_cell.get("open_max_mm"), "open_max_mm")
                if initial < 0:
                    raise LedgerError(
                        "INVALID_INITIAL_THICKNESS",
                        f"cell {cell_id} initial thickness cannot be negative",
                        details={"cell_id": cell_id, "initial_mm": initial},
                    )
                if open_min > open_max:
                    raise LedgerError(
                        "INVALID_OPEN_INTERVAL",
                        f"cell {cell_id} open interval is reversed",
                        details={"cell_id": cell_id, "open_min_mm": open_min,
                                 "open_max_mm": open_max},
                    )
                cells.append(
                    {
                        "id": cell_id,
                        "position": position,
                        "initial_mm": initial,
                        "open_min_mm": open_min,
                        "open_max_mm": open_max,
                    }
                )

            edges: list[list[str]] = []
            edge_keys: set[tuple[str, str]] = set()
            raw_edges = payload.get("edges", [])
            if raw_edges is None:
                raw_edges = []
            if not isinstance(raw_edges, list):
                raise LedgerError("VALIDATION_ERROR", "edges must be a list of [cell_a, cell_b]")
            for pair in raw_edges:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    raise LedgerError("VALIDATION_ERROR", "each edge must be a two-cell pair")
                a = _id_value(pair[0], "edge cell")
                b = _id_value(pair[1], "edge cell")
                if a == b:
                    raise LedgerError("VALIDATION_ERROR", f"edge {a}-{b} is a self-loop")
                if a not in seen or b not in seen:
                    raise LedgerError(
                        "UNKNOWN_CELL", "edge references an unregistered cell",
                        details={"edge": [a, b]},
                    )
                key = tuple(sorted((a, b)))
                if key not in edge_keys:
                    edge_keys.add(key)
                    edges.append([key[0], key[1]])

            created_at = now_iso()
            conn.execute(
                "INSERT INTO cycles (id, name, edges_json, created_at) VALUES (?, ?, ?, ?)",
                (cycle_id, name.strip(), canonical_json(edges), created_at),
            )
            for cell in cells:
                conn.execute(
                    """
                    INSERT INTO cells
                        (cycle_id, id, position, initial_mm, open_min_mm, open_max_mm)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (cycle_id, cell["id"], cell["position"], cell["initial_mm"],
                     cell["open_min_mm"], cell["open_max_mm"]),
                )

            model = load_cycle_model(conn, cycle_id)
            body = {"cycle": self._cycle_detail(conn, model)}
            result = Result(201, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    def get_cycle(self, cycle_id: str) -> Result:
        conn = self.db.read_conn()
        try:
            model = load_cycle_model(conn, cycle_id)
            return Result(200, {"cycle": self._cycle_detail(conn, model)})
        finally:
            conn.close()

    def thickness(self, cycle_id: str) -> Result:
        conn = self.db.read_conn()
        try:
            model = load_cycle_model(conn, cycle_id)
            evaluation = evaluate_cycle(model["cells"], model["passes"], model["readings"])
            return Result(200, {"cycle_id": cycle_id, **evaluation})
        finally:
            conn.close()

    # ------------------------------------------------------------------ passes

    def register_pass(self, cycle_id: str, request_id: str, payload: dict[str, Any]) -> Result:
        payload = _object(payload)
        path = f"/api/cycles/{cycle_id}/passes"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            require_cycle(conn, cycle_id)
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM passes WHERE cycle_id = ?",
                (cycle_id,),
            ).fetchone()
            seq = int(seq_row["next_seq"])
            pass_id = _id_value(payload.get("id"), "pass id", default=f"P{seq}")
            if conn.execute(
                "SELECT 1 FROM passes WHERE cycle_id = ? AND id = ?", (cycle_id, pass_id)
            ).fetchone():
                raise LedgerError("PASS_EXISTS", f"pass {pass_id!r} already exists", status=409)

            raw_route = payload.get("route")
            if not isinstance(raw_route, list) or not raw_route:
                raise LedgerError("VALIDATION_ERROR", "route must be a non-empty list of cell ids")
            route = [_id_value(item, "route cell") for item in raw_route]
            if len(route) != len(set(route)):
                raise LedgerError("VALIDATION_ERROR", "a pass must not revisit a cell in its route")

            model = load_cycle_model(conn, cycle_id)
            unknown = [cell_id for cell_id in route if cell_id not in model["cells"]]
            if unknown:
                raise LedgerError(
                    "UNKNOWN_CELL", "route contains unregistered cells",
                    details={"unknown": unknown},
                )

            edges = {tuple(pair) for pair in model["edges"]}
            if edges:
                for previous, current in zip(route, route[1:]):
                    if tuple(sorted((previous, current))) not in edges:
                        raise LedgerError(
                            "ROUTE_NOT_ADJACENT",
                            "consecutive route cells are not registered as adjacent",
                            details={"pair": [previous, current]},
                        )

            delta = as_int(payload.get("delta_mm"), "delta_mm")
            raw_lengths = payload.get("possible_lengths", payload.get("length"))
            lengths = normalize_lengths(raw_lengths, len(route))

            if len(lengths) > 1:
                ambiguous_count = conn.execute(
                    """
                    SELECT COUNT(*) AS count FROM passes
                    WHERE cycle_id = ? AND json_array_length(lengths_json) > 1
                    """,
                    (cycle_id,),
                ).fetchone()["count"]
                if int(ambiguous_count) >= 5:
                    raise LedgerError(
                        "AMBIGUOUS_PASS_LIMIT",
                        "a cycle may have at most five passes with multiple possible lengths",
                        status=422,
                        details={"ambiguous_passes": int(ambiguous_count)},
                    )

            max_possible_prefix = route[: max(lengths)]
            occupied_by: list[dict[str, Any]] = []
            for session in conn.execute(
                """
                SELECT id, group_json, status FROM sessions
                WHERE cycle_id = ? AND status IN ('active', 'pending_clearance')
                ORDER BY opened_at, rowid
                """,
                (cycle_id,),
            ).fetchall():
                group = json.loads(session["group_json"])
                overlap = [cell_id for cell_id in max_possible_prefix if cell_id in group]
                if overlap:
                    occupied_by.append(
                        {
                            "session_id": session["id"],
                            "status": session["status"],
                            "occupied_cells": overlap,
                        }
                    )
            if occupied_by:
                raise LedgerError(
                    "OCCUPIED_CELL",
                    "new pass may not enter a cell belonging to a session not yet cleared",
                    status=409,
                    details={
                        "possible_prefix_cells": max_possible_prefix,
                        "conflicting_sessions": occupied_by,
                    },
                )

            created_at = now_iso()
            conn.execute(
                """
                INSERT INTO passes
                    (cycle_id, id, seq, route_json, delta_mm, lengths_json,
                     multi_length, created_at, request_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cycle_id,
                    pass_id,
                    seq,
                    canonical_json(route),
                    delta,
                    canonical_json(lengths),
                    1 if len(lengths) > 1 else 0,
                    created_at,
                    request_id,
                ),
            )

            model = load_cycle_model(conn, cycle_id)
            evaluation = evaluate_cycle(model["cells"], model["passes"], model["readings"])
            created = next(p for p in model["passes"] if p["id"] == pass_id)
            body = {
                "pass": self._public_pass(created),
                "evaluation": evaluation,
            }
            result = Result(201, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    # --------------------------------------------------------------- readings

    def _resolve_anchor(
        self, conn: sqlite3.Connection, cycle_id: str, payload: dict[str, Any]
    ) -> tuple[int, str | None, str]:
        anchor = payload.get("anchor")
        if isinstance(anchor, str):
            if anchor == "initial":
                return 0, None, "initial"
            raise LedgerError("VALIDATION_ERROR", "anchor string must be 'initial'")

        anchor_obj = anchor if isinstance(anchor, dict) else {}
        anchor_type = payload.get("anchor_type", anchor_obj.get("type", "initial"))
        if anchor_type == "initial":
            return 0, None, "initial"
        if anchor_type != "pass":
            raise LedgerError(
                "VALIDATION_ERROR", "anchor_type must be 'initial' or 'pass'",
                details={"anchor_type": anchor_type},
            )

        pass_id = (
            payload.get("anchor_pass_id")
            or anchor_obj.get("pass_id")
            or anchor_obj.get("id")
        )
        seq_raw = payload.get(
            "anchor_seq",
            payload.get(
                "anchor_sequence",
                anchor_obj.get("seq", anchor_obj.get("sequence")),
            ),
        )

        if pass_id is not None:
            pass_id = _id_value(pass_id, "anchor_pass_id")
            row = conn.execute(
                "SELECT seq, id FROM passes WHERE cycle_id = ? AND id = ?",
                (cycle_id, pass_id),
            ).fetchone()
            if row is None:
                raise LedgerError(
                    "ANCHOR_PASS_NOT_FOUND",
                    f"anchor pass {pass_id!r} does not exist in this cycle",
                    status=404,
                )
            return int(row["seq"]), row["id"], "pass"

        if seq_raw is not None:
            seq = as_int(seq_raw, "anchor_seq")
            row = conn.execute(
                "SELECT seq, id FROM passes WHERE cycle_id = ? AND seq = ?",
                (cycle_id, seq),
            ).fetchone()
            if row is None:
                raise LedgerError(
                    "ANCHOR_PASS_NOT_FOUND",
                    f"no pass with sequence {seq} exists in this cycle",
                    status=404,
                )
            return int(row["seq"]), row["id"], "pass"

        raise LedgerError(
            "VALIDATION_ERROR",
            "a pass anchor requires anchor_pass_id or anchor_seq",
        )

    def submit_reading(
        self, cycle_id: str, request_id: str, payload: dict[str, Any]
    ) -> Result:
        payload = _object(payload)
        path = f"/api/cycles/{cycle_id}/readings"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            require_cycle(conn, cycle_id)
            model = load_cycle_model(conn, cycle_id)

            cell_id = _id_value(payload.get("cell_id"), "cell_id")
            if cell_id not in model["cells"]:
                raise LedgerError("UNKNOWN_CELL", "reading references an unregistered cell")
            value = as_int(payload.get("value_mm"), "value_mm")
            anchor_seq, anchor_pass_id, anchor_type = self._resolve_anchor(
                conn, cycle_id, payload
            )

            reading_id = _id_value(
                payload.get("id"), "reading id", default=f"R-{uuid.uuid4().hex[:10]}"
            )
            if conn.execute(
                "SELECT 1 FROM readings WHERE cycle_id = ? AND id = ?",
                (cycle_id, reading_id),
            ).fetchone():
                raise LedgerError("READING_EXISTS", f"reading {reading_id!r} already exists", status=409)

            replaces_id = payload.get("replaces_reading_id") or payload.get(
                "replace_reading_id"
            )
            target = None
            if replaces_id is not None:
                replaces_id = _id_value(replaces_id, "replaces_reading_id")
                target = conn.execute(
                    "SELECT * FROM readings WHERE cycle_id = ? AND id = ?",
                    (cycle_id, replaces_id),
                ).fetchone()
                if target is None:
                    raise LedgerError(
                        "READING_NOT_FOUND",
                        f"reading {replaces_id!r} to replace does not exist",
                        status=404,
                    )
                if target["status"] != "active":
                    raise LedgerError(
                        "READING_NOT_ACTIVE",
                        "only the current active reading can be replaced; "
                        "the original record remains retained",
                        status=409,
                        details={"reading_id": replaces_id, "status": target["status"]},
                    )

            created_at = now_iso()
            conn.execute(
                """
                INSERT INTO readings
                    (cycle_id, id, cell_id, value_mm, anchor_type,
                     anchor_pass_id, anchor_seq, status, replaces_id,
                     created_at, request_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                """,
                (
                    cycle_id,
                    reading_id,
                    cell_id,
                    value,
                    anchor_type,
                    anchor_pass_id,
                    anchor_seq,
                    target["id"] if target is not None else None,
                    created_at,
                    request_id,
                ),
            )
            if target is not None:
                conn.execute(
                    "UPDATE readings SET status = 'superseded', superseded_by = ? "
                    "WHERE cycle_id = ? AND id = ?",
                    (reading_id, cycle_id, target["id"]),
                )

            model = load_cycle_model(conn, cycle_id)
            evaluation = evaluate_cycle(model["cells"], model["passes"], model["readings"])

            trigger_at = now_iso()
            trigger = {
                "type": "reading_replacement" if target is not None else "reading_submission",
                "reading_id": reading_id,
                "replaces_reading_id": target["id"] if target is not None else None,
                "request_id": request_id,
                "at": trigger_at,
            }
            affected_session_ids: list[str] = []

            session_rows = conn.execute(
                "SELECT id FROM sessions WHERE cycle_id = ? ORDER BY opened_at, rowid",
                (cycle_id,),
            ).fetchall()
            for session_row in session_rows:
                session = serialize_session(conn, session_row["id"])
                assert session is not None
                failures = check_group_openable(
                    session["cell_ids"], model["cells"], evaluation["ranges"]
                )

                if failures:
                    reason = {
                        "trigger": trigger,
                        "evaluated_at": trigger_at,
                        "failures": failures,
                    }
                    if session["status"] == "active":
                        conn.execute(
                            """
                            UPDATE sessions
                            SET status = 'pending_clearance',
                                pending_reason_json = ?, pending_at = ?
                            WHERE id = ?
                            """,
                            (canonical_json(reason), trigger_at, session["id"]),
                        )
                        self._add_event(
                            conn,
                            session["id"],
                            cycle_id,
                            "pending_clearance",
                            request_id,
                            reason,
                            trigger_at,
                        )
                        # 门岗台账联动：场次转待清场立即停发该场进场额度
                        # （已下发给断网门岗的额度不自动收回）。
                        from gate_ledger import on_pending_clearance_tx

                        on_pending_clearance_tx(
                            conn, session["id"], cycle_id, request_id, trigger_at
                        )
                        affected_session_ids.append(session["id"])
                    elif session["status"] == "pending_clearance":
                        self._add_event(
                            conn,
                            session["id"],
                            cycle_id,
                            "qualification_recheck",
                            request_id,
                            {"trigger": trigger, "latest_failures": failures},
                            trigger_at,
                        )
                        affected_session_ids.append(session["id"])
                elif session["status"] == "pending_clearance":
                    self._add_event(
                        conn,
                        session["id"],
                        cycle_id,
                        "qualification_restored",
                        request_id,
                        {
                            "trigger": trigger,
                            "ranges": {
                                cell_id: evaluation["ranges"][cell_id]
                                for cell_id in session["cell_ids"]
                            },
                            "note": "qualification is restored; clearance is still required",
                        },
                        trigger_at,
                    )
                    affected_session_ids.append(session["id"])

            new_reading_row = conn.execute(
                "SELECT * FROM readings WHERE cycle_id = ? AND id = ?",
                (cycle_id, reading_id),
            ).fetchone()
            sessions = list_sessions(conn, cycle_id)
            body = {
                "reading": serialize_reading(new_reading_row),
                "replaced_reading": serialize_reading(target) if target is not None else None,
                "evaluation": evaluation,
                "sessions": sessions,
                "affected_session_ids": affected_session_ids,
            }
            result = Result(201, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    # --------------------------------------------------------------- sessions

    def list_sessions(self, cycle_id: str) -> Result:
        conn = self.db.read_conn()
        try:
            require_cycle(conn, cycle_id)
            return Result(200, {"cycle_id": cycle_id, "sessions": list_sessions(conn, cycle_id)})
        finally:
            conn.close()

    def get_session(self, session_id: str) -> Result:
        conn = self.db.read_conn()
        try:
            session = serialize_session(conn, session_id)
            if session is None:
                raise LedgerError("SESSION_NOT_FOUND", f"session {session_id!r} does not exist", status=404)
            return Result(200, {"session": session})
        finally:
            conn.close()

    def open_session(self, cycle_id: str, request_id: str, payload: dict[str, Any]) -> Result:
        payload = _object(payload)
        path = f"/api/cycles/{cycle_id}/sessions"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            require_cycle(conn, cycle_id)
            model = load_cycle_model(conn, cycle_id)

            raw_group = payload.get("cell_ids")
            if not isinstance(raw_group, list) or not raw_group:
                raise LedgerError("VALIDATION_ERROR", "cell_ids must be a non-empty list")
            group: list[str] = []
            for item in raw_group:
                cell_id = _id_value(item, "cell_id")
                if cell_id not in model["cells"]:
                    raise LedgerError("UNKNOWN_CELL", "session references an unregistered cell")
                if cell_id in group:
                    raise LedgerError("VALIDATION_ERROR", f"duplicate cell {cell_id!r} in session group")
                group.append(cell_id)

            session_id = _id_value(
                payload.get("id"), "session id", default=f"S-{uuid.uuid4().hex[:10]}"
            )
            if conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone():
                raise LedgerError("SESSION_EXISTS", f"session {session_id!r} already exists", status=409)

            conflicts: list[dict[str, Any]] = []
            for row in conn.execute(
                """
                SELECT id, group_json, status FROM sessions
                WHERE cycle_id = ? AND status IN ('active', 'pending_clearance')
                ORDER BY opened_at, rowid
                """,
                (cycle_id,),
            ).fetchall():
                other_group = json.loads(row["group_json"])
                overlap = sorted(set(group) & set(other_group))
                if overlap:
                    conflicts.append(
                        {
                            "session_id": row["id"],
                            "status": row["status"],
                            "overlapping_cells": overlap,
                        }
                    )
            if conflicts:
                raise LedgerError(
                    "SESSION_OVERLAP",
                    "requested group overlaps a session whose clearance has not been confirmed",
                    status=409,
                    details={"requested_cell_ids": group, "conflicting_sessions": conflicts},
                )

            evaluation = evaluate_cycle(model["cells"], model["passes"], model["readings"])
            failures = check_group_openable(group, model["cells"], evaluation["ranges"])
            if failures:
                raise LedgerError(
                    "SESSION_NOT_OPENABLE",
                    "at least one requested cell is not inside its open interval in every possible scenario",
                    status=422,
                    details={"cell_ids": group, "failures": failures},
                )

            opened_at = now_iso()
            basis = []
            for cell_id in group:
                bounds = evaluation["ranges"][cell_id]
                cell = model["cells"][cell_id]
                basis.append(
                    {
                        "cell_id": cell_id,
                        "possible_min_mm": bounds["min_mm"],
                        "possible_max_mm": bounds["max_mm"],
                        "open_min_mm": cell["open_min_mm"],
                        "open_max_mm": cell["open_max_mm"],
                    }
                )

            conn.execute(
                """
                INSERT INTO sessions
                    (id, cycle_id, group_json, status, opened_at, opened_request_id,
                     basis_json)
                VALUES (?, ?, ?, 'active', ?, ?, ?)
                """,
                (session_id, cycle_id, canonical_json(group), opened_at, request_id,
                 canonical_json(basis)),
            )
            self._add_event(
                conn,
                session_id,
                cycle_id,
                "opened",
                request_id,
                {"cell_ids": group, "basis": basis},
                opened_at,
            )

            # 可选：开场时启用门岗台账并登记同时在场人数上限（第三部分）。
            # 延迟导入避免循环依赖（gate_ledger 从本模块导入 Result）。
            gate_ledger_info = None
            if payload.get("gate_ledger") is not None:
                from gate_ledger import enable_gate_ledger_tx

                gate_ledger_info = enable_gate_ledger_tx(
                    conn, session_id, cycle_id, payload["gate_ledger"], request_id
                )

            session = serialize_session(conn, session_id)
            body = {"session": session, "evaluation": evaluation,
                    "gate_ledger": gate_ledger_info}
            result = Result(201, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    def clear_session(self, session_id: str, request_id: str, payload: dict[str, Any]) -> Result:
        payload = _object(payload if isinstance(payload, dict) else {})
        path = f"/api/sessions/{session_id}/clear"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                raise LedgerError("SESSION_NOT_FOUND", f"session {session_id!r} does not exist", status=404)

            note = payload.get("note")
            if note is not None:
                if not isinstance(note, str) or len(note) > 500:
                    raise LedgerError("VALIDATION_ERROR", "note must be a string <= 500 characters")
                note = note.strip()

            if row["status"] == "cleared":
                session = serialize_session(conn, session_id)
                result = Result(
                    200,
                    {"session": session, "changed": False,
                     "message": "session was already cleared"},
                )
            else:
                previous_status = row["status"]
                # 门岗台账联动（第三部分）：启用门岗台账的场次必须等所有曾获
                # 进场额度的门岗交接完、已核实进场全部结清，才允许确认实际清场；
                # 未启用门岗台账的场次沿用原规则。检查与状态翻转在同一事务内，
                # 因此与回传、停发和养护门禁（OCCUPIED_CELL）保持一致。
                from gate_ledger import assert_clearable_tx

                assert_clearable_tx(conn, session_id)

                cleared_at = now_iso()
                conn.execute(
                    """
                    UPDATE sessions
                    SET status = 'cleared', cleared_at = ?, clear_request_id = ?,
                        clear_note = ?
                    WHERE id = ?
                    """,
                    (cleared_at, request_id, note, session_id),
                )
                self._add_event(
                    conn,
                    session_id,
                    row["cycle_id"],
                    "clearance_confirmed",
                    request_id,
                    {"previous_status": previous_status, "note": note},
                    cleared_at,
                )
                session = serialize_session(conn, session_id)
                result = Result(200, {"session": session, "changed": True})

            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    def get_idempotent_request(self, request_id: str) -> Result:
        conn = self.db.read_conn()
        try:
            row = conn.execute(
                "SELECT * FROM idempotency_keys WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is None:
                raise LedgerError("REQUEST_NOT_FOUND", f"request {request_id!r} is unknown", status=404)
            return Result(
                200,
                {
                    "request_id": request_id,
                    "method": row["method"],
                    "path": row["path"],
                    "status_code": row["status_code"],
                    "response": json.loads(row["response_json"]),
                    "created_at": row["created_at"],
                },
            )
        finally:
            conn.close()
