"""Skate-rental ledger use cases: shoes, group reservations, the integer
ledger clock, the priority retention (承诺/待调剂) algorithm, concrete
pickup/return handling and idempotent request replay.

Concurrency model is identical to the maintenance ledger: every mutating
operation runs inside one SQLite ``BEGIN IMMEDIATE`` transaction guarded by
the shared process write lock, so pickup / return / clock advance /
reservation / repair operations are linearizable with some serial order.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from typing import Any

from rental_solver import (
    INF_TIME,
    assignment_is_feasible,
    normalize_options,
    normalize_size,
    normalize_style,
    solve_arrangement,
)
from service import Result
from storage import Database, canonical_json, now_iso, parse_json
from solver import LedgerError, as_int

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")

ORDER_STATUSES = (
    "committed",          # 承诺：在按受理顺序取舍后保留，且有完整可行安排
    "pending_adjustment", # 待调剂：本轮取舍被跳过，不可领鞋，可在重算后恢复
    "picked_up",          # 已领出：整组已逐人确认实际领鞋
    "returned",           # 实际归还：组内每双鞋均已分别确认归还
    "expired",            # 失效：未领鞋订单到达归还时刻
    "canceled",           # 取消：领鞋前整单取消
)
ACTIVE_PLAN_STATUSES = ("committed", "pending_adjustment")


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


def init_rental_schema(db: Database) -> None:
    conn = db.connect()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS rental_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                clock INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO rental_meta (id, clock) VALUES (1, 0);

            CREATE TABLE IF NOT EXISTS rental_shoes (
                id TEXT PRIMARY KEY,
                size TEXT NOT NULL,
                style TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'available'
                    CHECK (status IN ('available', 'disabled')),
                disabled_reason TEXT,
                disabled_at INTEGER,
                created_at TEXT NOT NULL,
                created_request_id TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_rental_shoes_status ON rental_shoes(status);

            CREATE TABLE IF NOT EXISTS rental_orders (
                id TEXT PRIMARY KEY,
                accept_seq INTEGER NOT NULL UNIQUE,
                start_time INTEGER NOT NULL,
                end_time INTEGER NOT NULL,
                status TEXT NOT NULL CHECK (status IN
                    ('committed','pending_adjustment','picked_up','returned',
                     'expired','canceled')),
                members_json TEXT NOT NULL,
                plan_json TEXT,
                plan_reason_json TEXT,
                note TEXT,
                created_at TEXT NOT NULL,
                created_request_id TEXT NOT NULL,
                picked_at INTEGER,
                pickup_request_id TEXT,
                pickup_note TEXT,
                returned_at INTEGER,
                expired_at INTEGER,
                canceled_at INTEGER,
                cancel_request_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_rental_orders_status
                ON rental_orders(status);
            CREATE INDEX IF NOT EXISTS idx_rental_orders_seq
                ON rental_orders(accept_seq);

            CREATE TABLE IF NOT EXISTS rental_loan_lines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT NOT NULL REFERENCES rental_orders(id) ON DELETE CASCADE,
                shoe_id TEXT NOT NULL REFERENCES rental_shoes(id),
                member_id TEXT NOT NULL,
                picked_at INTEGER NOT NULL,
                returned_at INTEGER,
                needs_repair INTEGER NOT NULL DEFAULT 0,
                return_note TEXT,
                return_request_id TEXT,
                UNIQUE (order_id, member_id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_rental_active_shoe
                ON rental_loan_lines(shoe_id) WHERE returned_at IS NULL;
            CREATE INDEX IF NOT EXISTS idx_rental_loans_order
                ON rental_loan_lines(order_id);

            CREATE TABLE IF NOT EXISTS rental_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT REFERENCES rental_orders(id) ON DELETE CASCADE,
                shoe_id TEXT,
                event_type TEXT NOT NULL,
                at_clock INTEGER NOT NULL,
                at_iso TEXT NOT NULL,
                request_id TEXT,
                detail_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_rental_events_order
                ON rental_events(order_id, id);
            CREATE INDEX IF NOT EXISTS idx_rental_events_shoe
                ON rental_events(shoe_id, id);
            """
        )
    finally:
        conn.close()


