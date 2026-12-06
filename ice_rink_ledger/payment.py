#!/usr/bin/env python3
"""模拟支付端进程（独立进程 + 独立持久 SQLite）。

售票处的“原路退费”以本进程为唯一支付事实来源：

- 每笔原付款有唯一凭据 ``credential`` 与模拟实收金额 ``received_cents``
  （正整数分）；登记团体订单时中心会实时查询本进程核对。
- 退款指令以稳定的 ``refund_id``（中心按“订单-票-原付款分摊行”确定性
  生成）幂等：同一 refund_id 重送只返回原结果，**不会第二次动钱**；
  累计成功退款不得超过实收（事务内硬检查 + 持久余额）。
- 故障脚本可逐笔原付款复现三种链路/支付情形：
  * ``reject``：支付端明确拒绝（HTTP 409 ``REFUND_DECLINED``），不记账、
    不占用 refund_id，中心可清理故障后用同一 refund_id 重试；
  * ``drop_reply``：退款已落账（refunded_cents 已增加、退款指令已持久化）
    后，不发送任何 HTTP 响应直接挂断连接 —— 复现“已退款但回复丢失”，
    中心只能把该行记为待确认，随后靠对账（查询本进程退款记录）核实；
  * 暂时断开：用 ``proxy.py`` 断开中心到本进程的 TCP 链路（见
    examples/refund_demo.py 与 README 第四部分），请求到不了支付端，
    稳定 refund_id 保证恢复后重试/对账绝不重复退款。

用法：
    python3 -I payment.py --host 127.0.0.1 --port 8090 --db data/payment.db

管理/查询：
    curl -sS http://127.0.0.1:8090/healthz
    curl -sS -X POST http://127.0.0.1:8090/admin/payments \
      -H 'Content-Type: application/json' \
      --data '{"credential":"PAY-G1-1","received_cents":5200}'
    curl -sS http://127.0.0.1:8090/payments/PAY-G1-1
    curl -sS -X POST http://127.0.0.1:8090/admin/faults \
      -H 'Content-Type: application/json' \
      --data '{"credential":"PAY-G1-1","mode":"drop_reply","times":1}'
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import sqlite3
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from storage import canonical_json, now_iso  # noqa: E402

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
REFUND_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")
MAX_BODY_BYTES = 1_000_000

FAULT_MODES = ("none", "reject", "drop_reply")


class PayError(Exception):
    """支付端预期内错误；status 为返回给调用方的 HTTP 状态码。"""

    def __init__(self, code: str, message: str, *, status: int = 400,
                 details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


class PaymentDB:
    """支付端自有持久存储：单连接 + 进程内锁；文件即状态，重启继续。"""

    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(
            path, timeout=15.0, isolation_level=None, check_same_thread=False
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA busy_timeout = 15000")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS payments (
                credential TEXT PRIMARY KEY,
                received_cents INTEGER NOT NULL CHECK (received_cents > 0),
                refunded_cents INTEGER NOT NULL DEFAULT 0
                    CHECK (refunded_cents >= 0),
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            -- 已成功的退款指令（稳定 refund_id 主键 = 严格一次动钱）。
            -- 明确拒绝不写本表，因此同一 refund_id 在故障解除后可重试。
            CREATE TABLE IF NOT EXISTS refund_instructions (
                refund_id TEXT PRIMARY KEY,
                credential TEXT NOT NULL REFERENCES payments(credential),
                amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                status TEXT NOT NULL DEFAULT 'succeeded'
                    CHECK (status = 'succeeded'),
                created_at TEXT NOT NULL,
                settled_at TEXT NOT NULL
            );

            -- 每次退款调用的审计尝试（含被模拟拒绝的调用）。
            CREATE TABLE IF NOT EXISTS refund_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                refund_id TEXT NOT NULL,
                credential TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                outcome TEXT NOT NULL,
                http_status INTEGER,
                error_code TEXT,
                detail_json TEXT NOT NULL,
                at TEXT NOT NULL
            );

            -- 逐笔原付款的脚本化故障（重启后仍按剩余次数生效）。
            CREATE TABLE IF NOT EXISTS fault_scripts (
                credential TEXT PRIMARY KEY REFERENCES payments(credential),
                mode TEXT NOT NULL CHECK (mode IN ('none','reject','drop_reply')),
                remaining INTEGER NOT NULL DEFAULT 0 CHECK (remaining >= 0),
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_refund_instructions_payment
                ON refund_instructions(credential);
            """
        )
        self.lock = threading.RLock()


