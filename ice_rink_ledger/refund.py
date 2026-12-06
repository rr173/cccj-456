"""预付票原路退费台账（中心侧，第四套台账）。

业务背景：冰场因测厚停场后，售票处为“没进过场的预付票”按票办理原路
退费。一张团体单可由两笔原付款合付；每张票记录由哪些原付款承担、各承担
多少分（正整数分）；每笔原付款在独立的模拟支付端（``payment.py``）有
唯一凭据与实收金额，只能绑定一张订单，订单内分到该付款的金额之和必须
恰好等于其实收。一个场次的同一票号只可售一次。登记后原付款与分摊固定，
退款与催办都按登记的分摊逐行执行，分摊金额永不因退款/对账改变。

票的四种查询状态（``GET /api/refund/...``）：

- ``used`` 已使用：中心已收到该票的核实进场记录（gate_entries）；
  后来离场不改变结论。
- ``gate_pending`` 仍待门岗确认：尚未核实进场，且不满足下面任一可退
  条件（典型：票分给了仍有已发额度留位、未交接完的断网门岗，可能补报
  进场）。
- ``refundable`` 可退：尚未核实进场，且满足下列之一：
  1. 该票从未分给任何门岗（gate_tickets 无记录）；
  2. 所属门岗已结清入场交接（封存单到达且记录数量/哈希齐全、额度回收）；
  3. 所属门岗的全部已发额度都已由核实的进场记录用完
     （中心已知进场数 >= 累计下发额度）。
- ``refund_applied`` 已申请退款：已生成退款申请与逐原付款分摊行。

只有“因测厚进入过待清场”（session_events 中有 pending_clearance 事件，
该事件只由读数规则失格触发）的场次可发起退款；确认实际清场后仍可办理。
登记已付款订单则只允许在启用门岗台账且场次仍 active（开放期间）时进行。

退款资金安全（与需求条款一一对应）：

- 每条分摊行有确定性稳定退款号 ``payment_refund_id``
  （RF-<订单>-<票号>-<原付款凭据>），支付端按它幂等：成功指令重送只
  取回原结果，每笔应退金额在并发、超时、两端重启后仍只退一次。
- 中心行状态：``pending`` 未发起 / ``unknown`` 待确认（调用结果不明：
  断网、超时、已退款但回复丢失）/ ``failed`` 支付端明确拒绝（可重试）/
  ``succeeded`` 已确认到账（只有它计入 confirmed_cents 与“已退”）。
- 退款可重复催办（新的中心 request_id 调用同一退款入口）：只重试未
  结清行；``POST /api/refund/reconcile`` 从支付端持久记录核对每笔
  原付款的实际退款，把 unknown 行按支付端退款记录确认为 succeeded。
- 所有中心写操作仍走共享 SQLite、同一写锁与同一 idempotency_keys 表；
  支付调用在写事务内按行完成并逐行记录尝试，单行业务失败不回滚整次
  办理（结果状态随事务提交），进程崩溃则整事务回滚，稳定退款号使
  重试天然安全。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import urllib.error
import urllib.request
import uuid
from typing import Any

from gate_ledger import _gate_view, _session_row
from service import Result
from solver import LedgerError
from storage import Database, canonical_json, now_iso, parse_json

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")

# 票的四种对外状态
TICKET_USED = "used"
TICKET_GATE_PENDING = "gate_pending"
TICKET_REFUNDABLE = "refundable"
TICKET_REFUND_APPLIED = "refund_applied"

# 退款行状态
LINE_PENDING = "pending"
LINE_UNKNOWN = "unknown"
LINE_FAILED = "failed"
LINE_SUCCEEDED = "succeeded"

APP_APPLIED = "applied"
APP_COMPLETED = "completed"


class PaymentError(LedgerError):
    """支付端通信/业务错误；``status`` 为应返回给售票处的 HTTP 状态。"""

    def __init__(self, code: str, message: str, *, status: int = 502,
                 details: dict[str, Any] | None = None) -> None:
        super().__init__(code, message, status=status, details=details)


class PaymentHttpClient:
    """支付模拟端的 HTTP 客户端（独立进程，见 payment.py）。"""

    def __init__(self, base_url: str, timeout: float = 6.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _call(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = canonical_json(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            self.base_url + path, data=data, method=method,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                obj = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                obj = {}
            error = obj.get("error", {}) if isinstance(obj, dict) else {}
            code = error.get("code", "PAYMENT_ERROR")
            message = error.get("message", f"payment end returned HTTP {exc.code}")
            details = error.get("details") or {}
            raise PaymentError(code, message, status=exc.code if 400 <= exc.code < 600 else 502,
                               details=details) from exc
        except Exception as exc:  # 断网/代理挂断/超时/回复丢失（RemoteDisconnected 等）
            raise PaymentError(
                "PAYMENT_UNREACHABLE",
                f"payment end is unreachable or the reply was lost: {exc}",
                status=502,
                details={"base_url": self.base_url, "path": path, "reason": type(exc).__name__},
            ) from exc

    def get_payment(self, credential: str) -> dict[str, Any]:
        return self._call("GET", f"/payments/{credential}")

    def refund(self, credential: str, refund_id: str, amount_cents: int) -> dict[str, Any]:
        return self._call(
            "POST", f"/payments/{credential}/refunds",
            {"refund_id": refund_id, "amount_cents": amount_cents},
        )


def init_refund_schema(db: Database) -> None:
    conn = db.connect()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS refund_orders (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                request_id TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            -- 已登记团体单中的票；(session_id, ticket_no) 唯一 = 一场次同一票号只售一次
            CREATE TABLE IF NOT EXISTS refund_order_tickets (
                order_id TEXT NOT NULL REFERENCES refund_orders(id) ON DELETE CASCADE,
                session_id TEXT NOT NULL,
                ticket_no TEXT NOT NULL,
                ticket_amount_cents INTEGER NOT NULL CHECK (ticket_amount_cents > 0),
                created_at TEXT NOT NULL,
                PRIMARY KEY (order_id, ticket_no),
                UNIQUE (session_id, ticket_no)
            );

            -- 每张票的原付款分摊（登记后固定；退款只读取，不修改）
            CREATE TABLE IF NOT EXISTS refund_order_allocations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT NOT NULL REFERENCES refund_orders(id) ON DELETE CASCADE,
                session_id TEXT NOT NULL,
                ticket_no TEXT NOT NULL,
                payment_id TEXT NOT NULL,
                amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                UNIQUE (order_id, ticket_no, payment_id)
            );

            -- 每笔原付款只能绑定一张订单；实收金额以支付端查询为准
            CREATE TABLE IF NOT EXISTS refund_payment_bindings (
                payment_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL REFERENCES refund_orders(id),
                received_cents INTEGER NOT NULL CHECK (received_cents > 0),
                allocated_cents INTEGER NOT NULL CHECK (allocated_cents > 0),
                bound_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ticket_refund_apps (
                app_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                ticket_no TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'applied'
                    CHECK (state IN ('applied', 'completed')),
                created_at TEXT NOT NULL,
                created_request_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (order_id, ticket_no)
            );

            -- 一条分摊行对应一笔原付款的退款进度；payment_refund_id 为支付端稳定幂等号
            CREATE TABLE IF NOT EXISTS refund_lines (
                line_id TEXT PRIMARY KEY,
                app_id TEXT NOT NULL REFERENCES ticket_refund_apps(app_id) ON DELETE CASCADE,
                order_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                ticket_no TEXT NOT NULL,
                payment_id TEXT NOT NULL,
                amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                payment_refund_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK
                    (status IN ('pending', 'unknown', 'failed', 'succeeded')),
                confirmed_cents INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_cents >= 0),
                attempts INTEGER NOT NULL DEFAULT 0,
                last_code TEXT,
                last_message TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS refund_line_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                line_id TEXT NOT NULL REFERENCES refund_lines(line_id) ON DELETE CASCADE,
                seq INTEGER NOT NULL,
                request_id TEXT,
                phase TEXT NOT NULL,
                outcome TEXT NOT NULL,
                http_status INTEGER,
                error_code TEXT,
                detail_json TEXT NOT NULL,
                at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS refund_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                order_id TEXT,
                ticket_no TEXT,
                event_type TEXT NOT NULL,
                at TEXT NOT NULL,
                request_id TEXT,
                detail_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_refund_tickets_session
                ON refund_order_tickets(session_id, ticket_no);
            CREATE INDEX IF NOT EXISTS idx_refund_allocs_order
                ON refund_order_allocations(order_id, ticket_no);
            CREATE INDEX IF NOT EXISTS idx_refund_lines_app ON refund_lines(app_id);
            CREATE INDEX IF NOT EXISTS idx_refund_events_ticket
                ON refund_events(order_id, ticket_no, id);
            """
        )
    finally:
        conn.close()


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


