"""门岗交接台账（中心侧）：按场次的进场额度、回传核对与交接清场联动。

设计要点（与需求条款一一对应）：

- 开场时可启用门岗台账并登记“同时在场人数上限”（见 service.open_session
  的 ``gate_ledger`` 字段与 ``enable_gate_ledger_tx``）。
- 中心给各门岗下发进场额度与该门岗可验的票号；每张票在同一场次只归一个
  入口验票（``gate_tickets`` 主键），只能进场一次（上传时按票号复查）。
- 容量不变量：已核实在场人数 + 仍可能凭已发额度进场的人数 <= 上限。
  “仍可能进场”= 各门岗（已下发 − 已回传消耗）的额度；门岗未交接完前
  保守保留，即中心必须为断网门岗可能已经放行的人留的位置。
- 只有同一凭条的进、离场记录都核对到，名额才结清释放；离场可先于进场
  到达中心，先挂起（pending），对应进场到达后结清；一次进场只释放一个
  名额（同一凭条只接受一条离场记录）。
- 相同记录重传只记一次（record_id 去重）；同一记录编号改了内容须拒绝
  （内容哈希比对）；同一成功请求重送取回原结果（共享 idempotency_keys）。
- 门岗本地停用并封存进场记录后仍可登记离场；中心收到停用确认（封存单）
  且封存前的进场记录齐全（数量与哈希一致）才回收该门岗未用额度；确认与
  记录可乱序到达（两条路径都会触发回收检查）。
- 场次因读数规则转为待清场时立即停发额度（grant 硬门禁 + 停发事件），但
  断网门岗已收到的额度不自动收回，仍按实际回传交接。
- 所有曾获额度的门岗交接完、已核实进场全部结清后，原清场入口
  （service.clear_session）才放行；未启用门岗台账的场次沿用原规则。

并发/幂等模型与养护、租鞋台账一致：同一 SQLite 文件、同一进程写锁、
同一 ``idempotency_keys`` 表；每个写操作在一个 ``BEGIN IMMEDIATE``
事务内完成“幂等检查 → 校验 → 写入 → 联动 → 保存幂等结果”。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from typing import Any

from service import Result
from solver import LedgerError, as_int
from storage import Database, canonical_json, now_iso

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")

ENTRY_ACCEPTED = "accepted"
ENTRY_ACCEPTED_SETTLED = "accepted_settled"
EXIT_ACCEPTED_PENDING = "accepted_pending"
SEAL_ACCEPTED_PENDING = "accepted_pending_records"
SEAL_ACCEPTED_RECLAIMED = "accepted_reclaimed"
RECORD_DUPLICATE = "duplicate"


def init_gate_schema(db: Database) -> None:
    conn = db.connect()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS gate_sessions (
                session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
                cycle_id TEXT NOT NULL,
                max_occupancy INTEGER NOT NULL CHECK (max_occupancy > 0),
                created_at TEXT NOT NULL,
                request_id TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS gate_grants (
                grant_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                gate_id TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
                created_at TEXT NOT NULL,
                request_id TEXT NOT NULL
            );

            -- 每张票在同一场次只归一个入口验票
            CREATE TABLE IF NOT EXISTS gate_tickets (
                session_id TEXT NOT NULL,
                ticket_no TEXT NOT NULL,
                gate_id TEXT NOT NULL,
                PRIMARY KEY (session_id, ticket_no)
            );

            CREATE TABLE IF NOT EXISTS gate_entries (
                record_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                gate_id TEXT NOT NULL,
                ticket_no TEXT NOT NULL,
                receipt_id TEXT NOT NULL,
                ts TEXT NOT NULL,
                hash TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('present', 'settled'))
            );

            CREATE TABLE IF NOT EXISTS gate_exits (
                record_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                gate_id TEXT NOT NULL,
                receipt_id TEXT NOT NULL,
                ts TEXT NOT NULL,
                hash TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'settled'))
            );

            -- 门岗停用确认（封存单）与额度回收状态
            CREATE TABLE IF NOT EXISTS gate_marks (
                session_id TEXT NOT NULL,
                gate_id TEXT NOT NULL,
                seal_id TEXT,
                seal_count INTEGER,
                seal_hash TEXT,
                deactivated INTEGER NOT NULL DEFAULT 0,
                reclaimed INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT,
                PRIMARY KEY (session_id, gate_id)
            );

            CREATE INDEX IF NOT EXISTS idx_gate_grants_session
                ON gate_grants(session_id, gate_id);
            CREATE INDEX IF NOT EXISTS idx_gate_entries_session
                ON gate_entries(session_id, gate_id);
            CREATE INDEX IF NOT EXISTS idx_gate_entries_receipt
                ON gate_entries(session_id, receipt_id);
            CREATE INDEX IF NOT EXISTS idx_gate_exits_receipt
                ON gate_exits(session_id, receipt_id);
            """
        )
    finally:
        conn.close()