def _id_value(value: object, field: str) -> str:
    if not isinstance(value, str) or not ID_RE.match(value):
        raise PayError(
            "VALIDATION_ERROR",
            f"{field} must be 1-64 characters from letters, digits, '_', '.', ':', '-'",
            details={"field": field, "received": value},
        )
    return value


def _refund_id_value(value: object) -> str:
    if not isinstance(value, str) or not REFUND_ID_RE.match(value):
        raise PayError(
            "VALIDATION_ERROR",
            "refund_id must be 1-200 characters from letters, digits, '_', '.', ':', '-'",
            details={"received": value},
        )
    return value


def _positive_cents(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PayError(
            "VALIDATION_ERROR", f"{field} must be a positive integer number of cents",
            details={"field": field, "received": value},
        )
    if value <= 0:
        raise PayError(
            "VALIDATION_ERROR", f"{field} must be positive",
            details={"field": field, "received": value},
        )
    if value > 10**12:
        raise PayError("VALIDATION_ERROR", f"{field} is too large")
    return value


class PaymentCore:
    """支付模拟用例（与 HTTP 层解耦，便于测试直接调用）。"""

    def __init__(self, db_path: str) -> None:
        self.db = PaymentDB(db_path)

    def close(self) -> None:
        self.db.conn.close()

    # ----------------------------------------------------------- 原付款登记

    def create_payment(self, payload: dict) -> dict:
        credential = _id_value(payload.get("credential"), "credential")
        received = _positive_cents(payload.get("received_cents"), "received_cents")
        note = payload.get("note", "")
        if note is not None and not isinstance(note, str):
            raise PayError("VALIDATION_ERROR", "note must be a string")
        note = (note or "")[:200]
        with self.db.lock:
            if self.db.conn.execute(
                "SELECT 1 FROM payments WHERE credential = ?", (credential,)
            ).fetchone():
                raise PayError(
                    "PAYMENT_EXISTS",
                    f"payment credential {credential!r} already exists",
                    status=409,
                    details={"credential": credential},
                )
            self.db.conn.execute(
                "INSERT INTO payments (credential, received_cents, refunded_cents,"
                " note, created_at) VALUES (?, ?, 0, ?, ?)",
                (credential, received, note, now_iso()),
            )
            return self.get_payment(credential)

    def list_payments(self) -> dict:
        with self.db.lock:
            rows = self.db.conn.execute(
                "SELECT credential, received_cents, refunded_cents, note, created_at "
                "FROM payments ORDER BY created_at, credential"
            ).fetchall()
            return {"payments": [self._payment_view(row) for row in rows]}

    def _payment_view(self, row: sqlite3.Row) -> dict:
        refunds = [
            {
                "refund_id": r["refund_id"],
                "amount_cents": int(r["amount_cents"]),
                "status": r["status"],
                "created_at": r["created_at"],
                "settled_at": r["settled_at"],
            }
            for r in self.db.conn.execute(
                "SELECT * FROM refund_instructions WHERE credential = ? "
                "ORDER BY settled_at, rowid",
                (row["credential"],),
            ).fetchall()
        ]
        return {
            "credential": row["credential"],
            "received_cents": int(row["received_cents"]),
            "refunded_cents": int(row["refunded_cents"]),
            "remaining_refundable_cents": int(row["received_cents"])
            - int(row["refunded_cents"]),
            "note": row["note"],
            "created_at": row["created_at"],
            "refunds": refunds,
        }

    def get_payment(self, credential: str) -> dict:
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT * FROM payments WHERE credential = ?", (credential,)
            ).fetchone()
            if row is None:
                raise PayError(
                    "PAYMENT_NOT_FOUND",
                    f"payment credential {credential!r} is unknown to the payment end",
                    status=404,
                    details={"credential": credential},
                )
            return self._payment_view(row)

    # ----------------------------------------------------------- 故障脚本

    def set_fault(self, payload: dict) -> dict:
        credential = _id_value(payload.get("credential"), "credential")
        mode = payload.get("mode")
        if mode not in FAULT_MODES:
            raise PayError(
                "VALIDATION_ERROR",
                f"mode must be one of {FAULT_MODES}",
                details={"received": mode},
            )
        times = payload.get("times", 1)
        if isinstance(times, bool) or not isinstance(times, int) or not 1 <= times <= 100:
            raise PayError("VALIDATION_ERROR", "times must be an integer in 1..100")
        with self.db.lock:
            if not self.db.conn.execute(
                "SELECT 1 FROM payments WHERE credential = ?", (credential,)
            ).fetchone():
                raise PayError(
                    "PAYMENT_NOT_FOUND",
                    f"payment credential {credential!r} is unknown",
                    status=404,
                )
            remaining = 0 if mode == "none" else times
            self.db.conn.execute(
                """
                INSERT INTO fault_scripts (credential, mode, remaining, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(credential) DO UPDATE SET
                    mode = excluded.mode,
                    remaining = excluded.remaining,
                    updated_at = excluded.updated_at
                """,
                (credential, mode, remaining, now_iso()),
            )
            return {"credential": credential, "mode": mode, "remaining": remaining}

    def list_faults(self) -> dict:
        with self.db.lock:
            rows = self.db.conn.execute(
                "SELECT credential, mode, remaining, updated_at FROM fault_scripts "
                "ORDER BY credential"
            ).fetchall()
            return {"faults": [dict(r) for r in rows]}

    def _consume_fault(self, credential: str) -> str | None:
        """返回本次调用命中的故障模式（并消耗一次）；无故障返回 None。"""
        row = self.db.conn.execute(
            "SELECT mode, remaining FROM fault_scripts WHERE credential = ?",
            (credential,),
        ).fetchone()
        if row is None or row["mode"] == "none" or int(row["remaining"]) <= 0:
            return None
        mode = row["mode"]
        self.db.conn.execute(
            "UPDATE fault_scripts SET remaining = remaining - 1, updated_at = ? "
            "WHERE credential = ?",
            (now_iso(), credential),
        )
        return mode

    def _log_attempt(self, refund_id: str, credential: str, amount: int,
                     outcome: str, http_status: int | None, error_code: str | None,
                     detail: dict) -> None:
        self.db.conn.execute(
            """
            INSERT INTO refund_attempts
                (refund_id, credential, amount_cents, outcome, http_status,
                 error_code, detail_json, at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (refund_id, credential, amount, outcome, http_status, error_code,
             canonical_json(detail), now_iso()),
        )

    # ----------------------------------------------------------- 退款指令

    def refund(self, credential: str, payload: dict) -> tuple[dict, bool]:
        """处理一笔退款指令。

        返回 ``(响应体, drop_reply)``；``drop_reply=True`` 时调用方必须
        不发送任何 HTTP 响应直接挂断（退款已落账）。
        """
        refund_id = _refund_id_value(payload.get("refund_id"))
        amount = _positive_cents(payload.get("amount_cents"), "amount_cents")
        with self.db.lock:
            payment_row = self.db.conn.execute(
                "SELECT * FROM payments WHERE credential = ?", (credential,)
            ).fetchone()
            if payment_row is None:
                raise PayError(
                    "PAYMENT_NOT_FOUND",
                    f"payment credential {credential!r} is unknown to the payment end",
                    status=404,
                    details={"credential": credential},
                )

            # 同一稳定 refund_id 重送：取回原结果，绝不第二次动钱。
            existing = self.db.conn.execute(
                "SELECT * FROM refund_instructions WHERE refund_id = ?",
                (refund_id,),
            ).fetchone()
            if existing is not None:
                if existing["credential"] != credential \
                        or int(existing["amount_cents"]) != amount:
                    raise PayError(
                        "IDEMPOTENCY_CONFLICT",
                        "refund_id was already used with a different credential/amount",
                        status=409,
                        details={
                            "refund_id": refund_id,
                            "original_credential": existing["credential"],
                            "original_amount_cents": int(existing["amount_cents"]),
                        },
                    )
                view = self.get_payment(credential)
                record = {
                    "refund_id": existing["refund_id"],
                    "amount_cents": int(existing["amount_cents"]),
                    "status": existing["status"],
                    "created_at": existing["created_at"],
                    "settled_at": existing["settled_at"],
                }
                self._log_attempt(
                    refund_id, credential, amount, "replayed", 200, None,
                    {"note": "stable refund_id replay returned the stored result"},
                )
                return {"refund": record, "payment": view, "replayed": True}, False

            fault = self._consume_fault(credential)

            # 明确拒绝：不记账、不写 refund_instructions，稳定 refund_id 仍可重试。
            if fault == "reject":
                self._log_attempt(
                    refund_id, credential, amount, "rejected", 409,
                    "REFUND_DECLINED",
                    {"fault": "reject", "message": "simulated explicit payment refusal"},
                )
                raise PayError(
                    "REFUND_DECLINED",
                    "payment end explicitly refused this refund "
                    "(simulated rejection; the instruction can be retried)",
                    status=409,
                    details={
                        "refund_id": refund_id,
                        "credential": credential,
                        "amount_cents": amount,
                        "fault": "reject",
                    },
                )

            # 真实结算：累计实退不得超过实收（锁内检查 + 事务写入）。
            refunded = int(payment_row["refunded_cents"])
            received = int(payment_row["received_cents"])
            if refunded + amount > received:
                self._log_attempt(
                    refund_id, credential, amount, "rejected", 409,
                    "REFUND_EXCEEDS_RECEIVED",
                    {"refunded_cents": refunded, "received_cents": received},
                )
                raise PayError(
                    "REFUND_EXCEEDS_RECEIVED",
                    "cumulative confirmed refunds would exceed the received amount",
                    status=409,
                    details={
                        "credential": credential,
                        "received_cents": received,
                        "refunded_cents": refunded,
                        "requested_cents": amount,
                    },
                )

            settled_at = now_iso()
            try:
                self.db.conn.execute("BEGIN IMMEDIATE")
                self.db.conn.execute(
                    """
                    INSERT INTO refund_instructions
                        (refund_id, credential, amount_cents, status,
                         created_at, settled_at)
                    VALUES (?, ?, ?, 'succeeded', ?, ?)
                    """,
                    (refund_id, credential, amount, settled_at, settled_at),
                )
                self.db.conn.execute(
                    "UPDATE payments SET refunded_cents = refunded_cents + ? "
                    "WHERE credential = ?",
                    (amount, credential),
                )
                self.db.conn.execute("COMMIT")
            except BaseException:
                try:
                    self.db.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

            self._log_attempt(
                refund_id, credential, amount,
                "succeeded_drop_reply" if fault == "drop_reply" else "succeeded",
                None if fault == "drop_reply" else 200, None,
                {"fault": fault} if fault else {},
            )
            view = self.get_payment(credential)
            record = {
                "refund_id": refund_id,
                "amount_cents": amount,
                "status": "succeeded",
                "created_at": settled_at,
                "settled_at": settled_at,
            }
            body = {"refund": record, "payment": view, "replayed": False}
            # drop_reply：钱已落账，回复将在 HTTP 层被丢弃（直接挂断）。
            return body, fault == "drop_reply"


class PaymentHandler(BaseHTTPRequestHandler):
    core: PaymentCore | None = None
    server_version = "IceRinkPayment/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write(f"[payment] {self.address_string()} - {fmt % args}\n")

    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_pay_error(self, err: PayError) -> None:
        self.send_json(
            err.status,
            {"error": {"code": err.code, "message": err.message, "details": err.details}},
        )

    def drop_reply_without_response(self) -> None:
        """已退款但回复丢失：不写任何响应字节，直接断开 TCP。"""
        try:
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

    def read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise PayError("VALIDATION_ERROR", "invalid Content-Length header")
        if length < 0 or length > MAX_BODY_BYTES:
            raise PayError("PAYLOAD_TOO_LARGE", "request body too large", status=413)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PayError("INVALID_JSON", f"request body is not valid JSON: {exc}")
        if not isinstance(value, dict):
            raise PayError("VALIDATION_ERROR", "JSON request body must be an object")
        return value

    def do_GET(self) -> None:  # noqa: N802
        try:
            assert self.core is not None
            path = urlparse(self.path).path.rstrip("/") or "/"
            parts = [p for p in path.split("/") if p]
            if path == "/healthz":
                self.send_json(200, {"ok": True, "service": "ice-rink-payment"})
                return
            if parts == ["payments"]:
                self.send_json(200, self.core.list_payments())
            elif len(parts) == 2 and parts[0] == "payments":
                self.send_json(200, self.core.get_payment(parts[1]))
            elif parts == ["admin", "faults"]:
                self.send_json(200, self.core.list_faults())
            else:
                raise PayError("NOT_FOUND", f"unknown GET path {path!r}", status=404)
        except PayError as exc:
            self.send_pay_error(exc)
        except Exception:  # pragma: no cover - defensive boundary
            traceback.print_exc()
            self.send_json(500, {"error": {"code": "INTERNAL_ERROR",
                                           "message": "internal payment error"}})

    def do_POST(self) -> None:  # noqa: N802
        try:
            assert self.core is not None
            path = urlparse(self.path).path.rstrip("/") or "/"
            parts = [p for p in path.split("/") if p]
            body = self.read_body()
            if parts == ["admin", "payments"]:
                self.send_json(201, self.core.create_payment(body))
            elif parts == ["admin", "faults"]:
                self.send_json(200, self.core.set_fault(body))
            elif len(parts) == 3 and parts[0] == "payments" and parts[2] == "refunds":
                response, drop = self.core.refund(parts[1], body)
                if drop:
                    # 模拟“退款成功但回复丢失”：钱已持久化，响应不发出。
                    self.drop_reply_without_response()
                    return
                self.send_json(200, response)
            else:
                raise PayError("NOT_FOUND", f"unknown POST path {path!r}", status=404)
        except PayError as exc:
            self.send_pay_error(exc)
        except Exception:  # pragma: no cover - defensive boundary
            traceback.print_exc()
            self.send_json(500, {"error": {"code": "INTERNAL_ERROR",
                                           "message": "internal payment error"}})


def main() -> int:
    parser = argparse.ArgumentParser(description="Independent simulated payment end")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    default_db = PROJECT_DIR / "data" / "payment.db"
    parser.add_argument("--db", default=str(default_db),
                        help="payment SQLite file (default: <project>/data/payment.db)")
    args = parser.parse_args()

    core = PaymentCore(args.db)
    PaymentHandler.core = core
    httpd = ThreadingHTTPServer((args.host, args.port), PaymentHandler)
    httpd.daemon_threads = True
    print(
        f"Payment simulator listening on http://{args.host}:{args.port} "
        f"(db={args.db}; independent persistent payment end)",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down", flush=True)
    finally:
        httpd.server_close()
        core.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