def _cents(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise LedgerError(
            "VALIDATION_ERROR", f"{field} must be a positive integer number of cents",
            details={"field": field, "received": value},
        )
    if value <= 0:
        raise LedgerError(
            "VALIDATION_ERROR", f"{field} must be a positive integer (cents)",
            details={"field": field, "received": value},
        )
    return value


def _gate_tables_ready(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'gate_sessions'"
    ).fetchone()
    return row is not None


def measurement_stop_info(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    """场次是否因测厚读数规则进入过待清场（pending_clearance 事件只可能由
    读数失格的状态翻转写入；清场后事件仍保留）。"""
    row = conn.execute(
        "SELECT at, request_id, detail_json FROM session_events "
        "WHERE session_id = ? AND event_type = 'pending_clearance' "
        "ORDER BY id DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    if row is None:
        return {"stopped": False}
    detail = parse_json(row["detail_json"], {})
    return {
        "stopped": True,
        "at": row["at"],
        "request_id": row["request_id"],
        "trigger": detail.get("trigger") if isinstance(detail, dict) else None,
        "failures": detail.get("failures") if isinstance(detail, dict) else None,
    }


def evaluate_ticket_gate(conn: sqlite3.Connection, session_id: str,
                         ticket_no: str) -> dict[str, Any]:
    """按门岗台账核对一张未办退款的票的使用情况，给出四态中的门岗结论与依据。"""
    entry = conn.execute(
        "SELECT * FROM gate_entries WHERE session_id = ? AND ticket_no = ? "
        "ORDER BY ts, record_id LIMIT 1",
        (session_id, ticket_no),
    ).fetchone()
    if entry is not None:
        return {
            "state": TICKET_USED,
            "reason_code": "verified_entry",
            "reason": "中心已收到该票的核实进场记录；之后离场不改变“已使用”结论",
            "condition": None,
            "evidence": {
                "verified_entry": {
                    "record_id": entry["record_id"],
                    "receipt_id": entry["receipt_id"],
                    "gate_id": entry["gate_id"],
                    "ticket_no": entry["ticket_no"],
                    "ts": entry["ts"],
                    "record_status": entry["status"],
                }
            },
        }

    assignment = None
    gate_view: dict[str, Any] | None = None
    if _gate_tables_ready(conn):
        assignment = conn.execute(
            "SELECT gate_id FROM gate_tickets WHERE session_id = ? AND ticket_no = ?",
            (session_id, ticket_no),
        ).fetchone()

    if assignment is None:
        return {
            "state": TICKET_REFUNDABLE,
            "reason_code": "never_assigned_to_gate",
            "reason": "该票从未分给任何门岗，没有任何门岗能凭已下发额度验它进场",
            "condition": "never_assigned",
            "evidence": {"gate_assignment": None, "gate_view": None},
        }

    gate_id = assignment["gate_id"]
    gate_view = _gate_view(conn, session_id).get(
        gate_id,
        {"issued": 0, "consumed_known": 0, "outstanding": 0,
         "deactivated": False, "reclaimed": False, "handed_over": False},
    )
    evidence = {"gate_assignment": {"gate_id": gate_id}, "gate_view": gate_view}

    if gate_view.get("handed_over"):
        return {
            "state": TICKET_REFUNDABLE,
            "reason_code": "gate_handover_settled",
            "reason": f"所属门岗 {gate_id} 已停用封存、记录齐全并结清入场交接；"
                      "封存记录中没有该票，说明它未被验放",
            "condition": "handover_settled",
            "evidence": evidence,
        }

    if int(gate_view.get("issued", 0)) > 0 \
            and int(gate_view.get("consumed_known", 0)) >= int(gate_view.get("issued", 0)):
        return {
            "state": TICKET_REFUNDABLE,
            "reason_code": "gate_quota_fully_verified",
            "reason": f"所属门岗 {gate_id} 的全部已发额度 "
                      f"({gate_view['issued']}) 都已由核实的进场记录用完，"
                      "该票不在核实进场记录中且门岗不可能再为它放行",
            "condition": "quota_fully_consumed",
            "evidence": evidence,
        }

    return {
        "state": TICKET_GATE_PENDING,
        "reason_code": "gate_usage_unclear",
        "reason": f"该票分给门岗 {gate_id}，其已发额度尚有 "
                  f"{gate_view.get('outstanding', 0)} 个未被中心核实记录匹配的留位、"
                  "门岗也未交接完；断网门岗仍可能已离线放行并稍后补报，须等使用情况明了",
        "condition": None,
        "evidence": evidence,
    }


class RefundService:
    """售票处退费台账用例；与养护/租鞋/门岗共享同一 Database。"""

    def __init__(self, db: Database, payment_client: Any | None = None) -> None:
        self.db = db
        self.payments = payment_client or PaymentHttpClient(
            "http://127.0.0.1:8090"
        )
        # 同一进程内对同一票的办理再加一把票级锁，减少并发催办的交叉调用；
        # 资金严格一次由支付端稳定 refund_id 与中心写事务保证。
        self._ticket_locks_guard = threading.Lock()
        self._ticket_locks: dict[str, threading.RLock] = {}
        init_refund_schema(db)

    def close(self) -> None:
        return None

    def _ticket_lock(self, key: str) -> threading.RLock:
        with self._ticket_locks_guard:
            lock = self._ticket_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._ticket_locks[key] = lock
            return lock

    # ------------------------------------------------------------- idempotency

    @staticmethod
    def _hash_payload(payload: dict[str, Any]) -> str:
        return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()

    def _replay(
        self, conn: sqlite3.Connection, request_id: str, method: str,
        path: str, payload_hash: str,
    ) -> Result | None:
        row = conn.execute(
            "SELECT * FROM idempotency_keys WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            return None
        if row["payload_hash"] != payload_hash or row["method"] != method \
                or row["path"] != path:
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
        return Result(int(row["status_code"]), json.loads(row["response_json"]),
                      replayed=True)

    @staticmethod
    def _store_result(conn: sqlite3.Connection, request_id: str, method: str,
                      path: str, payload_hash: str, result: Result) -> None:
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

    def _add_event(self, conn: sqlite3.Connection, event_type: str,
                   detail: dict[str, Any], *, session_id: str | None = None,
                   order_id: str | None = None, ticket_no: str | None = None,
                   request_id: str | None = None) -> None:
        conn.execute(
            """
            INSERT INTO refund_events
                (session_id, order_id, ticket_no, event_type, at, request_id,
                 detail_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (session_id, order_id, ticket_no, event_type, now_iso(), request_id,
             canonical_json(detail)),
        )

    # ------------------------------------------------------------- 读模型

    def _attempt_views(self, conn: sqlite3.Connection, line_id: str) -> list[dict]:
        return [
            {
                "seq": row["seq"],
                "request_id": row["request_id"],
                "phase": row["phase"],
                "outcome": row["outcome"],
                "http_status": row["http_status"],
                "error_code": row["error_code"],
                "detail": parse_json(row["detail_json"], {}),
                "at": row["at"],
            }
            for row in conn.execute(
                "SELECT * FROM refund_line_attempts WHERE line_id = ? ORDER BY id",
                (line_id,),
            ).fetchall()
        ]

    def _line_view(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "line_id": row["line_id"],
            "payment_id": row["payment_id"],
            "amount_cents": int(row["amount_cents"]),
            "payment_refund_id": row["payment_refund_id"],
            "status": row["status"],
            "confirmed_cents": int(row["confirmed_cents"]),
            "attempts": int(row["attempts"]),
            "last_error_code": row["last_code"],
            "last_error_message": row["last_message"],
            "updated_at": row["updated_at"],
            "attempt_history": self._attempt_views(conn, row["line_id"]),
        }

    def _app_view(self, conn: sqlite3.Connection, app_row: sqlite3.Row) -> dict[str, Any]:
        lines = [
            self._line_view(conn, row)
            for row in conn.execute(
                "SELECT * FROM refund_lines WHERE app_id = ? ORDER BY rowid",
                (app_row["app_id"],),
            ).fetchall()
        ]
        totals = {
            "ticket_amount_cents": sum(int(l["amount_cents"]) for l in lines),
            "confirmed_cents": sum(int(l["confirmed_cents"]) for l in lines),
            "pending_cents": sum(l["amount_cents"] for l in lines
                                 if l["status"] == LINE_PENDING),
            "unknown_cents": sum(l["amount_cents"] for l in lines
                                 if l["status"] == LINE_UNKNOWN),
            "failed_cents": sum(l["amount_cents"] for l in lines
                                if l["status"] == LINE_FAILED),
            "succeeded_lines": sum(1 for l in lines if l["status"] == LINE_SUCCEEDED),
            "total_lines": len(lines),
        }
        return {
            "app_id": app_row["app_id"],
            "state": app_row["state"],
            "created_at": app_row["created_at"],
            "created_request_id": app_row["created_request_id"],
            "updated_at": app_row["updated_at"],
            "all_confirmed": all(l["status"] == LINE_SUCCEEDED for l in lines),
            "totals": totals,
            "lines": lines,
        }

    def _ticket_view(self, conn: sqlite3.Connection, order_row: sqlite3.Row,
                      ticket_row: sqlite3.Row) -> dict[str, Any]:
        session_id = ticket_row["session_id"]
        ticket_no = ticket_row["ticket_no"]
        session = conn.execute(
            "SELECT status FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        stop = measurement_stop_info(conn, session_id)
        gate_check = evaluate_ticket_gate(conn, session_id, ticket_no)

        allocations = [
            {"payment_id": row["payment_id"], "amount_cents": int(row["amount_cents"])}
            for row in conn.execute(
                "SELECT payment_id, amount_cents FROM refund_order_allocations "
                "WHERE order_id = ? AND ticket_no = ? ORDER BY id",
                (order_row["id"], ticket_no),
            ).fetchall()
        ]
        app_row = conn.execute(
            "SELECT * FROM ticket_refund_apps WHERE order_id = ? AND ticket_no = ?",
            (order_row["id"], ticket_no),
        ).fetchone()

        if app_row is not None:
            state = TICKET_REFUND_APPLIED
            refund = self._app_view(conn, app_row)
            block_code = None
            block_message = None
            refund_allowed = True
        else:
            state = gate_check["state"]
            refund = None
            if not stop["stopped"]:
                refund_allowed = False
                block_code = "REFUND_FLOW_NOT_OPEN"
                block_message = "该场次还没有因测厚读数规则进入过待清场，退费流程尚未开放"
            elif state == TICKET_USED:
                refund_allowed = False
                block_code = "TICKET_ALREADY_USED"
                block_message = gate_check["reason"]
            elif state == TICKET_GATE_PENDING:
                refund_allowed = False
                block_code = "TICKET_GATE_CONFIRMATION_PENDING"
                block_message = gate_check["reason"]
            else:
                refund_allowed = True
                block_code = None
                block_message = None

        events = [
            {
                "id": e["id"], "event_type": e["event_type"], "at": e["at"],
                "request_id": e["request_id"], "detail": parse_json(e["detail_json"], {}),
            }
            for e in conn.execute(
                "SELECT * FROM refund_events WHERE order_id = ? AND ticket_no = ? "
                "ORDER BY id",
                (order_row["id"], ticket_no),
            ).fetchall()
        ]
        return {
            "order_id": order_row["id"],
            "session_id": session_id,
            "session_status": session["status"] if session is not None else None,
            "measurement_stop": stop,
            "ticket_no": ticket_no,
            "ticket_amount_cents": int(ticket_row["ticket_amount_cents"]),
            "state": state,
            "refund_allowed": refund_allowed,
            "block_code": block_code,
            "block_message": block_message,
            "gate_check": gate_check,
            "evidence": gate_check["evidence"],
            "allocations": allocations,
            "refund": refund,
            "events": events,
        }

    def _order_view(self, conn: sqlite3.Connection, order_id: str) -> dict[str, Any]:
        order = conn.execute(
            "SELECT * FROM refund_orders WHERE id = ?", (order_id,)
        ).fetchone()
        if order is None:
            raise LedgerError("REFUND_ORDER_NOT_FOUND",
                              f"refund order {order_id!r} does not exist", status=404)
        tickets = [
            self._ticket_view(conn, order, row)
            for row in conn.execute(
                "SELECT * FROM refund_order_tickets WHERE order_id = ? ORDER BY rowid",
                (order_id,),
            ).fetchall()
        ]
        bindings = []
        for row in conn.execute(
            "SELECT * FROM refund_payment_bindings WHERE order_id = ? ORDER BY payment_id",
            (order_id,),
        ).fetchall():
            confirmed = conn.execute(
                "SELECT COALESCE(SUM(confirmed_cents), 0) AS c FROM refund_lines "
                "WHERE payment_id = ? AND order_id = ?",
                (row["payment_id"], order_id),
            ).fetchone()["c"]
            line_status = {
                r["status"]: int(r["n"])
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM refund_lines "
                    "WHERE payment_id = ? AND order_id = ? GROUP BY status",
                    (row["payment_id"], order_id),
                ).fetchall()
            }
            bindings.append({
                "payment_id": row["payment_id"],
                "received_cents": int(row["received_cents"]),
                "allocated_cents": int(row["allocated_cents"]),
                "confirmed_refunded_cents": int(confirmed),
                "line_status_counts": line_status,
                "bound_at": row["bound_at"],
            })
        session = conn.execute(
            "SELECT status FROM sessions WHERE id = ?", (order["session_id"],)
        ).fetchone()
        return {
            "id": order["id"],
            "session_id": order["session_id"],
            "session_status": session["status"] if session is not None else None,
            "measurement_stop": measurement_stop_info(conn, order["session_id"]),
            "name": order["name"],
            "created_at": order["created_at"],
            "request_id": order["request_id"],
            "payload": parse_json(order["payload_json"], {}),
            "payment_bindings": bindings,
            "tickets": tickets,
        }

    # ------------------------------------------------------------- 登记订单

    def register_order(self, request_id: str, payload: dict[str, Any]) -> Result:
        path = "/api/refund/orders"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay

            if not isinstance(payload, dict):
                raise LedgerError("VALIDATION_ERROR", "JSON request body must be an object")
            session_id = _id_value(payload.get("session_id"), "session_id")
            session = _session_row(conn, session_id)  # 404 SESSION_NOT_FOUND

            if not _gate_tables_ready(conn) or conn.execute(
                "SELECT 1 FROM gate_sessions WHERE session_id = ?", (session_id,)
            ).fetchone() is None:
                raise LedgerError(
                    "GATE_LEDGER_NOT_ENABLED",
                    f"session {session_id!r} was opened without the gate ledger; "
                    "paid group orders can only be registered for gate-ledger sessions",
                    status=409, details={"session_id": session_id},
                )
            if session["status"] != "active":
                raise LedgerError(
                    "REFUND_ORDER_REGISTRATION_CLOSED",
                    "paid orders can only be registered while the gate-ledger session "
                    "is open (status=active); this session is already "
                    f"{session['status']}",
                    status=409,
                    details={"session_id": session_id, "session_status": session["status"]},
                )

            order_id = _id_value(
                payload.get("id"), "order id", default=f"GRP-{uuid.uuid4().hex[:10]}"
            )
            if conn.execute("SELECT 1 FROM refund_orders WHERE id = ?", (order_id,)).fetchone():
                raise LedgerError("REFUND_ORDER_EXISTS",
                                  f"refund order {order_id!r} already exists", status=409)
            name = payload.get("name", "")
            if name is not None and not isinstance(name, str):
                raise LedgerError("VALIDATION_ERROR", "name must be a string")
            name = (name or "")[:120]

            raw_tickets = payload.get("tickets")
            if not isinstance(raw_tickets, list) or not 1 <= len(raw_tickets) <= 100:
                raise LedgerError(
                    "VALIDATION_ERROR", "tickets must be a list of 1..100 ticket objects"
                )

            parsed_tickets: list[tuple[str, int, list[tuple[str, int]]]] = []
            payment_totals: dict[str, int] = {}
            seen_tickets: set[str] = set()
            for raw_ticket in raw_tickets:
                if not isinstance(raw_ticket, dict):
                    raise LedgerError("VALIDATION_ERROR", "each ticket must be an object")
                ticket_no = _id_value(raw_ticket.get("ticket_no"), "ticket_no")
                if ticket_no in seen_tickets:
                    raise LedgerError(
                        "VALIDATION_ERROR", f"duplicate ticket {ticket_no!r} in the order"
                    )
                seen_tickets.add(ticket_no)
                raw_allocs = raw_ticket.get("allocations")
                if not isinstance(raw_allocs, list) or not 1 <= len(raw_allocs) <= 20:
                    raise LedgerError(
                        "VALIDATION_ERROR",
                        f"ticket {ticket_no!r}: allocations must be a list of 1..20 "
                        "{{payment_id, amount_cents}} entries",
                    )
                ticket_total = 0
                allocs: list[tuple[str, int]] = []
                seen_payments: set[str] = set()
                for raw_alloc in raw_allocs:
                    if not isinstance(raw_alloc, dict):
                        raise LedgerError("VALIDATION_ERROR", "allocation must be an object")
                    payment_id = _id_value(
                        raw_alloc.get("payment_id"), "allocations[].payment_id"
                    )
                    if payment_id in seen_payments:
                        raise LedgerError(
                            "VALIDATION_ERROR",
                            f"ticket {ticket_no!r} lists payment {payment_id!r} more than once",
                        )
                    seen_payments.add(payment_id)
                    cents = _cents(raw_alloc.get("amount_cents"),
                                   f"allocations[{payment_id}].amount_cents")
                    ticket_total += cents
                    payment_totals[payment_id] = payment_totals.get(payment_id, 0) + cents
                    allocs.append((payment_id, cents))
                parsed_tickets.append((ticket_no, ticket_total, allocs))

            # 与模拟支付端核对每笔原付款的唯一凭据与实收；分摊合计须恰好等于实收。
            payment_views: dict[str, dict[str, Any]] = {}
            for payment_id, allocated_total in payment_totals.items():
                view = self.payments.get_payment(payment_id)
                payment_views[payment_id] = view
                received = int(view["received_cents"])
                if received != allocated_total:
                    raise LedgerError(
                        "ALLOCATION_SUM_MISMATCH",
                        f"for original payment {payment_id!r}, allocations across the "
                        f"order's tickets sum to {allocated_total} cents but the payment "
                        f"end records received={received} cents; the sums must be exactly equal",
                        status=422,
                        details={
                            "payment_id": payment_id,
                            "allocated_cents": allocated_total,
                            "received_cents": received,
                        },
                    )
                bound = conn.execute(
                    "SELECT order_id FROM refund_payment_bindings WHERE payment_id = ?",
                    (payment_id,),
                ).fetchone()
                if bound is not None:
                    raise LedgerError(
                        "PAYMENT_ALREADY_BOUND",
                        f"original payment {payment_id!r} can only fund one order; "
                        f"it is already bound to order {bound['order_id']!r}",
                        status=409,
                        details={"payment_id": payment_id, "order_id": bound["order_id"]},
                    )

            # 一个场次的同一票号只可售一次（中心售票登记唯一性）。
            for ticket_no, _total, _allocs in parsed_tickets:
                sold = conn.execute(
                    "SELECT order_id FROM refund_order_tickets "
                    "WHERE session_id = ? AND ticket_no = ?",
                    (session_id, ticket_no),
                ).fetchone()
                if sold is not None:
                    raise LedgerError(
                        "TICKET_ALREADY_SOLD",
                        f"ticket {ticket_no!r} was already sold in session {session_id!r} "
                        f"by order {sold['order_id']!r}",
                        status=409,
                        details={"session_id": session_id, "ticket_no": ticket_no,
                                 "order_id": sold["order_id"]},
                    )

            created_at = now_iso()
            conn.execute(
                "INSERT INTO refund_orders "
                "(id, session_id, name, created_at, request_id, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (order_id, session_id, name, created_at, request_id,
                 canonical_json(payload)),
            )
            for ticket_no, ticket_total, allocs in parsed_tickets:
                conn.execute(
                    "INSERT INTO refund_order_tickets "
                    "(order_id, session_id, ticket_no, ticket_amount_cents, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (order_id, session_id, ticket_no, ticket_total, created_at),
                )
                for payment_id, cents in allocs:
                    conn.execute(
                        "INSERT INTO refund_order_allocations "
                        "(order_id, session_id, ticket_no, payment_id, amount_cents) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (order_id, session_id, ticket_no, payment_id, cents),
                    )
            for payment_id, allocated_total in payment_totals.items():
                conn.execute(
                    "INSERT INTO refund_payment_bindings "
                    "(payment_id, order_id, received_cents, allocated_cents, bound_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (payment_id, order_id,
                     int(payment_views[payment_id]["received_cents"]),
                     allocated_total, created_at),
                )
            self._add_event(
                conn, "paid_order_registered",
                {"session_id": session_id,
                 "ticket_count": len(parsed_tickets),
                 "tickets": [t[0] for t in parsed_tickets],
                 "payments": {pid: total for pid, total in payment_totals.items()}},
                session_id=session_id, order_id=order_id, request_id=request_id,
            )

            order_view = self._order_view(conn, order_id)
            body = {
                "order": order_view,
                "payment_verification": [
                    {
                        "payment_id": pid,
                        "received_cents": int(view["received_cents"]),
                        "refunded_cents_at_registration": int(view["refunded_cents"]),
                        "allocated_cents": payment_totals[pid],
                    }
                    for pid, view in payment_views.items()
                ],
            }
            result = Result(201, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    # ------------------------------------------------------------- 退款办理

    def _record_attempt(self, conn: sqlite3.Connection, line_id: str,
                        request_id: str | None, phase: str, outcome: str,
                        *, http_status: int | None = None,
                        error_code: str | None = None, detail: dict | None = None) -> int:
        seq_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq "
            "FROM refund_line_attempts WHERE line_id = ?",
            (line_id,),
        ).fetchone()
        seq = int(seq_row["next_seq"])
        conn.execute(
            """
            INSERT INTO refund_line_attempts
                (line_id, seq, request_id, phase, outcome, http_status,
                 error_code, detail_json, at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (line_id, seq, request_id, phase, outcome, http_status, error_code,
             canonical_json(detail or {}), now_iso()),
        )
        return seq

    def _refresh_app_state(self, conn: sqlite3.Connection, app_id: str) -> str:
        app = conn.execute("SELECT state FROM ticket_refund_apps WHERE app_id = ?",
                          (app_id,)).fetchone()
        if app is None:
            return APP_APPLIED
        done = conn.execute(
            "SELECT COUNT(*) AS n, SUM(CASE WHEN status = 'succeeded' THEN 1 ELSE 0 END)"
            " AS ok FROM refund_lines WHERE app_id = ?",
            (app_id,),
        ).fetchone()
        total = int(done["n"])
        ok = int(done["ok"] or 0)
        new_state = APP_COMPLETED if total > 0 and ok == total else APP_APPLIED
        if app["state"] != new_state:
            conn.execute(
                "UPDATE ticket_refund_apps SET state = ?, updated_at = ? WHERE app_id = ?",
                (new_state, now_iso(), app_id),
            )
            if new_state == APP_COMPLETED:
                app_row = conn.execute(
                    "SELECT * FROM ticket_refund_apps WHERE app_id = ?", (app_id,)
                ).fetchone()
                conn.execute(
                    """
                    INSERT INTO refund_events
                        (session_id, order_id, ticket_no, event_type, at, request_id,
                         detail_json)
                    VALUES (?, ?, ?, 'ticket_refund_completed', ?, NULL, ?)
                    """,
                    (app_row["session_id"], app_row["order_id"], app_row["ticket_no"],
                     now_iso(),
                     canonical_json({"all_lines_confirmed": True})),
                )
        else:
            conn.execute(
                "UPDATE ticket_refund_apps SET updated_at = ? WHERE app_id = ?",
                (now_iso(), app_id),
            )
        return new_state

    def _process_lines(self, conn: sqlite3.Connection, app_row: sqlite3.Row,
                       request_id: str, phase: str) -> list[dict[str, Any]]:
        """对应用下所有未结清行向支付端发起/催办退款；逐行记录结果。

        支付调用在调用方的写事务内执行；单行的通信/业务失败被捕获并落到
        行状态，不影响其他行与整次办理提交。
        """
        lines = conn.execute(
            "SELECT * FROM refund_lines WHERE app_id = ? ORDER BY rowid",
            (app_row["app_id"],),
        ).fetchall()
        views: list[dict[str, Any]] = []
        for line in lines:
            if line["status"] == LINE_SUCCEEDED:
                views.append(self._line_view(conn, line))
                continue
            try:
                body = self.payments.refund(
                    line["payment_id"], line["payment_refund_id"], int(line["amount_cents"])
                )
            except PaymentError as exc:
                if exc.code == "PAYMENT_UNREACHABLE":
                    new_status = LINE_UNKNOWN
                    outcome = "transport_error"
                    http_status = None
                else:
                    # 支付端明确业务拒绝（如 REFUND_DECLINED / 4xx）：记明确失败，可重试。
                    new_status = LINE_FAILED
                    outcome = "rejected"
                    http_status = exc.status
                conn.execute(
                    """
                    UPDATE refund_lines
                    SET status = ?, attempts = attempts + 1, last_code = ?,
                        last_message = ?, updated_at = ?
                    WHERE line_id = ?
                    """,
                    (new_status, exc.code, exc.message[:500], now_iso(), line["line_id"]),
                )
                self._record_attempt(
                    conn, line["line_id"], request_id, phase, outcome,
                    http_status=http_status, error_code=exc.code,
                    detail={"message": exc.message[:300], "details": exc.details},
                )
            else:
                replayed = bool(body.get("replayed"))
                conn.execute(
                    """
                    UPDATE refund_lines
                    SET status = 'succeeded', confirmed_cents = amount_cents,
                        attempts = attempts + 1, last_code = NULL,
                        last_message = NULL, updated_at = ?
                    WHERE line_id = ?
                    """,
                    (now_iso(), line["line_id"]),
                )
                self._record_attempt(
                    conn, line["line_id"], request_id, phase,
                    "replayed" if replayed else "succeeded",
                    http_status=200,
                    detail={"payment_response": body.get("refund"),
                            "replayed": replayed},
                )
            refreshed = conn.execute(
                "SELECT * FROM refund_lines WHERE line_id = ?", (line["line_id"],)
            ).fetchone()
            views.append(self._line_view(conn, refreshed))
        self._refresh_app_state(conn, app_row["app_id"])
        return views

    def refund_ticket(self, order_id: str, ticket_no: str, request_id: str,
                      payload: dict[str, Any]) -> Result:
        """对一张可退票发起退款；已申请过则作为重复催办/继续办理。"""
        path = f"/api/refund/orders/{order_id}/tickets/{ticket_no}/refund"
        payload_hash = self._hash_payload(payload)
        # 票级锁串行化同一票的并发办理；资金安全另由支付端幂等号保证。
        with self._ticket_lock(f"{order_id}:{ticket_no}"):
            with self.db.write_tx() as conn:
                replay = self._replay(conn, request_id, "POST", path, payload_hash)
                if replay is not None:
                    return replay

                order_row = conn.execute(
                    "SELECT * FROM refund_orders WHERE id = ?", (order_id,)
                ).fetchone()
                if order_row is None:
                    raise LedgerError("REFUND_ORDER_NOT_FOUND",
                                      f"refund order {order_id!r} does not exist", status=404)
                ticket_row = conn.execute(
                    "SELECT * FROM refund_order_tickets "
                    "WHERE order_id = ? AND ticket_no = ?",
                    (order_id, ticket_no),
                ).fetchone()
                if ticket_row is None:
                    raise LedgerError(
                        "REFUND_TICKET_NOT_FOUND",
                        f"ticket {ticket_no!r} is not registered in order {order_id!r}",
                        status=404,
                    )
                session_id = ticket_row["session_id"]
                _session_row(conn, session_id)  # 404 校验

                app_row = conn.execute(
                    "SELECT * FROM ticket_refund_apps WHERE order_id = ? AND ticket_no = ?",
                    (order_id, ticket_no),
                ).fetchone()

                if app_row is None:
                    phase = "initiate"
                    stop = measurement_stop_info(conn, session_id)
                    if not stop["stopped"]:
                        raise LedgerError(
                            "REFUND_FLOW_NOT_OPEN",
                            "only sessions that entered pending clearance because of "
                            "thickness measurement can be refunded through this flow",
                            status=409,
                            details={"session_id": session_id, "measurement_stop": stop},
                        )
                    gate_check = evaluate_ticket_gate(conn, session_id, ticket_no)
                    if gate_check["state"] == TICKET_USED:
                        raise LedgerError(
                            "TICKET_ALREADY_USED",
                            "verified entry exists for this ticket; used tickets are "
                            "never refundable even after exit",
                            status=409,
                            details={"ticket_no": ticket_no, "gate_check": gate_check},
                        )
                    if gate_check["state"] == TICKET_GATE_PENDING:
                        raise LedgerError(
                            "TICKET_GATE_CONFIRMATION_PENDING",
                            "this ticket's gate usage is not yet clear; wait for the "
                            "gate records/handover or quota resolution before refunding",
                            status=409,
                            details={"ticket_no": ticket_no, "gate_check": gate_check},
                        )
                    # gate_check.state == refundable：创建申请与固定分摊行。
                    app_id = f"RA-{uuid.uuid4().hex[:16]}"
                    now = now_iso()
                    conn.execute(
                        """
                        INSERT INTO ticket_refund_apps
                            (app_id, order_id, session_id, ticket_no, state,
                             created_at, created_request_id, updated_at)
                        VALUES (?, ?, ?, ?, 'applied', ?, ?, ?)
                        """,
                        (app_id, order_id, session_id, ticket_no, now, request_id, now),
                    )
                    alloc_rows = conn.execute(
                        "SELECT * FROM refund_order_allocations "
                        "WHERE order_id = ? AND ticket_no = ? ORDER BY id",
                        (order_id, ticket_no),
                    ).fetchall()
                    for alloc in alloc_rows:
                        line_id = f"RL-{uuid.uuid4().hex[:16]}"
                        # 稳定退款号：同一分摊行在所有催办/重试/重启后保持不变。
                        refund_id = f"RF-{order_id}-{ticket_no}-{alloc['payment_id']}"
                        conn.execute(
                            """
                            INSERT INTO refund_lines
                                (line_id, app_id, order_id, session_id, ticket_no,
                                 payment_id, amount_cents, payment_refund_id,
                                 status, confirmed_cents, attempts, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, 0, ?)
                            """,
                            (line_id, app_id, order_id, session_id, ticket_no,
                             alloc["payment_id"], int(alloc["amount_cents"]),
                             refund_id, now),
                        )
                    self._add_event(
                        conn, "ticket_refund_applied",
                        {"ticket_amount_cents": int(ticket_row["ticket_amount_cents"]),
                         "allocations": [
                             {"payment_id": a["payment_id"],
                              "amount_cents": int(a["amount_cents"])}
                             for a in alloc_rows]},
                        session_id=session_id, order_id=order_id,
                        ticket_no=ticket_no, request_id=request_id,
                    )
                    app_row = conn.execute(
                        "SELECT * FROM ticket_refund_apps WHERE app_id = ?", (app_id,)
                    ).fetchone()
                else:
                    phase = "urge"

                self._process_lines(conn, app_row, request_id, phase)

                ticket_view = self._ticket_view(conn, order_row, ticket_row)
                body = {
                    "order_id": order_id,
                    "ticket_no": ticket_no,
                    "ticket": ticket_view,
                    "message": "refund processing finished; per-payment progress is in "
                               "ticket.refund.lines (pending/unknown/failed/succeeded)",
                }
                result = Result(200, body)
                self._store_result(conn, request_id, "POST", path, payload_hash, result)
                return result

    # ------------------------------------------------------------- 对账

    def reconcile(self, request_id: str, payload: dict[str, Any]) -> Result:
        """从模拟支付端的持久记录核对所有未结清分摊行，并按实际退款确认。

        连接恢复后售票处的对账入口；也可用更窄的过滤条件
        ``{"order_id": ..., "ticket_no": ..., "payment_id": ...}``。
        """
        path = "/api/refund/reconcile"
        payload_hash = self._hash_payload(payload)
        with self.db.write_tx() as conn:
            replay = self._replay(conn, request_id, "POST", path, payload_hash)
            if replay is not None:
                return replay
            if not isinstance(payload, dict):
                raise LedgerError("VALIDATION_ERROR", "JSON body must be an object")

            where = ["l.status != 'succeeded'"]
            params: list[Any] = []
            if payload.get("order_id") is not None:
                where.append("l.order_id = ?")
                params.append(_id_value(payload["order_id"], "order_id"))
            if payload.get("ticket_no") is not None:
                where.append("l.ticket_no = ?")
                params.append(_id_value(payload["ticket_no"], "ticket_no"))
            if payload.get("payment_id") is not None:
                where.append("l.payment_id = ?")
                params.append(_id_value(payload["payment_id"], "payment_id"))
            lines = conn.execute(
                f"SELECT * FROM refund_lines l WHERE {' AND '.join(where)} "
                "ORDER BY l.rowid",
                params,
            ).fetchall()

            payment_cache: dict[str, dict[str, Any]] = {}
            payment_errors: list[dict[str, Any]] = []
            for payment_id in sorted({l["payment_id"] for l in lines}):
                try:
                    payment_cache[payment_id] = self.payments.get_payment(payment_id)
                except PaymentError as exc:
                    payment_errors.append({
                        "payment_id": payment_id,
                        "code": exc.code,
                        "message": exc.message,
                    })
                    for line in lines:
                        if line["payment_id"] == payment_id:
                            self._record_attempt(
                                conn, line["line_id"], request_id, "reconcile",
                                "transport_error", http_status=exc.status,
                                error_code=exc.code,
                                detail={"message": exc.message[:300]},
                            )

            reconciled: list[dict[str, Any]] = []
            still_open: list[dict[str, Any]] = []
            affected_apps: set[str] = set()
            for line in lines:
                affected_apps.add(line["app_id"])
                payment = payment_cache.get(line["payment_id"])
                if payment is None:
                    still_open.append({"line_id": line["line_id"],
                                       "payment_id": line["payment_id"],
                                       "status": line["status"],
                                       "reason": "payment_end_unreachable"})
                    continue
                record = next(
                    (r for r in payment.get("refunds", [])
                     if r.get("refund_id") == line["payment_refund_id"]),
                    None,
                )
                if record is not None and record.get("status") == "succeeded":
                    if int(record["amount_cents"]) != int(line["amount_cents"]):
                        self._record_attempt(
                            conn, line["line_id"], request_id, "reconcile",
                            "amount_mismatch", http_status=200,
                            error_code="RECONCILE_AMOUNT_MISMATCH",
                            detail={"line_amount_cents": line["amount_cents"],
                                    "payment_amount_cents": record["amount_cents"]},
                        )
                        still_open.append({"line_id": line["line_id"],
                                           "payment_id": line["payment_id"],
                                           "status": line["status"],
                                           "reason": "amount_mismatch"})
                        continue
                    conn.execute(
                        """
                        UPDATE refund_lines
                        SET status = 'succeeded', confirmed_cents = amount_cents,
                            last_code = NULL, last_message = NULL, updated_at = ?
                        WHERE line_id = ?
                        """,
                        (now_iso(), line["line_id"]),
                    )
                    self._record_attempt(
                        conn, line["line_id"], request_id, "reconcile",
                        "confirmed_by_payment_record", http_status=200,
                        detail={"payment_refund": record},
                    )
                    refreshed = conn.execute(
                        "SELECT * FROM refund_lines WHERE line_id = ?",
                        (line["line_id"],),
                    ).fetchone()
                    view = self._line_view(conn, refreshed)
                    reconciled.append(view)
                else:
                    self._record_attempt(
                        conn, line["line_id"], request_id, "reconcile",
                        "instruction_not_found", http_status=200,
                        detail={"payment_refund_id": line["payment_refund_id"],
                                "current_status": line["status"]},
                    )
                    still_open.append({
                        "line_id": line["line_id"],
                        "payment_id": line["payment_id"],
                        "payment_refund_id": line["payment_refund_id"],
                        "amount_cents": int(line["amount_cents"]),
                        "status": line["status"],
                        "reason": "no_succeeded_refund_record_at_payment_end",
                    })

            for app_id in affected_apps:
                self._refresh_app_state(conn, app_id)

            body = {
                "reconciled": reconciled,
                "still_open": still_open,
                "payment_errors": payment_errors,
                "payments_checked": sorted(payment_cache.keys()),
                "note": "only refund records confirmed at the payment end are counted "
                        "as refunded; failed lines can be retried via the ticket refund entry",
            }
            result = Result(200, body)
            self._store_result(conn, request_id, "POST", path, payload_hash, result)
            return result

    # ------------------------------------------------------------- 查询入口

    def ledger(self) -> Result:
        conn = self.db.read_conn()
        try:
            orders = [
                self._order_view(conn, row["id"])
                for row in conn.execute(
                    "SELECT id FROM refund_orders ORDER BY created_at, rowid"
                ).fetchall()
            ]
            state_counts = {TICKET_USED: 0, TICKET_GATE_PENDING: 0,
                            TICKET_REFUNDABLE: 0, TICKET_REFUND_APPLIED: 0}
            confirmed = 0
            for order in orders:
                for ticket in order["tickets"]:
                    state_counts[ticket["state"]] += 1
                    if ticket["refund"]:
                        confirmed += int(ticket["refund"]["totals"]["confirmed_cents"])
            return Result(200, {
                "ledger": "ticket-refund",
                "summary": {
                    "order_count": len(orders),
                    "ticket_count": sum(len(o["tickets"]) for o in orders),
                    "ticket_states": state_counts,
                    "confirmed_refunded_cents": confirmed,
                },
                "orders": orders,
            })
        finally:
            conn.close()

    def get_order(self, order_id: str) -> Result:
        conn = self.db.read_conn()
        try:
            return Result(200, {"order": self._order_view(conn, order_id)})
        finally:
            conn.close()

    def get_ticket(self, ticket_no: str, session_id: str | None = None,
                   order_id: str | None = None) -> Result:
        conn = self.db.read_conn()
        try:
            sql = ("SELECT o.*, t.session_id AS session_id, t.ticket_no AS ticket_no, "
                   "t.ticket_amount_cents AS ticket_amount_cents "
                   "FROM refund_order_tickets t JOIN refund_orders o ON o.id = t.order_id "
                   "WHERE t.ticket_no = ?")
            params: list[Any] = [ticket_no]
            if session_id is not None:
                sql += " AND t.session_id = ?"
                params.append(session_id)
            if order_id is not None:
                sql += " AND t.order_id = ?"
                params.append(order_id)
            rows = conn.execute(sql, params).fetchall()
            if not rows:
                raise LedgerError(
                    "REFUND_TICKET_NOT_FOUND",
                    f"registered ticket {ticket_no!r} not found"
                    + (f" in session {session_id!r}" if session_id else ""),
                    status=404,
                )
            if len(rows) > 1 and session_id is None and order_id is None:
                raise LedgerError(
                    "TICKET_NUMBER_AMBIGUOUS",
                    f"ticket number {ticket_no!r} is registered in multiple sessions; "
                    "provide session_id or use the order-scoped path",
                    status=409,
                    details={"matches": [{"order_id": r["id"], "session_id": r["session_id"]}
                                        for r in rows]},
                )
            row = rows[0]
            order_row = conn.execute(
                "SELECT * FROM refund_orders WHERE id = ?", (row["id"],)
            ).fetchone()
            ticket_row = conn.execute(
                "SELECT * FROM refund_order_tickets WHERE order_id = ? AND ticket_no = ?",
                (row["id"], ticket_no),
            ).fetchone()
            return Result(200, {"ticket": self._ticket_view(conn, order_row, ticket_row)})
        finally:
            conn.close()

    def get_payment_live(self, payment_id: str) -> Result:
        """中心代查支付端：返回每笔原付款在模拟支付端的实际退回记录。"""
        view = self.payments.get_payment(payment_id)
        return Result(200, {"payment": view})
