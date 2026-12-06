#!/usr/bin/env python3
"""可信门岗进程（本地模拟）：独立持久存储，断网可办理，恢复后分批回传。

每个门岗是一个独立进程，使用自己的 SQLite 文件（与其他门岗和中心互不相
干）。门岗只在 ``sync``（拉取额度）与 ``upload``（回传记录）时访问中心；
放行、离场登记、停用封存全部本地完成，断网时照常办理：

- 放行：只用已经收到并持久化的额度与票号；先持久登记进场记录才算放行成
  功，然后出具指向该次进场的凭条（receipt_id = 进场记录编号）。
- 离场：持凭条可在任意门岗离场（含非进场门岗），断网时同样先持久登记。
  门岗本地登记离场不会自行增加进场额度（额度只能来自中心下发）。
- 停用封存：本地停止本场进场并封存进场记录（数量 + 哈希），之后仍可登
  记离场；封存单随回传送达中心作为停用确认。
- 重启：已消耗/已封存的额度持久化，重启后不能重新使用。

用法：
    python3 -I gate.py --gate-id A --port 8101 \
        --db data/gate-A.db --center http://127.0.0.1:8080
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import threading
import traceback
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from storage import canonical_json, now_iso  # noqa: E402

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
MAX_BODY_BYTES = 1_000_000


class GateError(Exception):
    """门岗侧预期内的业务/网络错误；status 为返回给操作台的 HTTP 状态码。"""

    def __init__(self, code: str, message: str, *, status: int = 400,
                 details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


class GateDB:
    """门岗自有持久存储：单连接 + 进程内锁；文件即状态，重启后继续。"""

    def __init__(self, path: str) -> None:
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=15.0, isolation_level=None,
                                    check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA busy_timeout = 15000")
        self.lock = threading.RLock()
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS gate_alloc (
                session_id TEXT PRIMARY KEY,
                quota_total INTEGER NOT NULL,
                tickets_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gate_entries (
                record_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                ticket_no TEXT NOT NULL,
                receipt_id TEXT NOT NULL,
                ts TEXT NOT NULL,
                uploaded INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS gate_exits (
                record_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                receipt_id TEXT NOT NULL,
                ts TEXT NOT NULL,
                uploaded INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS gate_seals (
                session_id TEXT PRIMARY KEY,
                seal_id TEXT NOT NULL,
                entry_count INTEGER NOT NULL,
                ids_hash TEXT NOT NULL,
                ts TEXT NOT NULL,
                acked INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS gate_requests (
                request_id TEXT PRIMARY KEY,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                status_code INTEGER NOT NULL,
                response_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )


def _id_value(value, field: str) -> str:
    if not isinstance(value, str) or not ID_RE.match(value):
        raise GateError(
            "VALIDATION_ERROR",
            f"{field} must be 1-64 characters from letters, digits, '_', '.', ':', '-'",
            details={"field": field, "received": value},
        )
    return value


class GateService:
    def __init__(self, gate_id: str, db_path: str, center_url: str) -> None:
        self.gate_id = gate_id
        self.db = GateDB(db_path)
        self.center = center_url.rstrip("/")

    # ------------------------------------------------------------- 中心通信

    def _center_call(self, method: str, path: str, payload: dict | None = None):
        data = canonical_json(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            self.center + path, data=data, method=method,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                raw = response.read().decode("utf-8")
                return response.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}
        except Exception as exc:  # 断网/代理断开/中心不可达
            raise GateError(
                "CENTER_UNREACHABLE",
                f"center is unreachable from gate {self.gate_id}: {exc}",
                status=502,
            ) from exc

    # ------------------------------------------------------------- 本地状态

    def _alloc(self, session_id: str) -> dict | None:
        row = self.db.conn.execute(
            "SELECT * FROM gate_alloc WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            return None
        return {
            "quota_total": int(row["quota_total"]),
            "tickets": json.loads(row["tickets_json"]),
            "updated_at": row["updated_at"],
        }

    def _seal(self, session_id: str) -> sqlite3.Row | None:
        return self.db.conn.execute(
            "SELECT * FROM gate_seals WHERE session_id = ?", (session_id,)
        ).fetchone()

    def _consumed(self, session_id: str) -> int:
        return int(
            self.db.conn.execute(
                "SELECT COUNT(*) AS n FROM gate_entries WHERE session_id = ?",
                (session_id,),
            ).fetchone()["n"]
        )

    # ------------------------------------------------------------- 幂等

    def _idempotent(self, request_id: str, method: str, path: str,
                    payload: dict, fn):
        payload_hash = hashlib.sha256(
            canonical_json(payload).encode("utf-8")
        ).hexdigest()
        row = self.db.conn.execute(
            "SELECT * FROM gate_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is not None:
            if (
                row["payload_hash"] != payload_hash
                or row["method"] != method
                or row["path"] != path
            ):
                raise GateError(
                    "IDEMPOTENCY_CONFLICT",
                    "request_id was already used with a different request content",
                    status=409,
                    details={"request_id": request_id},
                )
            return int(row["status_code"]), json.loads(row["response_json"]), True
        status, body = fn()
        if 200 <= status < 300:
            self.db.conn.execute(
                """
                INSERT INTO gate_requests
                    (request_id, method, path, payload_hash, status_code,
                     response_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (request_id, method, path, payload_hash, status,
                 canonical_json(body), now_iso()),
            )
        return status, body, False

    # ------------------------------------------------------------- 用例

    def sync(self, session_id: str):
        """从中心拉取本场额度与可验票号并持久化（断网前必须先拉到本地）。"""
        with self.db.lock:
            status, obj = self._center_call(
                "GET", f"/api/sessions/{session_id}/gates/{self.gate_id}/allocation"
            )
            if status != 200:
                error = obj.get("error", {}) if isinstance(obj, dict) else {}
                raise GateError(
                    error.get("code", "CENTER_ERROR"),
                    error.get("message", f"center returned {status}"),
                    status=status,
                    details=error.get("details") or {},
                )
            self.db.conn.execute(
                """
                INSERT INTO gate_alloc (session_id, quota_total, tickets_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    quota_total = excluded.quota_total,
                    tickets_json = excluded.tickets_json,
                    updated_at = excluded.updated_at
                """,
                (session_id, int(obj["quota_total"]),
                 canonical_json(obj["tickets"]), now_iso()),
            )
            return 200, {
                "synced": True,
                "session_id": session_id,
                "gate_id": self.gate_id,
                "quota_total": obj["quota_total"],
                "tickets": obj["tickets"],
                "session_status": obj["session_status"],
            }

    def admit(self, session_id: str, request_id: str, payload: dict):
        """验票放行：先持久登记进场记录，再出具指向该次进场的凭条。"""
        path = f"/sessions/{session_id}/admit"

        def do():
            alloc = self._alloc(session_id)
            if alloc is None:
                raise GateError(
                    "NO_ALLOCATION",
                    "this gate has not received any quota for the session",
                    status=409,
                )
            if self._seal(session_id) is not None:
                raise GateError(
                    "SEALED",
                    "entry for this session was deactivated and sealed at this gate",
                    status=409,
                )
            ticket_no = _id_value(payload.get("ticket_no"), "ticket_no")
            if ticket_no not in alloc["tickets"]:
                raise GateError(
                    "TICKET_NOT_ASSIGNED",
                    f"ticket {ticket_no!r} is not assigned to gate {self.gate_id!r} "
                    "in this session",
                    status=409,
                )
            if self.db.conn.execute(
                "SELECT 1 FROM gate_entries WHERE session_id = ? AND ticket_no = ?",
                (session_id, ticket_no),
            ).fetchone():
                raise GateError(
                    "TICKET_ALREADY_ENTERED",
                    f"ticket {ticket_no!r} already entered in this session",
                    status=409,
                )
            consumed = self._consumed(session_id)
            if consumed >= alloc["quota_total"]:
                raise GateError(
                    "QUOTA_EXHAUSTED",
                    "the quota this gate received for the session is used up; "
                    "offline admission is impossible beyond it",
                    status=409,
                    details={"quota_total": alloc["quota_total"]},
                )
            record_id = uuid.uuid4().hex
            ts = now_iso()
            # 先持久登记，才算放行成功
            self.db.conn.execute(
                """
                INSERT INTO gate_entries
                    (record_id, session_id, ticket_no, receipt_id, ts, uploaded)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (record_id, session_id, ticket_no, record_id, ts),
            )
            receipt = {
                "receipt_id": record_id,
                "session_id": session_id,
                "ticket_no": ticket_no,
                "gate_id": self.gate_id,
                "entered_at": ts,
            }
            return 201, {
                "admitted": True,
                "receipt": receipt,
                "quota_used": consumed + 1,
                "quota_total": alloc["quota_total"],
            }

        with self.db.lock:
            return self._idempotent(request_id, "POST", path, payload, do)

    def register_exit(self, session_id: str, request_id: str, payload: dict):
        """凭条离场（可在非进场门岗、断网时办理）：先持久登记离场记录。

        门岗本地登记离场不会自行增加进场额度；额度只能由中心下发后 sync。
        """
        path = f"/sessions/{session_id}/exit"

        def do():
            receipt_id = _id_value(payload.get("receipt_id"), "receipt_id")
            if self.db.conn.execute(
                "SELECT 1 FROM gate_exits WHERE session_id = ? AND receipt_id = ?",
                (session_id, receipt_id),
            ).fetchone():
                raise GateError(
                    "ALREADY_EXITED",
                    f"receipt {receipt_id!r} already exited at this gate",
                    status=409,
                )
            record_id = uuid.uuid4().hex
            ts = now_iso()
            self.db.conn.execute(
                """
                INSERT INTO gate_exits
                    (record_id, session_id, receipt_id, ts, uploaded)
                VALUES (?, ?, ?, ?, 0)
                """,
                (record_id, session_id, receipt_id, ts),
            )
            return 201, {
                "exited": True,
                "exit_record": {
                    "record_id": record_id,
                    "receipt_id": receipt_id,
                    "session_id": session_id,
                    "gate_id": self.gate_id,
                    "exited_at": ts,
                },
            }

        with self.db.lock:
            return self._idempotent(request_id, "POST", path, payload, do)

    def seal(self, session_id: str, request_id: str, payload: dict):
        """本地停止本场进场并封存进场记录；之后仍可登记离场。"""
        path = f"/sessions/{session_id}/seal"

        def do():
            existing = self._seal(session_id)
            if existing is not None:
                return 200, {
                    "sealed": True,
                    "note": "entry for this session was already sealed",
                    "seal": {
                        "seal_id": existing["seal_id"],
                        "session_id": session_id,
                        "gate_id": self.gate_id,
                        "entry_count": int(existing["entry_count"]),
                        "ids_hash": existing["ids_hash"],
                        "sealed_at": existing["ts"],
                    },
                }
            ids = sorted(
                row["record_id"]
                for row in self.db.conn.execute(
                    "SELECT record_id FROM gate_entries WHERE session_id = ?",
                    (session_id,),
                ).fetchall()
            )
            ids_hash = hashlib.sha256(",".join(ids).encode("utf-8")).hexdigest()
            seal = {
                "seal_id": f"SEAL-{uuid.uuid4().hex[:12]}",
                "session_id": session_id,
                "gate_id": self.gate_id,
                "entry_count": len(ids),
                "ids_hash": ids_hash,
                "sealed_at": now_iso(),
            }
            self.db.conn.execute(
                """
                INSERT INTO gate_seals
                    (session_id, seal_id, entry_count, ids_hash, ts, acked)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (session_id, seal["seal_id"], len(ids), ids_hash, seal["sealed_at"]),
            )
            return 201, {"sealed": True, "seal": seal}

        with self.db.lock:
            return self._idempotent(request_id, "POST", path, payload, do)

    def upload(self, session_id: str, payload: dict):
        """分批回传未上传的进场/离场记录与停用确认（封存单）。"""
        batch_size = payload.get("batch_size", 50)
        if not isinstance(batch_size, int) or isinstance(batch_size, bool) \
                or not 1 <= batch_size <= 500:
            raise GateError(
                "VALIDATION_ERROR", "batch_size must be an integer in 1..500"
            )
        seal_only = bool(payload.get("seal_only"))
        with self.db.lock:
            entries = [] if seal_only else self.db.conn.execute(
                "SELECT * FROM gate_entries WHERE session_id = ? AND uploaded = 0 "
                "ORDER BY ts, rowid LIMIT ?",
                (session_id, batch_size),
            ).fetchall()
            exits = [] if seal_only else self.db.conn.execute(
                "SELECT * FROM gate_exits WHERE session_id = ? AND uploaded = 0 "
                "ORDER BY ts, rowid LIMIT ?",
                (session_id, batch_size),
            ).fetchall()
            seal_row = self._seal(session_id)
            seal = None
            if seal_row is not None and not seal_row["acked"]:
                seal = {
                    "seal_id": seal_row["seal_id"],
                    "session_id": session_id,
                    "gate_id": self.gate_id,
                    "entry_count": int(seal_row["entry_count"]),
                    "ids_hash": seal_row["ids_hash"],
                    "sealed_at": seal_row["ts"],
                }
            if not entries and not exits and seal is None:
                return 200, {"uploaded": "nothing_pending"}

            body = {
                "request_id": f"up-{uuid.uuid4().hex}",
                "gate_id": self.gate_id,
                "entries": [
                    {
                        "record_id": row["record_id"],
                        "session_id": session_id,
                        "gate_id": self.gate_id,
                        "ticket_no": row["ticket_no"],
                        "receipt_id": row["receipt_id"],
                        "ts": row["ts"],
                    }
                    for row in entries
                ],
                "exits": [
                    {
                        "record_id": row["record_id"],
                        "session_id": session_id,
                        "gate_id": self.gate_id,
                        "receipt_id": row["receipt_id"],
                        "ts": row["ts"],
                    }
                    for row in exits
                ],
                "seal": seal,
            }
            status, obj = self._center_call(
                "POST", f"/api/sessions/{session_id}/gate-records", body
            )
            if status != 200:
                error = obj.get("error", {}) if isinstance(obj, dict) else {}
                raise GateError(
                    error.get("code", "CENTER_ERROR"),
                    error.get("message", f"center returned {status}"),
                    status=status,
                    details=error.get("details") or {},
                )
            results = obj.get("results", {})
            marked = {"entries": [], "exits": [], "seal_acked": False}
            for record_id, outcome in (results.get("entries") or {}).items():
                if outcome.startswith("accepted") or outcome == "duplicate":
                    self.db.conn.execute(
                        "UPDATE gate_entries SET uploaded = 1 WHERE record_id = ?",
                        (record_id,),
                    )
                    marked["entries"].append(record_id)
            for record_id, outcome in (results.get("exits") or {}).items():
                if outcome.startswith("accepted") or outcome == "duplicate":
                    self.db.conn.execute(
                        "UPDATE gate_exits SET uploaded = 1 WHERE record_id = ?",
                        (record_id,),
                    )
                    marked["exits"].append(record_id)
            if seal is not None and results.get("seal") in (
                "accepted_reclaimed",
                "accepted_pending_records",
                "duplicate",
            ):
                self.db.conn.execute(
                    "UPDATE gate_seals SET acked = 1 WHERE session_id = ?",
                    (session_id,),
                )
                marked["seal_acked"] = True
            return 200, {"center_response": obj, "marked": marked}

    def view(self, session_id: str):
        with self.db.lock:
            alloc = self._alloc(session_id)
            seal = self._seal(session_id)
            entries = self.db.conn.execute(
                "SELECT * FROM gate_entries WHERE session_id = ? ORDER BY ts, rowid",
                (session_id,),
            ).fetchall()
            exits = self.db.conn.execute(
                "SELECT * FROM gate_exits WHERE session_id = ? ORDER BY ts, rowid",
                (session_id,),
            ).fetchall()
            consumed = len(entries)
            quota_total = alloc["quota_total"] if alloc else 0
            return 200, {
                "gate_id": self.gate_id,
                "session_id": session_id,
                "quota_total": quota_total,
                "tickets": alloc["tickets"] if alloc else [],
                "consumed": consumed,
                "remaining": quota_total - consumed,
                "sealed": seal is not None,
                "seal_acked": bool(seal and seal["acked"]),
                "entries": [dict(row) for row in entries],
                "exits": [dict(row) for row in exits],
                "pending_upload": {
                    "entries": sum(1 for row in entries if not row["uploaded"]),
                    "exits": sum(1 for row in exits if not row["uploaded"]),
                    "seal": bool(seal and not seal["acked"]),
                },
            }

    def list_sessions(self):
        with self.db.lock:
            ids = {
                row["session_id"]
                for row in self.db.conn.execute(
                    "SELECT session_id FROM gate_alloc "
                    "UNION SELECT session_id FROM gate_entries "
                    "UNION SELECT session_id FROM gate_exits "
                    "UNION SELECT session_id FROM gate_seals"
                ).fetchall()
            }
            return 200, {"gate_id": self.gate_id, "sessions": sorted(ids)}