class RentalService:
    """All skate-rental use cases against the shared SQLite database."""

    def __init__(self, db: Database) -> None:
        self.db = db
        init_rental_schema(db)

    def close(self) -> None:
        return None

    # ------------------------------------------------------------- idempotency

    @staticmethod
    def _hash_payload(payload: dict[str, Any]) -> str:
        import hashlib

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
        if row["payload_hash"] != payload_hash or row["method"] != method or row["path"] != path:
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
            (request_id, method, path, payload_hash, result.status,
             canonical_json(result.body), now_iso()),
        )

    @staticmethod
    def _add_event(
        conn: sqlite3.Connection,
        event_type: str,
        at_clock: int,
        request_id: str | None,
        detail: dict[str, Any],
        *,
        order_id: str | None = None,
        shoe_id: str | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO rental_events
                (order_id, shoe_id, event_type, at_clock, at_iso,
                 request_id, detail_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (order_id, shoe_id, event_type, at_clock, now_iso(), request_id,
             canonical_json(detail)),
        )

    # ------------------------------------------------------------- read model

    @staticmethod
    def _clock(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT clock FROM rental_meta WHERE id = 1").fetchone()
        return int(row["clock"]) if row else 0

    def _active_loan_map(self, conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
        rows = conn.execute(
            """
            SELECT l.*, o.start_time AS order_start, o.end_time AS order_end,
                   o.status AS order_status
            FROM rental_loan_lines l
            JOIN rental_orders o ON o.id = l.order_id
            WHERE l.returned_at IS NULL
            """
        ).fetchall()
        return {row["shoe_id"]: row for row in rows}

    def _serialize_shoe(
        self,
        row: sqlite3.Row,
        active_loans: dict[str, sqlite3.Row],
        clock: int,
    ) -> dict[str, Any]:
        loan = active_loans.get(row["id"])
        active_loan = None
        overdue = False
        if loan is not None:
            active_loan = {
                "order_id": loan["order_id"],
                "member_id": loan["member_id"],
                "picked_at_clock": int(loan["picked_at"]),
            }
            overdue = clock >= int(loan["order_end"])
        return {
            "id": row["id"],
            "size": row["size"],
            "style": row["style"],
            "status": row["status"],
            "disabled_reason": row["disabled_reason"],
            "disabled_at_clock": row["disabled_at"],
            "created_at": row["created_at"],
            "active_loan": active_loan,
            "overdue": overdue,
        }

    def _serialize_order(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        returns = [
            {
                "shoe_id": line["shoe_id"],
                "member_id": line["member_id"],
                "picked_at_clock": int(line["picked_at"]),
                "returned_at_clock": line["returned_at"],
                "needs_repair": bool(line["needs_repair"]),
                "note": line["return_note"],
                "request_id": line["return_request_id"],
            }
            for line in conn.execute(
                "SELECT * FROM rental_loan_lines WHERE order_id = ? ORDER BY id",
                (row["id"],),
            ).fetchall()
        ]
        events = [
            {
                "id": event["id"],
                "event_type": event["event_type"],
                "at_clock": int(event["at_clock"]),
                "at": event["at_iso"],
                "request_id": event["request_id"],
                "detail": parse_json(event["detail_json"], {}),
            }
            for event in conn.execute(
                "SELECT * FROM rental_events WHERE order_id = ? ORDER BY id",
                (row["id"],),
            ).fetchall()
        ]
        return {
            "id": row["id"],
            "accept_seq": int(row["accept_seq"]),
            "start": int(row["start_time"]),
            "end": int(row["end_time"]),
            "status": row["status"],
            "members": parse_json(row["members_json"], []),
            "plan": parse_json(row["plan_json"], None),
            "pending_reason": parse_json(row["plan_reason_json"], None),
            "note": row["note"],
            "created_at": row["created_at"],
            "created_request_id": row["created_request_id"],
            "picked_at_clock": row["picked_at"],
            "pickup_request_id": row["pickup_request_id"],
            "pickup_note": row["pickup_note"],
            "returned_at_clock": row["returned_at"],
            "expired_at_clock": row["expired_at"],
            "canceled_at_clock": row["canceled_at"],
            "cancel_request_id": row["cancel_request_id"],
            "returns": returns,
            "events": events,
        }

    def _snapshot(self, conn: sqlite3.Connection) -> dict[str, Any]:
        clock = self._clock(conn)
        active_loans = self._active_loan_map(conn)
        shoe_rows = conn.execute("SELECT * FROM rental_shoes ORDER BY rowid").fetchall()
        shoes = [self._serialize_shoe(row, active_loans, clock) for row in shoe_rows]
        order_rows = conn.execute(
            "SELECT * FROM rental_orders ORDER BY accept_seq, rowid"
        ).fetchall()
        orders = [self._serialize_order(conn, row) for row in order_rows]
        counts = {status: 0 for status in ORDER_STATUSES}
        for order in orders:
            counts[order["status"]] = counts.get(order["status"], 0) + 1
        shoe_counts = {"available": 0, "disabled": 0}
        for shoe in shoes:
            shoe_counts[shoe["status"]] = shoe_counts.get(shoe["status"], 0) + 1
        return {
            "service": "ice-rink-rental",
            "clock": clock,
            "counts": {"orders": counts, "shoes": shoe_counts,
                       "active_loans": len(active_loans)},
            "retention": {
                "committed_order_ids": [
                    order["id"] for order in orders if order["status"] == "committed"
                ],
                "pending_order_ids": [
                    order["id"] for order in orders
                    if order["status"] == "pending_adjustment"
                ],
            },
            "shoes": shoes,
            "orders": orders,
        }

    def ledger(self) -> Result:
        conn = self.db.read_conn()
        try:
            return Result(200, self._snapshot(conn))
        finally:
            conn.close()

    def list_shoes(self) -> Result:
        conn = self.db.read_conn()
        try:
            snapshot = self._snapshot(conn)
            return Result(200, {"clock": snapshot["clock"], "shoes": snapshot["shoes"]})
        finally:
            conn.close()

    def list_orders(self) -> Result:
        conn = self.db.read_conn()
        try:
            snapshot = self._snapshot(conn)
            return Result(
                200,
                {
                    "clock": snapshot["clock"],
                    "retention": snapshot["retention"],
                    "orders": snapshot["orders"],
                },
            )
        finally:
            conn.close()

    def get_order(self, order_id: str) -> Result:
        conn = self.db.read_conn()
        try:
            row = conn.execute(
                "SELECT * FROM rental_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise LedgerError(
                    "RENTAL_ORDER_NOT_FOUND",
                    f"rental order {order_id!r} does not exist", status=404,
                )
            return Result(200, {"clock": self._clock(conn),
                                "order": self._serialize_order(conn, row)})
        finally:
            conn.close()

    # ------------------------------------------------- retention recomputation

    def _expire_due_orders(
        self, conn: sqlite3.Connection, clock: int, request_id: str | None,
        trigger: dict[str, Any],
    ) -> list[str]:
        due = conn.execute(
            """
            SELECT id, end_time FROM rental_orders
            WHERE status IN ('committed', 'pending_adjustment') AND end_time <= ?
            ORDER BY accept_seq
            """,
            (clock,),
        ).fetchall()
        expired: list[str] = []
        for row in due:
            conn.execute(
                "UPDATE rental_orders SET status = 'expired', expired_at = ? WHERE id = ?",
                (clock, row["id"]),
            )
            self._add_event(
                conn, "order_expired", clock, request_id,
                {"trigger": trigger, "end": int(row["end_time"]), "clock": clock},
                order_id=row["id"],
            )
            expired.append(row["id"])
        return expired

    def recompute_retention(
        self,
        conn: sqlite3.Connection,
        clock: int,
        request_id: str | None,
        trigger: dict[str, Any],
    ) -> dict[str, Any]:
        """Expire due orders and run the acceptance-order greedy retention.

        Rebuilds the committed set from scratch in original acceptance order:
        an order is retained iff the whole retained prefix plus itself still
        has a complete feasible shoe arrangement.  Skipped orders become
        待调剂.  Transitions and plan changes are audited as events.
        """
        expired_ids = self._expire_due_orders(conn, clock, request_id, trigger)

        shoe_rows = conn.execute("SELECT * FROM rental_shoes").fetchall()
        available_shoes = [dict(row) for row in shoe_rows if row["status"] == "available"]

        block_map: dict[str, list[tuple[int, int]]] = {row["id"]: [] for row in shoe_rows}
        overdue_shoe_ids: set[str] = set()
        loan_rows = conn.execute(
            """
            SELECT l.shoe_id AS shoe_id, l.order_id AS order_id,
                   o.start_time AS order_start, o.end_time AS order_end
            FROM rental_loan_lines l
            JOIN rental_orders o ON o.id = l.order_id
            WHERE l.returned_at IS NULL
            """
        ).fetchall()
        for loan in loan_rows:
            shoe_id = loan["shoe_id"]
            if clock >= int(loan["order_end"]):
                # Overdue and not physically returned: the shoe is excluded
                # from every future arrangement until its return is confirmed.
                block_map.setdefault(shoe_id, []).append(
                    (int(loan["order_start"]), INF_TIME)
                )
                overdue_shoe_ids.add(shoe_id)
            else:
                # Before the due moment the scheduled [start, end) occupation
                # still lets later reservations plan the same shoe at end.
                block_map.setdefault(shoe_id, []).append(
                    (int(loan["order_start"]), int(loan["order_end"]))
                )

        order_rows = conn.execute(
            """
            SELECT * FROM rental_orders
            WHERE status IN ('committed', 'pending_adjustment')
            ORDER BY accept_seq, rowid
            """
        ).fetchall()
        models: list[dict[str, Any]] = []
        for row in order_rows:
            models.append(
                {
                    "id": row["id"],
                    "start": int(row["start_time"]),
                    "end": int(row["end_time"]),
                    "members": parse_json(row["members_json"], []),
                }
            )

        retained_models: list[dict[str, Any]] = []
        retained_ids: list[str] = []
        skip_reasons: dict[str, dict[str, Any]] = {}
        for model in models:
            candidate = retained_models + [model]
            solution = solve_arrangement(candidate, available_shoes, block_map)
            if solution is not None:
                retained_models.append(model)
                retained_ids.append(str(model["id"]))
            else:
                alone = solve_arrangement([model], available_shoes, block_map)
                skip_reasons[str(model["id"])] = {
                    "reason": (
                        "order_not_feasible_even_alone"
                        if not retained_ids and alone is None
                        else "cannot_join_retained_set"
                    ),
                    "clock": clock,
                    "feasible_alone": alone is not None,
                    "retained_order_ids": list(retained_ids),
                    "trigger": trigger,
                }

        final_plans: dict[str, dict[str, str]] = {}
        if retained_models:
            final_solution = solve_arrangement(retained_models, available_shoes, block_map)
            if final_solution is None:  # defensive; prefix success implies this
                raise LedgerError(
                    "RETENTION_INCONSISTENT",
                    "the retained reservation set lost its feasible arrangement",
                    status=500,
                )
            final_plans = final_solution

        pending_ids: list[str] = []
        for row in order_rows:
            order_id = row["id"]
            old_status = row["status"]
            if order_id in retained_ids:
                plan = final_plans.get(order_id, {})
                plan_json = canonical_json(plan)
                old_plan = parse_json(row["plan_json"], None)
                if old_status == "pending_adjustment":
                    conn.execute(
                        """
                        UPDATE rental_orders
                        SET status = 'committed', plan_json = ?, plan_reason_json = NULL
                        WHERE id = ?
                        """,
                        (plan_json, order_id),
                    )
                    self._add_event(
                        conn, "commitment_restored", clock, request_id,
                        {"trigger": trigger, "plan": plan, "clock": clock},
                        order_id=order_id,
                    )
                else:
                    conn.execute(
                        "UPDATE rental_orders SET status = 'committed', plan_json = ?, "
                        "plan_reason_json = NULL WHERE id = ?",
                        (plan_json, order_id),
                    )
                    if old_plan is not None and old_plan != plan:
                        self._add_event(
                            conn, "plan_rearranged", clock, request_id,
                            {
                                "trigger": trigger,
                                "previous_plan": old_plan,
                                "new_plan": plan,
                                "clock": clock,
                            },
                            order_id=order_id,
                        )
            else:
                pending_ids.append(order_id)
                reason = skip_reasons[order_id]
                reason_json = canonical_json(reason)
                if old_status == "committed":
                    conn.execute(
                        """
                        UPDATE rental_orders
                        SET status = 'pending_adjustment', plan_json = NULL,
                            plan_reason_json = ?
                        WHERE id = ?
                        """,
                        (reason_json, order_id),
                    )
                    self._add_event(
                        conn, "moved_to_adjustment", clock, request_id,
                        {"trigger": trigger, "reason": reason, "clock": clock},
                        order_id=order_id,
                    )
                else:
                    conn.execute(
                        "UPDATE rental_orders SET plan_reason_json = ? WHERE id = ?",
                        (reason_json, order_id),
                    )

        return {
            "clock": clock,
            "expired_order_ids": expired_ids,
            "overdue_shoe_ids": sorted(overdue_shoe_ids),
            "committed_order_ids": retained_ids,
            "pending_order_ids": pending_ids,
        }

    # ------------------------------------------------------------------ shoes

    def add_shoes(self, request_id: str, payload: dict[str, Any]) -> Result:
        payload = _object(payload)
        path = "/api/rental/shoes"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            raw_shoes = payload.get("shoes")
            if raw_shoes is None:
                raw_shoes = [payload]
            if not isinstance(raw_shoes, list) or not 1 <= len(raw_shoes) <= 100:
                raise LedgerError(
                    "VALIDATION_ERROR",
                    "provide a shoe object or a 'shoes' list of 1..100 shoe objects",
                )

            parsed: list[dict[str, str]] = []
            seen: set[str] = set()
            for raw in raw_shoes:
                if not isinstance(raw, dict):
                    raise LedgerError("VALIDATION_ERROR", "each shoe must be an object")
                shoe_id = _id_value(raw.get("id"), "shoe id")
                if shoe_id in seen:
                    raise LedgerError(
                        "VALIDATION_ERROR", f"duplicate shoe id {shoe_id!r} in request"
                    )
                seen.add(shoe_id)
                if conn.execute(
                    "SELECT 1 FROM rental_shoes WHERE id = ?", (shoe_id,)
                ).fetchone():
                    raise LedgerError(
                        "SHOE_EXISTS", f"shoe {shoe_id!r} already exists", status=409
                    )
                size = normalize_size(raw.get("size"))
                style = normalize_style(raw.get("style"))
                parsed.append({"id": shoe_id, "size": size, "style": style})

            created_at = now_iso()
            clock = self._clock(conn)
            trigger = {"type": "shoes_added", "request_id": request_id,
                       "shoe_ids": [item["id"] for item in parsed]}
            for shoe in parsed:
                conn.execute(
                    """
                    INSERT INTO rental_shoes
                        (id, size, style, status, created_at, created_request_id)
                    VALUES (?, ?, ?, 'available', ?, ?)
                    """,
                    (shoe["id"], shoe["size"], shoe["style"], created_at, request_id),
                )
                self._add_event(
                    conn, "shoe_added", clock, request_id,
                    {"shoe": shoe, "trigger": trigger}, shoe_id=shoe["id"],
                )

            summary = self.recompute_retention(conn, clock, request_id, trigger)
            body = self._snapshot(conn)
            body.update({
                "added_shoe_ids": [item["id"] for item in parsed],
                "retention_recheck": summary,
            })
            result = Result(201, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    def _set_shoe_status(
        self,
        shoe_id: str,
        request_id: str,
        payload: dict[str, Any],
        *,
        target: str,
        path_suffix: str,
        event_type: str,
    ) -> Result:
        payload = _object(payload if isinstance(payload, dict) else {})
        path = f"/api/rental/shoes/{shoe_id}/{path_suffix}"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            row = conn.execute(
                "SELECT * FROM rental_shoes WHERE id = ?", (shoe_id,)
            ).fetchone()
            if row is None:
                raise LedgerError(
                    "SHOE_NOT_FOUND", f"shoe {shoe_id!r} does not exist", status=404
                )
            note = payload.get("reason") or payload.get("note")
            if note is not None:
                if not isinstance(note, str) or len(note) > 500:
                    raise LedgerError(
                        "VALIDATION_ERROR", "reason/note must be a string <= 500 chars"
                    )
                note = note.strip() or None

            clock = self._clock(conn)
            active = conn.execute(
                "SELECT id FROM rental_loan_lines WHERE shoe_id = ? AND returned_at IS NULL",
                (shoe_id,),
            ).fetchone()
            if target == "disabled" and active is not None:
                raise LedgerError(
                    "SHOE_IN_USE",
                    "a shoe currently lent out cannot be disabled; confirm its return "
                    "(and mark repair if needed) first",
                    status=409,
                    details={"shoe_id": shoe_id},
                )

            changed = row["status"] != target
            if changed:
                if target == "disabled":
                    conn.execute(
                        """
                        UPDATE rental_shoes SET status = 'disabled',
                            disabled_reason = ?, disabled_at = ?
                        WHERE id = ?
                        """,
                        (note or "sent for repair", clock, shoe_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE rental_shoes SET status = 'available',
                            disabled_reason = NULL, disabled_at = NULL
                        WHERE id = ?
                        """,
                        (shoe_id,),
                    )
                self._add_event(
                    conn, event_type, clock, request_id,
                    {"previous_status": row["status"], "new_status": target, "reason": note},
                    shoe_id=shoe_id,
                )

            trigger = {"type": event_type, "request_id": request_id, "shoe_id": shoe_id}
            summary = self.recompute_retention(conn, clock, request_id, trigger)
            snapshot = self._snapshot(conn)
            shoe = next(item for item in snapshot["shoes"] if item["id"] == shoe_id)
            body = {
                **snapshot,
                "shoe": shoe,
                "changed": changed,
                "retention_recheck": summary,
            }
            result = Result(200, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    def disable_shoe(self, shoe_id: str, request_id: str, payload: dict[str, Any]) -> Result:
        return self._set_shoe_status(
            shoe_id, request_id, payload, target="disabled",
            path_suffix="disable", event_type="shoe_disabled",
        )

    def restore_shoe(self, shoe_id: str, request_id: str, payload: dict[str, Any]) -> Result:
        return self._set_shoe_status(
            shoe_id, request_id, payload, target="available",
            path_suffix="restore", event_type="shoe_restored",
        )

    # ------------------------------------------------------------------ clock

    def advance_clock(self, request_id: str, payload: dict[str, Any]) -> Result:
        payload = _object(payload)
        path = "/api/rental/clock/advance"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            old_clock = self._clock(conn)
            if "to" in payload and payload.get("to") is not None:
                new_clock = as_int(payload.get("to"), "to")
                if new_clock < 0:
                    raise LedgerError("VALIDATION_ERROR", "clock target must be >= 0")
            elif "delta" in payload and payload.get("delta") is not None:
                delta = as_int(payload.get("delta"), "delta")
                if delta < 0:
                    raise LedgerError(
                        "CLOCK_NOT_MONOTONIC",
                        "the ledger clock only moves forward; use a non-negative delta",
                        status=409,
                    )
                new_clock = old_clock + delta
            else:
                raise LedgerError(
                    "VALIDATION_ERROR", "provide {'to': integer} or {'delta': integer}"
                )
            if new_clock < old_clock:
                raise LedgerError(
                    "CLOCK_NOT_MONOTONIC",
                    "the ledger clock only moves forward",
                    status=409,
                    details={"current_clock": old_clock, "requested_clock": new_clock},
                )

            conn.execute("UPDATE rental_meta SET clock = ? WHERE id = 1", (new_clock,))
            trigger = {
                "type": "clock_advance", "request_id": request_id,
                "from_clock": old_clock, "to_clock": new_clock,
            }
            summary = self.recompute_retention(conn, new_clock, request_id, trigger)
            snapshot = self._snapshot(conn)
            body = {
                **snapshot,
                "previous_clock": old_clock,
                "advanced": new_clock > old_clock,
                "expired_order_ids": summary["expired_order_ids"],
                "overdue_shoe_ids": summary["overdue_shoe_ids"],
            }
            result = Result(200, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    # ----------------------------------------------------------------- orders

    def create_order(self, request_id: str, payload: dict[str, Any]) -> Result:
        payload = _object(payload)
        path = "/api/rental/orders"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            clock = self._clock(conn)
            start = as_int(payload.get("start", payload.get("start_time")), "start")
            end = as_int(payload.get("end", payload.get("end_time")), "end")
            if start < 0:
                raise LedgerError("VALIDATION_ERROR", "start must be a non-negative integer")
            if start < clock:
                raise LedgerError(
                    "START_BEFORE_CLOCK",
                    "a reservation start must not be earlier than the current ledger clock",
                    status=400,
                    details={"clock": clock, "start": start},
                )
            if end <= start:
                raise LedgerError(
                    "INVALID_INTERVAL",
                    "the return moment must be strictly later than the start moment "
                    "(half-open interval [start, end))",
                    status=400,
                    details={"start": start, "end": end},
                )

            raw_members = payload.get("members")
            if not isinstance(raw_members, list) or not 1 <= len(raw_members) <= 50:
                raise LedgerError(
                    "VALIDATION_ERROR", "members must be a list of 1..50 group members"
                )
            members: list[dict[str, Any]] = []
            member_ids: set[str] = set()
            for index, raw_member in enumerate(raw_members):
                if not isinstance(raw_member, dict):
                    raise LedgerError("VALIDATION_ERROR", "each member must be an object")
                member_id = raw_member.get("id") or f"M{index + 1}"
                if not isinstance(member_id, str) or not member_id.strip() or len(member_id) > 64:
                    raise LedgerError(
                        "VALIDATION_ERROR",
                        f"member id at position {index} must be a non-empty string <= 64 chars",
                    )
                member_id = member_id.strip()
                if member_id in member_ids:
                    raise LedgerError(
                        "VALIDATION_ERROR", f"duplicate member id {member_id!r} in order"
                    )
                member_ids.add(member_id)
                options = normalize_options(raw_member.get("options"))
                members.append({"id": member_id, "options": options})

            order_id = _id_value(
                payload.get("id"), "order id", default=f"R-{uuid.uuid4().hex[:10]}"
            )
            if conn.execute(
                "SELECT 1 FROM rental_orders WHERE id = ?", (order_id,)
            ).fetchone():
                raise LedgerError(
                    "ORDER_EXISTS", f"rental order {order_id!r} already exists", status=409
                )
            seq_row = conn.execute(
                "SELECT COALESCE(MAX(accept_seq), 0) + 1 AS next_seq FROM rental_orders"
            ).fetchone()
            accept_seq = int(seq_row["next_seq"])

            note = payload.get("note")
            if note is not None:
                if not isinstance(note, str) or len(note) > 500:
                    raise LedgerError("VALIDATION_ERROR", "note must be a string <= 500 chars")
                note = note.strip() or None

            created_at = now_iso()
            # Insert tentatively as committed; the retention rebuild in the
            # same transaction downgrades it to pending_adjustment if the
            # acceptance-order greedy cannot retain the whole set.
            conn.execute(
                """
                INSERT INTO rental_orders
                    (id, accept_seq, start_time, end_time, status, members_json,
                     plan_json, note, created_at, created_request_id)
                VALUES (?, ?, ?, ?, 'committed', ?, NULL, ?, ?, ?)
                """,
                (order_id, accept_seq, start, end, canonical_json(members),
                 note, created_at, request_id),
            )
            self._add_event(
                conn, "order_created", clock, request_id,
                {
                    "accept_seq": accept_seq,
                    "interval": [start, end],
                    "members": members,
                    "note": note,
                },
                order_id=order_id,
            )

            trigger = {"type": "order_created", "request_id": request_id,
                       "order_id": order_id, "accept_seq": accept_seq}
            summary = self.recompute_retention(conn, clock, request_id, trigger)
            snapshot = self._snapshot(conn)
            order = next(item for item in snapshot["orders"] if item["id"] == order_id)
            body = {
                **snapshot,
                "order": order,
                "retention_recheck": summary,
                "committed": order["status"] == "committed",
            }
            result = Result(201, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    def cancel_order(self, order_id: str, request_id: str, payload: dict[str, Any]) -> Result:
        payload = _object(payload if isinstance(payload, dict) else {})
        path = f"/api/rental/orders/{order_id}/cancel"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            row = conn.execute(
                "SELECT * FROM rental_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise LedgerError(
                    "RENTAL_ORDER_NOT_FOUND",
                    f"rental order {order_id!r} does not exist", status=404,
                )
            clock = self._clock(conn)
            note = payload.get("note")
            if note is not None:
                if not isinstance(note, str) or len(note) > 500:
                    raise LedgerError("VALIDATION_ERROR", "note must be a string <= 500 chars")
                note = note.strip() or None

            if row["status"] not in ACTIVE_PLAN_STATUSES:
                raise LedgerError(
                    "ORDER_NOT_CANCELLABLE",
                    "only an order not yet picked up can be cancelled as a whole",
                    status=409,
                    details={"order_id": order_id, "status": row["status"]},
                )

            previous_status = row["status"]
            conn.execute(
                """
                UPDATE rental_orders
                SET status = 'canceled', canceled_at = ?, cancel_request_id = ?
                WHERE id = ?
                """,
                (clock, request_id, order_id),
            )
            self._add_event(
                conn, "order_canceled", clock, request_id,
                {"previous_status": previous_status, "note": note},
                order_id=order_id,
            )

            trigger = {"type": "order_canceled", "request_id": request_id,
                       "order_id": order_id}
            summary = self.recompute_retention(conn, clock, request_id, trigger)
            snapshot = self._snapshot(conn)
            order = next(item for item in snapshot["orders"] if item["id"] == order_id)
            body = {**snapshot, "order": order, "changed": True,
                    "retention_recheck": summary}
            result = Result(200, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    def pickup_order(self, order_id: str, request_id: str, payload: dict[str, Any]) -> Result:
        payload = _object(payload)
        path = f"/api/rental/orders/{order_id}/pickup"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            clock = self._clock(conn)
            # Expiry is normally driven by clock advance; keep the invariant
            # for any entry path as well.
            self._expire_due_orders(
                conn, clock, request_id, {"type": "pickup_attempt", "order_id": order_id}
            )
            row = conn.execute(
                "SELECT * FROM rental_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if row is None:
                raise LedgerError(
                    "RENTAL_ORDER_NOT_FOUND",
                    f"rental order {order_id!r} does not exist", status=404,
                )
            if row["status"] != "committed":
                message = {
                    "pending_adjustment": "order is 待调剂 (not retained); pickup is forbidden",
                    "picked_up": "order has already been picked up",
                    "returned": "order has already been returned",
                    "expired": "order has expired before pickup",
                    "canceled": "order was cancelled before pickup",
                }.get(row["status"], f"order status is {row['status']}")
                code = "ORDER_PENDING_ADJUSTMENT" if row["status"] == "pending_adjustment" \
                    else "ORDER_NOT_COMMITTED"
                raise LedgerError(
                    code, message, status=409,
                    details={"order_id": order_id, "status": row["status"], "clock": clock},
                )

            start, end = int(row["start_time"]), int(row["end_time"])
            if clock < start:
                raise LedgerError(
                    "PICKUP_NOT_STARTED",
                    "pickup is only allowed inside the reservation half-open interval",
                    status=409,
                    details={"clock": clock, "start": start, "end": end},
                )
            if clock >= end:
                # Should have been expired by the sweep above; defend anyway.
                raise LedgerError(
                    "ORDER_EXPIRED",
                    "the reservation return moment has passed without pickup",
                    status=409,
                    details={"clock": clock, "start": start, "end": end},
                )

            members = parse_json(row["members_json"], [])
            raw_assignments = payload.get("assignments", payload.get("allocations"))
            if not isinstance(raw_assignments, list) or not raw_assignments:
                raise LedgerError(
                    "VALIDATION_ERROR",
                    "assignments must be a non-empty list of {member_id, shoe_id}",
                )
            assignment: dict[str, str] = {}
            for item in raw_assignments:
                if not isinstance(item, dict):
                    raise LedgerError("VALIDATION_ERROR", "each assignment must be an object")
                member_id = item.get("member_id") or item.get("member")
                shoe_id = item.get("shoe_id") or item.get("shoe")
                if not isinstance(member_id, str) or not member_id.strip():
                    raise LedgerError("VALIDATION_ERROR", "assignment member_id is required")
                if not isinstance(shoe_id, str) or not shoe_id.strip():
                    raise LedgerError("VALIDATION_ERROR", "assignment shoe_id is required")
                member_id = member_id.strip()
                shoe_id = shoe_id.strip()
                if member_id in assignment:
                    raise LedgerError(
                        "VALIDATION_ERROR",
                        f"member {member_id!r} appears more than once in assignments",
                    )
                assignment[member_id] = shoe_id

            order_model = {"id": order_id, "start": start, "end": end, "members": members}
            shoe_rows = conn.execute("SELECT * FROM rental_shoes").fetchall()
            shoes_by_id = {row["id"]: dict(row) for row in shoe_rows}

            structural_failures = assignment_is_feasible(
                order_model, assignment, shoes_by_id
            )
            if structural_failures:
                raise LedgerError(
                    "ASSIGNMENT_NOT_ACCEPTABLE",
                    "the confirmed pickup selection violates member options or "
                    "references unknown/duplicate shoes",
                    status=422,
                    details={"order_id": order_id, "failures": structural_failures},
                )

            # Physical availability: enabled and no open loan line.
            occupancy_failures: list[dict[str, Any]] = []
            for member_id, shoe_id in assignment.items():
                shoe = shoes_by_id[shoe_id]
                if shoe["status"] != "available":
                    occupancy_failures.append(
                        {"member_id": member_id, "shoe_id": shoe_id,
                         "reason": "shoe_disabled", "status": shoe["status"]}
                    )
                loan = conn.execute(
                    """
                    SELECT l.order_id AS order_id, l.member_id AS member_id
                    FROM rental_loan_lines l
                    WHERE l.shoe_id = ? AND l.returned_at IS NULL
                    """,
                    (shoe_id,),
                ).fetchone()
                if loan is not None:
                    occupancy_failures.append(
                        {"member_id": member_id, "shoe_id": shoe_id,
                         "reason": "shoe_already_loaned",
                         "loan_order_id": loan["order_id"],
                         "loan_member_id": loan["member_id"]}
                    )
            if occupancy_failures:
                raise LedgerError(
                    "PICKUP_SHOE_UNAVAILABLE",
                    "selected shoes must be enabled and not currently in anyone's hands",
                    status=409,
                    details={"order_id": order_id, "failures": occupancy_failures},
                )

            # The concrete choice must preserve feasibility of every other
            # committed un-picked order.  Add the newly fixed loans as blocks
            # on the group's scheduled interval, then solve the remainder.
            block_map = self._blocks_from_active_loans(conn, clock)
            for shoe_id in assignment.values():
                block_map.setdefault(shoe_id, []).append((start, end))
            remaining_rows = conn.execute(
                """
                SELECT * FROM rental_orders
                WHERE status = 'committed' AND id <> ?
                ORDER BY accept_seq
                """,
                (order_id,),
            ).fetchall()
            remaining_models = [
                {"id": r["id"], "start": int(r["start_time"]), "end": int(r["end_time"]),
                 "members": parse_json(r["members_json"], [])}
                for r in remaining_rows
            ]
            remainder_solution = solve_arrangement(
                remaining_models,
                [dict(r) for r in shoe_rows if r["status"] == "available"],
                block_map,
            )
            if remainder_solution is None:
                raise LedgerError(
                    "PICKUP_WOULD_BREAK_PLAN",
                    "this pickup selection would make the remaining committed "
                    "reservations impossible to arrange; choose different shoes",
                    status=409,
                    details={
                        "order_id": order_id,
                        "remaining_order_ids": [m["id"] for m in remaining_models],
                    },
                )

            note = payload.get("note")
            if note is not None:
                if not isinstance(note, str) or len(note) > 500:
                    raise LedgerError("VALIDATION_ERROR", "note must be a string <= 500 chars")
                note = note.strip() or None

            for member_id, shoe_id in assignment.items():
                conn.execute(
                    """
                    INSERT INTO rental_loan_lines
                        (order_id, shoe_id, member_id, picked_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (order_id, shoe_id, member_id, clock),
                )
            conn.execute(
                """
                UPDATE rental_orders
                SET status = 'picked_up', picked_at = ?, pickup_request_id = ?,
                    pickup_note = ?
                WHERE id = ?
                """,
                (clock, request_id, note, order_id),
            )
            self._add_event(
                conn, "pickup_confirmed", clock, request_id,
                {"assignments": [{"member_id": m, "shoe_id": s}
                                 for m, s in sorted(assignment.items())],
                 "note": note, "interval": [start, end]},
                order_id=order_id,
            )

            trigger = {"type": "pickup_confirmed", "request_id": request_id,
                       "order_id": order_id}
            summary = self.recompute_retention(conn, clock, request_id, trigger)
            snapshot = self._snapshot(conn)
            order = next(item for item in snapshot["orders"] if item["id"] == order_id)
            body = {**snapshot, "order": order, "changed": True,
                    "retention_recheck": summary}
            result = Result(200, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    def _blocks_from_active_loans(
        self, conn: sqlite3.Connection, clock: int
    ) -> dict[str, list[tuple[int, int]]]:
        block_map: dict[str, list[tuple[int, int]]] = {}
        loans = conn.execute(
            """
            SELECT l.shoe_id AS shoe_id, o.start_time AS order_start, o.end_time AS order_end
            FROM rental_loan_lines l JOIN rental_orders o ON o.id = l.order_id
            WHERE l.returned_at IS NULL
            """
        ).fetchall()
        for loan in loans:
            shoe_id = loan["shoe_id"]
            if clock >= int(loan["order_end"]):
                block_map.setdefault(shoe_id, []).append(
                    (int(loan["order_start"]), INF_TIME)
                )
            else:
                block_map.setdefault(shoe_id, []).append(
                    (int(loan["order_start"]), int(loan["order_end"]))
                )
        return block_map

    # ----------------------------------------------------------------- returns

    def return_shoe(self, shoe_id: str, request_id: str, payload: dict[str, Any]) -> Result:
        payload = _object(payload if isinstance(payload, dict) else {})
        path = f"/api/rental/shoes/{shoe_id}/return"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            shoe_row = conn.execute(
                "SELECT * FROM rental_shoes WHERE id = ?", (shoe_id,)
            ).fetchone()
            if shoe_row is None:
                raise LedgerError(
                    "SHOE_NOT_FOUND", f"shoe {shoe_id!r} does not exist", status=404
                )
            line = conn.execute(
                """
                SELECT * FROM rental_loan_lines
                WHERE shoe_id = ? AND returned_at IS NULL
                ORDER BY id
                LIMIT 1
                """,
                (shoe_id,),
            ).fetchone()
            if line is None:
                raise LedgerError(
                    "SHOE_NOT_ON_LOAN",
                    f"shoe {shoe_id!r} is not currently lent out; nothing to return",
                    status=409,
                    details={"shoe_id": shoe_id},
                )
            if payload.get("order_id") is not None and str(payload["order_id"]) != line["order_id"]:
                raise LedgerError(
                    "RETURN_ORDER_MISMATCH",
                    "the return's order_id does not match the active loan line",
                    status=409,
                    details={"shoe_id": shoe_id, "loan_order_id": line["order_id"],
                             "requested_order_id": payload.get("order_id")},
                )

            needs_repair = bool(payload.get("needs_repair", False))
            note = payload.get("note") or payload.get("return_note")
            if note is not None:
                if not isinstance(note, str) or len(note) > 500:
                    raise LedgerError("VALIDATION_ERROR", "note must be a string <= 500 chars")
                note = note.strip() or None

            clock = self._clock(conn)
            conn.execute(
                """
                UPDATE rental_loan_lines
                SET returned_at = ?, needs_repair = ?, return_note = ?,
                    return_request_id = ?
                WHERE id = ?
                """,
                (clock, 1 if needs_repair else 0, note, request_id, line["id"]),
            )
            if needs_repair:
                conn.execute(
                    """
                    UPDATE rental_shoes
                    SET status = 'disabled',
                        disabled_reason = ?, disabled_at = ?
                    WHERE id = ?
                    """,
                    (f"returned needing repair: {note}" if note else
                     "returned needing repair", clock, shoe_id),
                )

            self._add_event(
                conn, "shoe_returned", clock, request_id,
                {
                    "shoe_id": shoe_id,
                    "order_id": line["order_id"],
                    "member_id": line["member_id"],
                    "picked_at_clock": int(line["picked_at"]),
                    "returned_at_clock": clock,
                    "needs_repair": needs_repair,
                    "note": note,
                },
                order_id=line["order_id"], shoe_id=shoe_id,
            )

            order_row = conn.execute(
                "SELECT * FROM rental_orders WHERE id = ?", (line["order_id"],)
            ).fetchone()
            all_lines = conn.execute(
                "SELECT returned_at FROM rental_loan_lines WHERE order_id = ?",
                (line["order_id"],),
            ).fetchall()
            order_fully_returned = all(row["returned_at"] is not None for row in all_lines)
            if order_fully_returned and order_row["status"] == "picked_up":
                conn.execute(
                    "UPDATE rental_orders SET status = 'returned', returned_at = ? WHERE id = ?",
                    (clock, line["order_id"]),
                )
                self._add_event(
                    conn, "order_returned", clock, request_id,
                    {"order_id": line["order_id"], "returned_at_clock": clock,
                     "returned_shoe_ids": [r["shoe_id"] for r in conn.execute(
                         "SELECT shoe_id FROM rental_loan_lines WHERE order_id = ? ORDER BY id",
                         (line["order_id"],)).fetchall()]},
                    order_id=line["order_id"],
                )

            trigger = {"type": "shoe_returned", "request_id": request_id,
                       "shoe_id": shoe_id, "order_id": line["order_id"]}
            summary = self.recompute_retention(conn, clock, request_id, trigger)
            snapshot = self._snapshot(conn)
            order = next(item for item in snapshot["orders"]
                         if item["id"] == line["order_id"])
            returned_line = next(
                item for item in order["returns"]
                if item["shoe_id"] == shoe_id and item["returned_at_clock"] == clock
            )
            body = {
                **snapshot,
                "return": returned_line,
                "shoe": next(item for item in snapshot["shoes"] if item["id"] == shoe_id),
                "order": order,
                "order_fully_returned": order_fully_returned,
                "retention_recheck": summary,
            }
            result = Result(200, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result