def _id_value(value: Any, field: str) -> str:
    if not isinstance(value, str) or not ID_RE.match(value):
        raise LedgerError(
            "VALIDATION_ERROR",
            f"{field} must be 1-64 characters from letters, digits, '_', '.', ':', '-'",
            details={"field": field, "received": value},
        )
    return value


def _record_hash(raw: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(raw).encode("utf-8")).hexdigest()


def _ids_hash(ids: list[str]) -> str:
    return hashlib.sha256(",".join(sorted(ids)).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 连接级读取助手（中心视图：已核实在场 / 尚待核对离场 / 门岗交接 / 可发名额）
# ---------------------------------------------------------------------------


def _session_row(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        raise LedgerError(
            "SESSION_NOT_FOUND", f"session {session_id!r} does not exist", status=404
        )
    return row


def _config_row(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM gate_sessions WHERE session_id = ?", (session_id,)
    ).fetchone()


def _tables_ready(conn: sqlite3.Connection) -> bool:
    """门岗台账表是否已建（LedgerService 可脱离 GateLedgerService 单独使用，
    例如既有离线测试；此时所有场次都视为未启用门岗台账，沿用原规则）。"""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'gate_sessions'"
    ).fetchone()
    return row is not None


def gate_ledger_enabled(conn: sqlite3.Connection, session_id: str) -> bool:
    return _config_row(conn, session_id) is not None


def _require_config(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row:
    row = _config_row(conn, session_id)
    if row is None:
        raise LedgerError(
            "GATE_LEDGER_NOT_ENABLED",
            f"session {session_id!r} was opened without the gate ledger",
            status=409,
            details={"session_id": session_id},
        )
    return row


def _present_rows(conn: sqlite3.Connection, session_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM gate_entries WHERE session_id = ? AND status = 'present' "
        "ORDER BY ts, record_id",
        (session_id,),
    ).fetchall()


def _pending_exit_rows(conn: sqlite3.Connection, session_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM gate_exits WHERE session_id = ? AND status = 'pending' "
        "ORDER BY ts, record_id",
        (session_id,),
    ).fetchall()


def _gate_view(conn: sqlite3.Connection, session_id: str) -> dict[str, dict[str, Any]]:
    """每个门岗的交接视图；outstanding 即中心必须为其留位的名额。"""
    issued = {
        row["gate_id"]: int(row["total"])
        for row in conn.execute(
            "SELECT gate_id, SUM(amount) AS total FROM gate_grants "
            "WHERE session_id = ? GROUP BY gate_id",
            (session_id,),
        ).fetchall()
    }
    consumed = {
        row["gate_id"]: int(row["n"])
        for row in conn.execute(
            "SELECT gate_id, COUNT(*) AS n FROM gate_entries "
            "WHERE session_id = ? GROUP BY gate_id",
            (session_id,),
        ).fetchall()
    }
    marks = {
        row["gate_id"]: row
        for row in conn.execute(
            "SELECT * FROM gate_marks WHERE session_id = ?", (session_id,)
        ).fetchall()
    }
    view: dict[str, dict[str, Any]] = {}
    for gate_id in sorted(set(issued) | set(marks)):
        mark = marks.get(gate_id)
        deactivated = bool(mark and mark["deactivated"])
        reclaimed = bool(mark and mark["reclaimed"])
        known = consumed.get(gate_id, 0)
        outstanding = 0 if reclaimed else issued.get(gate_id, 0) - known
        view[gate_id] = {
            "issued": issued.get(gate_id, 0),
            "consumed_known": known,
            "outstanding": outstanding,
            "deactivated": deactivated,
            "reclaimed": reclaimed,
            "handed_over": reclaimed,
        }
    return view


def _issuable_now(conn: sqlite3.Connection, session_id: str, session_status: str) -> int:
    """当前可发名额；待清场/已清场立即停发（为 0）。"""
    config = _config_row(conn, session_id)
    if config is None or session_status != "active":
        return 0
    present = len(_present_rows(conn, session_id))
    outstanding = sum(g["outstanding"] for g in _gate_view(conn, session_id).values())
    return int(config["max_occupancy"]) - present - outstanding


def _handover_complete(conn: sqlite3.Connection, session_id: str) -> bool:
    view = _gate_view(conn, session_id)
    return (
        all(g["handed_over"] for g in view.values())
        and not _present_rows(conn, session_id)
        and not _pending_exit_rows(conn, session_id)
    )


def _summary(conn: sqlite3.Connection, session_id: str, session_status: str) -> dict[str, Any]:
    config = _config_row(conn, session_id)
    view = _gate_view(conn, session_id)
    present = _present_rows(conn, session_id)
    pending = _pending_exit_rows(conn, session_id)
    return {
        "session_status": session_status,
        "max_occupancy": int(config["max_occupancy"]) if config is not None else None,
        "verified_present": len(present),
        "pending_exits": len(pending),
        "outstanding_total": sum(g["outstanding"] for g in view.values()),
        "issuable_now": _issuable_now(conn, session_id, session_status),
        "issuing_stopped": session_status != "active",
        "gates_not_handed_over": sorted(g for g, v in view.items() if not v["handed_over"]),
        "handover_complete": _handover_complete(conn, session_id),
    }


def _add_session_event(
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


def _try_reclaim(conn: sqlite3.Connection, session_id: str, gate_id: str) -> bool:
    """停用确认与封存前记录都齐全才回收该门岗未用额度；两条到达路径都调用。"""
    mark = conn.execute(
        "SELECT * FROM gate_marks WHERE session_id = ? AND gate_id = ?",
        (session_id, gate_id),
    ).fetchone()
    if mark is None or not mark["deactivated"] or mark["reclaimed"]:
        return bool(mark and mark["reclaimed"])
    ids = [
        row["record_id"]
        for row in conn.execute(
            "SELECT record_id FROM gate_entries WHERE session_id = ? AND gate_id = ?",
            (session_id, gate_id),
        ).fetchall()
    ]
    if len(ids) != int(mark["seal_count"]):
        return False
    if _ids_hash(ids) != mark["seal_hash"]:
        return False
    conn.execute(
        "UPDATE gate_marks SET reclaimed = 1, updated_at = ? "
        "WHERE session_id = ? AND gate_id = ?",
        (now_iso(), session_id, gate_id),
    )
    session = _session_row(conn, session_id)
    _add_session_event(
        conn,
        session_id,
        session["cycle_id"],
        "gate_handover_reclaimed",
        None,
        {
            "gate_id": gate_id,
            "sealed_entries": len(ids),
            "unused_quota_returned": _gate_view(conn, session_id)[gate_id]["issued"]
            - len(ids),
        },
    )
    return True


# ---------------------------------------------------------------------------
# 供养护台账（service.py）在同一事务内调用的联动钩子
# ---------------------------------------------------------------------------


def enable_gate_ledger_tx(
    conn: sqlite3.Connection,
    session_id: str,
    cycle_id: str,
    config: Any,
    request_id: str,
) -> dict[str, Any]:
    """开场时启用门岗台账并登记同时在场人数上限。"""
    if not isinstance(config, dict):
        raise LedgerError(
            "VALIDATION_ERROR",
            "gate_ledger must be an object like {\"max_occupancy\": 50}",
        )
    max_occupancy = as_int(config.get("max_occupancy"), "gate_ledger.max_occupancy")
    if max_occupancy <= 0:
        raise LedgerError(
            "VALIDATION_ERROR",
            "gate_ledger.max_occupancy must be a positive integer",
            details={"max_occupancy": max_occupancy},
        )
    conn.execute(
        """
        INSERT INTO gate_sessions
            (session_id, cycle_id, max_occupancy, created_at, request_id)
        VALUES (?, ?, ?, ?, ?)
        """,
        (session_id, cycle_id, max_occupancy, now_iso(), request_id),
    )
    _add_session_event(
        conn,
        session_id,
        cycle_id,
        "gate_ledger_enabled",
        request_id,
        {"max_occupancy": max_occupancy},
    )
    return {"max_occupancy": max_occupancy}


def on_pending_clearance_tx(
    conn: sqlite3.Connection,
    session_id: str,
    cycle_id: str,
    request_id: str,
    at: str,
) -> None:
    """场次因读数规则转为待清场：立即停发该场进场额度（写事件，硬门禁在
    grant_quota 的场次状态检查）；已下发给断网门岗的额度不自动收回。"""
    if not _tables_ready(conn):
        return
    config = _config_row(conn, session_id)
    if config is None:
        return
    _add_session_event(
        conn,
        session_id,
        cycle_id,
        "gate_quota_issuing_stopped",
        request_id,
        {
            "reason": "session_pending_clearance",
            "max_occupancy": int(config["max_occupancy"]),
            "verified_present": len(_present_rows(conn, session_id)),
            "outstanding_total": sum(
                g["outstanding"] for g in _gate_view(conn, session_id).values()
            ),
            "note": "已下发额度不自动收回，仍按门岗实际回传交接",
        },
        at,
    )


def assert_clearable_tx(conn: sqlite3.Connection, session_id: str) -> None:
    """原清场入口的门岗交接硬门禁；未启用门岗台账的场次沿用原规则直接放行。"""
    if not _tables_ready(conn) or _config_row(conn, session_id) is None:
        return
    view = _gate_view(conn, session_id)
    pending_gates = sorted(g for g, v in view.items() if not v["handed_over"])
    present = _present_rows(conn, session_id)
    pending_exits = _pending_exit_rows(conn, session_id)
    if pending_gates or present or pending_exits:
        raise LedgerError(
            "GATE_HANDOVER_INCOMPLETE",
            "gate handover is not complete: all gates that received entry quota "
            "must be reclaimed and every verified entry must be settled before "
            "actual clearance can be confirmed",
            status=409,
            details={
                "gates_not_handed_over": pending_gates,
                "verified_present": len(present),
                "present_receipts": [row["receipt_id"] for row in present],
                "pending_exits": len(pending_exits),
                "pending_exit_receipts": [row["receipt_id"] for row in pending_exits],
            },
        )


# ---------------------------------------------------------------------------
# 中心侧门岗台账服务
# ---------------------------------------------------------------------------


class GateLedgerService:
    """中心侧门岗台账用例；与养护/租鞋台账共享同一 Database。"""

    def __init__(self, db: Database) -> None:
        self.db = db
        init_gate_schema(db)

    def close(self) -> None:
        return None

    # ------------------------------------------------------------- idempotency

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
        return Result(int(row["status_code"]), json.loads(row["response_json"]), replayed=True)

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

    # ---------------------------------------------------------------- grants

    def grant_quota(self, session_id: str, request_id: str, payload: dict[str, Any]) -> Result:
        """给门岗下发进场额度及该门岗可验的票号（值班员周转名额的唯一入口）。"""
        path = f"/api/sessions/{session_id}/gate-grants"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            session = _session_row(conn, session_id)
            config = _require_config(conn, session_id)
            if session["status"] != "active":
                raise LedgerError(
                    "QUOTA_ISSUING_STOPPED",
                    "entry quota issuing is stopped for this session "
                    "(session is no longer active)",
                    status=409,
                    details={"session_id": session_id, "session_status": session["status"]},
                )

            gate_id = _id_value(payload.get("gate_id"), "gate_id")
            amount = as_int(payload.get("amount"), "amount")
            if amount < 1:
                raise LedgerError(
                    "VALIDATION_ERROR", "amount must be a positive integer",
                    details={"amount": amount},
                )
            raw_tickets = payload.get("tickets", [])
            if not isinstance(raw_tickets, list) or len(raw_tickets) > 500:
                raise LedgerError(
                    "VALIDATION_ERROR", "tickets must be a list of at most 500 ticket numbers"
                )
            tickets: list[str] = []
            for item in raw_tickets:
                ticket_no = _id_value(item, "tickets[]")
                if ticket_no in tickets:
                    raise LedgerError(
                        "VALIDATION_ERROR", f"duplicate ticket {ticket_no!r} in request"
                    )
                tickets.append(ticket_no)

            # 每张票在同一场次只归一个入口验票
            for ticket_no in tickets:
                row = conn.execute(
                    "SELECT gate_id FROM gate_tickets WHERE session_id = ? AND ticket_no = ?",
                    (session_id, ticket_no),
                ).fetchone()
                if row is not None:
                    raise LedgerError(
                        "TICKET_ALREADY_ASSIGNED",
                        f"ticket {ticket_no!r} is already assigned to gate "
                        f"{row['gate_id']!r} in this session",
                        status=409,
                        details={"ticket_no": ticket_no, "gate_id": row["gate_id"]},
                    )

            # 容量不变量：已核实在场 + 仍可能凭已发额度进场 + 本次新发 <= 上限
            issuable = _issuable_now(conn, session_id, session["status"])
            if amount > issuable:
                raise LedgerError(
                    "QUOTA_CAPACITY_EXCEEDED",
                    "verified present plus possibly-admitted holders of issued "
                    "quota would exceed the session occupancy limit",
                    status=409,
                    details={
                        "max_occupancy": int(config["max_occupancy"]),
                        "requested": amount,
                        "issuable_now": issuable,
                    },
                )

            grant_id = f"G-{uuid.uuid4().hex[:12]}"
            created_at = now_iso()
            conn.execute(
                """
                INSERT INTO gate_grants
                    (grant_id, session_id, gate_id, amount, created_at, request_id)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (grant_id, session_id, gate_id, amount, created_at, request_id),
            )
            for ticket_no in tickets:
                conn.execute(
                    "INSERT INTO gate_tickets (session_id, ticket_no, gate_id) "
                    "VALUES (?, ?, ?)",
                    (session_id, ticket_no, gate_id),
                )

            body = {
                "session_id": session_id,
                "grant": {
                    "grant_id": grant_id,
                    "gate_id": gate_id,
                    "amount": amount,
                    "tickets": tickets,
                    "created_at": created_at,
                },
                "gate": _gate_view(conn, session_id)[gate_id],
                "issuable_now": _issuable_now(conn, session_id, session["status"]),
            }
            result = Result(201, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    # ------------------------------------------------------------- read views

    def gate_status(self, session_id: str) -> Result:
        """中心查询：已核实在场 / 尚待核对离场 / 未交接完门岗 / 当前可发名额。"""
        conn = self.db.read_conn()
        try:
            session = _session_row(conn, session_id)
            config = _require_config(conn, session_id)
            present = _present_rows(conn, session_id)
            pending = _pending_exit_rows(conn, session_id)
            return Result(
                200,
                {
                    "session_id": session_id,
                    "gate_ledger": True,
                    **_summary(conn, session_id, session["status"]),
                    "present": [
                        {
                            "receipt_id": row["receipt_id"],
                            "ticket_no": row["ticket_no"],
                            "gate_id": row["gate_id"],
                            "ts": row["ts"],
                        }
                        for row in present
                    ],
                    "pending_exit_records": [
                        {
                            "record_id": row["record_id"],
                            "receipt_id": row["receipt_id"],
                            "exit_gate_id": row["gate_id"],
                            "ts": row["ts"],
                        }
                        for row in pending
                    ],
                    "gates": _gate_view(conn, session_id),
                },
            )
        finally:
            conn.close()

    def get_allocation(self, session_id: str, gate_id: str) -> Result:
        """门岗拉取本场下发给自己的额度与可验票号（断网前须已拉到本地）。"""
        conn = self.db.read_conn()
        try:
            session = _session_row(conn, session_id)
            _require_config(conn, session_id)
            quota_total = int(
                conn.execute(
                    "SELECT COALESCE(SUM(amount), 0) AS total FROM gate_grants "
                    "WHERE session_id = ? AND gate_id = ?",
                    (session_id, gate_id),
                ).fetchone()["total"]
            )
            tickets = [
                row["ticket_no"]
                for row in conn.execute(
                    "SELECT ticket_no FROM gate_tickets "
                    "WHERE session_id = ? AND gate_id = ? ORDER BY ticket_no",
                    (session_id, gate_id),
                ).fetchall()
            ]
            return Result(
                200,
                {
                    "session_id": session_id,
                    "gate_id": gate_id,
                    "quota_total": quota_total,
                    "tickets": tickets,
                    "session_status": session["status"],
                },
            )
        finally:
            conn.close()

    # ---------------------------------------------------------------- uploads

    def _ingest_entry(
        self, conn: sqlite3.Connection, session_id: str, raw: Any
    ) -> str:
        try:
            if not isinstance(raw, dict):
                raise LedgerError("VALIDATION_ERROR", "entry record must be an object")
            record_id = _id_value(raw.get("record_id"), "entry.record_id")
            if raw.get("session_id") != session_id:
                return "rejected:wrong_session"
            gate_id = _id_value(raw.get("gate_id"), "entry.gate_id")
            ticket_no = _id_value(raw.get("ticket_no"), "entry.ticket_no")
            receipt_id = _id_value(raw.get("receipt_id"), "entry.receipt_id")
            ts = raw.get("ts")
            if not isinstance(ts, str) or not ts or len(ts) > 40:
                raise LedgerError("VALIDATION_ERROR", "entry.ts must be a timestamp string")
        except LedgerError:
            return "rejected:invalid_record"

        digest = _record_hash(raw)
        old = conn.execute(
            "SELECT hash FROM gate_entries WHERE record_id = ?", (record_id,)
        ).fetchone()
        if old is not None:
            # 相同记录重传只记一次；同一记录编号改了内容须拒绝
            return RECORD_DUPLICATE if old["hash"] == digest else "rejected:content_conflict"

        # 每张票只能进场一次（中心侧复查；正常门岗本地已拦）
        dup = conn.execute(
            "SELECT record_id FROM gate_entries WHERE session_id = ? AND ticket_no = ?",
            (session_id, ticket_no),
        ).fetchone()
        if dup is not None:
            return "rejected:ticket_already_entered"

        conn.execute(
            """
            INSERT INTO gate_entries
                (record_id, session_id, gate_id, ticket_no, receipt_id, ts, hash, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'present')
            """,
            (record_id, session_id, gate_id, ticket_no, receipt_id, ts, digest),
        )
        # 离场可能先于进场到达：此时与挂起的离场结清，一次进场只释放一个名额
        pending = conn.execute(
            "SELECT record_id FROM gate_exits "
            "WHERE session_id = ? AND receipt_id = ? AND status = 'pending'",
            (session_id, receipt_id),
        ).fetchone()
        if pending is not None:
            conn.execute(
                "UPDATE gate_exits SET status = 'settled' WHERE record_id = ?",
                (pending["record_id"],),
            )
            conn.execute(
                "UPDATE gate_entries SET status = 'settled' WHERE record_id = ?",
                (record_id,),
            )
            _try_reclaim(conn, session_id, gate_id)
            return ENTRY_ACCEPTED_SETTLED
        _try_reclaim(conn, session_id, gate_id)
        return ENTRY_ACCEPTED

    def _ingest_exit(self, conn: sqlite3.Connection, session_id: str, raw: Any) -> str:
        try:
            if not isinstance(raw, dict):
                raise LedgerError("VALIDATION_ERROR", "exit record must be an object")
            record_id = _id_value(raw.get("record_id"), "exit.record_id")
            if raw.get("session_id") != session_id:
                return "rejected:wrong_session"
            gate_id = _id_value(raw.get("gate_id"), "exit.gate_id")
            receipt_id = _id_value(raw.get("receipt_id"), "exit.receipt_id")
            ts = raw.get("ts")
            if not isinstance(ts, str) or not ts or len(ts) > 40:
                raise LedgerError("VALIDATION_ERROR", "exit.ts must be a timestamp string")
        except LedgerError:
            return "rejected:invalid_record"

        digest = _record_hash(raw)
        old = conn.execute(
            "SELECT hash FROM gate_exits WHERE record_id = ?", (record_id,)
        ).fetchone()
        if old is not None:
            return RECORD_DUPLICATE if old["hash"] == digest else "rejected:content_conflict"

        # 同一凭条只接受一条离场记录：一次进场只释放一个名额
        dup = conn.execute(
            "SELECT record_id FROM gate_exits WHERE session_id = ? AND receipt_id = ?",
            (session_id, receipt_id),
        ).fetchone()
        if dup is not None:
            return "rejected:duplicate_exit"

        entry = conn.execute(
            "SELECT record_id, status FROM gate_entries "
            "WHERE session_id = ? AND receipt_id = ?",
            (session_id, receipt_id),
        ).fetchone()
        settled = entry is not None and entry["status"] == "present"
        conn.execute(
            """
            INSERT INTO gate_exits
                (record_id, session_id, gate_id, receipt_id, ts, hash, status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (record_id, session_id, gate_id, receipt_id, ts, digest,
             "settled" if settled else "pending"),
        )
        if settled:
            conn.execute(
                "UPDATE gate_entries SET status = 'settled' WHERE record_id = ?",
                (entry["record_id"],),
            )
            return ENTRY_ACCEPTED_SETTLED
        # 对应进场未到中心：保留记录挂起，等进场核上后再结清
        return EXIT_ACCEPTED_PENDING

    def _ingest_seal(self, conn: sqlite3.Connection, session_id: str, raw: Any) -> str:
        try:
            if not isinstance(raw, dict):
                raise LedgerError("VALIDATION_ERROR", "seal must be an object")
            if raw.get("session_id") != session_id:
                return "rejected:wrong_session"
            gate_id = _id_value(raw.get("gate_id"), "seal.gate_id")
            seal_id = _id_value(raw.get("seal_id"), "seal.seal_id")
            entry_count = as_int(raw.get("entry_count"), "seal.entry_count")
            if entry_count < 0:
                raise LedgerError("VALIDATION_ERROR", "seal.entry_count cannot be negative")
            ids_hash = raw.get("ids_hash")
            if not isinstance(ids_hash, str) or len(ids_hash) != 64:
                raise LedgerError(
                    "VALIDATION_ERROR", "seal.ids_hash must be a sha256 hex string"
                )
        except LedgerError:
            return "rejected:invalid_record"

        mark = conn.execute(
            "SELECT * FROM gate_marks WHERE session_id = ? AND gate_id = ?",
            (session_id, gate_id),
        ).fetchone()
        if mark is not None and mark["deactivated"]:
            if (
                mark["seal_id"] == seal_id
                and int(mark["seal_count"]) == entry_count
                and mark["seal_hash"] == ids_hash
            ):
                return RECORD_DUPLICATE
            return "rejected:seal_conflict"

        conn.execute(
            """
            INSERT INTO gate_marks
                (session_id, gate_id, seal_id, seal_count, seal_hash,
                 deactivated, reclaimed, updated_at)
            VALUES (?, ?, ?, ?, ?, 1, 0, ?)
            """,
            (session_id, gate_id, seal_id, entry_count, ids_hash, now_iso()),
        )
        session = _session_row(conn, session_id)
        _add_session_event(
            conn,
            session_id,
            session["cycle_id"],
            "gate_entry_quota_deactivated",
            None,
            {"gate_id": gate_id, "seal_id": seal_id, "sealed_entries": entry_count},
        )
        # 停用确认可能先于记录到达（乱序）：齐全判断在 _try_reclaim 内
        return SEAL_ACCEPTED_RECLAIMED if _try_reclaim(
            conn, session_id, gate_id
        ) else SEAL_ACCEPTED_PENDING

    def upload_records(
        self, session_id: str, request_id: str, payload: dict[str, Any]
    ) -> Result:
        """门岗分批回传进场/离场记录与停用确认（封存单）。

        整批按请求号幂等；批内逐条去重/核对，单条被拒不影响其他记录。
        """
        path = f"/api/sessions/{session_id}/gate-records"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            session = _session_row(conn, session_id)
            _require_config(conn, session_id)
            gate_id = _id_value(payload.get("gate_id"), "gate_id")
            raw_entries = payload.get("entries", [])
            raw_exits = payload.get("exits", [])
            raw_seal = payload.get("seal")
            if not isinstance(raw_entries, list) or not isinstance(raw_exits, list):
                raise LedgerError(
                    "VALIDATION_ERROR", "entries and exits must be lists of records"
                )
            if len(raw_entries) > 1000 or len(raw_exits) > 1000:
                raise LedgerError(
                    "VALIDATION_ERROR", "a single upload batch may carry at most 1000 "
                    "entries and 1000 exits"
                )

            results: dict[str, Any] = {"entries": {}, "exits": {}, "seal": None}
            for raw in raw_entries:
                record_id = raw.get("record_id") if isinstance(raw, dict) else None
                results["entries"][str(record_id)] = self._ingest_entry(conn, session_id, raw)
            for raw in raw_exits:
                record_id = raw.get("record_id") if isinstance(raw, dict) else None
                results["exits"][str(record_id)] = self._ingest_exit(conn, session_id, raw)
            if raw_seal is not None:
                results["seal"] = self._ingest_seal(conn, session_id, raw_seal)

            # 全部交接完成的里程碑事件（只记一次）
            if _handover_complete(conn, session_id):
                marker = conn.execute(
                    "SELECT 1 FROM session_events WHERE session_id = ? "
                    "AND event_type = 'gate_handover_complete'",
                    (session_id,),
                ).fetchone()
                if marker is None:
                    _add_session_event(
                        conn,
                        session_id,
                        session["cycle_id"],
                        "gate_handover_complete",
                        request_id,
                        {"note": "所有曾获进场额度的门岗交接完，已核实进场全部结清"},
                    )

            body = {
                "session_id": session_id,
                "results": results,
                "gate": _gate_view(conn, session_id).get(gate_id),
                "session": _summary(conn, session_id, session["status"]),
            }
            result = Result(200, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result