class GateHandler(BaseHTTPRequestHandler):
    service: GateService | None = None
    server_version = "IceRinkGate/1.0"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"[gate] {self.address_string()} - {fmt % args}\n")

    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_gate_error(self, error: GateError) -> None:
        self.send_json(
            error.status,
            {"error": {"code": error.code, "message": error.message,
                       "details": error.details}},
        )

    def read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise GateError("VALIDATION_ERROR", "invalid Content-Length header")
        if length < 0 or length > MAX_BODY_BYTES:
            raise GateError("PAYLOAD_TOO_LARGE", "request body too large", status=413)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GateError("INVALID_JSON", f"request body is not valid JSON: {exc}")
        if not isinstance(value, dict):
            raise GateError("VALIDATION_ERROR", "JSON request body must be an object")
        return value

    def request_id_from(self, body: dict) -> str:
        request_id = body.get("request_id") or self.headers.get("X-Request-Id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise GateError(
                "REQUEST_ID_REQUIRED",
                "admit/exit/seal require a unique request_id "
                "(JSON field or X-Request-Id header)",
            )
        request_id = request_id.strip()
        if len(request_id) > 128:
            raise GateError("VALIDATION_ERROR", "request_id must be at most 128 chars")
        body["request_id"] = request_id
        return request_id

    def do_GET(self) -> None:  # noqa: N802
        try:
            assert self.service is not None
            path = urlparse(self.path).path.rstrip("/") or "/"
            parts = [part for part in path.split("/") if part]
            if path == "/healthz":
                self.send_json(200, {"ok": True, "service": "ice-rink-gate",
                                     "gate_id": self.service.gate_id})
                return
            if parts == ["sessions"]:
                status, body = self.service.list_sessions()
            elif len(parts) == 3 and parts[0] == "sessions" and parts[2] == "view":
                status, body = self.service.view(parts[1])
            else:
                raise GateError("NOT_FOUND", f"unknown GET path {path!r}", status=404)
            self.send_json(status, body)
        except GateError as exc:
            self.send_gate_error(exc)
        except Exception:  # pragma: no cover
            traceback.print_exc()
            self.send_json(500, {"error": {"code": "INTERNAL_ERROR",
                                           "message": "internal gate error"}})

    def do_POST(self) -> None:  # noqa: N802
        try:
            assert self.service is not None
            path = urlparse(self.path).path.rstrip("/") or "/"
            parts = [part for part in path.split("/") if part]
            body = self.read_body()

            if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "sync":
                status, result = self.service.sync(parts[1])
                replayed = False
            elif len(parts) == 3 and parts[0] == "sessions" and parts[2] == "upload":
                status, result = self.service.upload(parts[1], body)
                replayed = False
            elif len(parts) == 3 and parts[0] == "sessions" and parts[2] in (
                "admit", "exit", "seal",
            ):
                request_id = self.request_id_from(body)
                if parts[2] == "admit":
                    status, result, replayed = self.service.admit(
                        parts[1], request_id, body)
                elif parts[2] == "exit":
                    status, result, replayed = self.service.register_exit(
                        parts[1], request_id, body)
                else:
                    status, result, replayed = self.service.seal(
                        parts[1], request_id, body)
            else:
                raise GateError("NOT_FOUND", f"unknown POST path {path!r}",
                                status=404)
            if replayed:
                result = dict(result)
                result["replayed"] = True
            self.send_json(status, result)
        except GateError as exc:
            self.send_gate_error(exc)
        except Exception:  # pragma: no cover
            traceback.print_exc()
            self.send_json(500, {"error": {"code": "INTERNAL_ERROR",
                                           "message": "internal gate error"}})


def main() -> int:
    parser = argparse.ArgumentParser(description="Ice-rink trusted gate process")
    parser.add_argument("--gate-id", required=True, help="gate id, e.g. A")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True, help="gate's own SQLite file")
    parser.add_argument("--center", required=True,
                        help="center base URL (may point at a togglable proxy)")
    args = parser.parse_args()

    service = GateService(args.gate_id, args.db, args.center)
    GateHandler.service = service
    httpd = ThreadingHTTPServer((args.host, args.port), GateHandler)
    httpd.daemon_threads = True
    print(
        f"Gate {args.gate_id} listening on http://{args.host}:{args.port} "
        f"(db={args.db}; center={args.center})",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down", flush=True)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
