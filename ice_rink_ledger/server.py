#!/usr/bin/env python3
"""Local JSON HTTP backend for the community ice-rink maintenance ledger.

Standard library only. Example:
    python3 server.py --host 127.0.0.1 --port 8080 \
        --db /workspace/ice_rink_ledger/data/ledger.db
"""

from __future__ import annotations

import json
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

# ``python -I`` implies -P and does not put this script's directory on sys.path.
PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from service import LedgerService  # noqa: E402
from rental import RentalService  # noqa: E402
from gate_ledger import GateLedgerService  # noqa: E402
from refund import RefundService, PaymentHttpClient  # noqa: E402
from storage import Database  # noqa: E402
from solver import LedgerError  # noqa: E402

MAX_BODY_BYTES = 1_000_000


class IceLedgerHandler(BaseHTTPRequestHandler):
    service: LedgerService | None = None
    rental_service: RentalService | None = None
    gate_service: GateLedgerService | None = None
    refund_service: RefundService | None = None

    server_version = "IceRinkLedger/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write(f"[ice-ledger] {self.address_string()} - {fmt % args}\n")

    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Request-Id, Idempotency-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def send_error_payload(self, error: LedgerError) -> None:
        self.send_json(
            error.status,
            {
                "error": {
                    "code": error.code,
                    "message": error.message,
                    "details": error.details,
                }
            },
        )

    def read_json_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise LedgerError("VALIDATION_ERROR", "invalid Content-Length header", status=400)
        if length < 0:
            raise LedgerError("VALIDATION_ERROR", "invalid Content-Length header", status=400)
        if length > MAX_BODY_BYTES:
            raise LedgerError(
                "PAYLOAD_TOO_LARGE", f"request body exceeds {MAX_BODY_BYTES} bytes", status=413
            )
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LedgerError("INVALID_JSON", f"request body is not valid JSON: {exc}", status=400)
        if not isinstance(value, dict):
            raise LedgerError("VALIDATION_ERROR", "JSON request body must be an object", status=400)
        return value

    def request_id_from(self, body: dict) -> str:
        request_id = body.get("request_id")
        if not request_id:
            request_id = self.headers.get("X-Request-Id") or self.headers.get("Idempotency-Key")
        if not isinstance(request_id, str) or not request_id.strip():
            raise LedgerError(
                "REQUEST_ID_REQUIRED",
                "every mutating request must include a unique request_id (JSON field or "
                "X-Request-Id header)",
                status=400,
            )
        request_id = request_id.strip()
        if len(request_id) > 128:
            raise LedgerError("VALIDATION_ERROR", "request_id must be at most 128 characters", status=400)
        body["request_id"] = request_id
        return request_id

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Request-Id, Idempotency-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        try:
            assert self.service is not None
            path = urlparse(self.path).path.rstrip("/") or "/"
            parts = [part for part in path.split("/") if part]

            if path == "/healthz":
                self.send_json(200, {"ok": True, "service": "ice-rink-ledger"})
                return

            if parts == ["api", "cycles"]:
                result = self.service.list_cycles()
            elif len(parts) == 3 and parts[0] == "api" and parts[1] == "cycles":
                result = self.service.get_cycle(parts[2])
            elif len(parts) == 4 and parts[0] == "api" and parts[1] == "cycles" and parts[3] == "thickness":
                result = self.service.thickness(parts[2])
            elif len(parts) == 4 and parts[0] == "api" and parts[1] == "cycles" and parts[3] == "sessions":
                result = self.service.list_sessions(parts[2])
            elif len(parts) == 3 and parts[0] == "api" and parts[1] == "sessions":
                result = self.service.get_session(parts[2])
            elif len(parts) == 3 and parts[0] == "api" and parts[1] == "requests":
                result = self.service.get_idempotent_request(parts[2])

            # -------------------------------------------- gate handover ledger
            elif (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "sessions"
                and parts[3] == "gate-ledger"
            ):
                assert self.gate_service is not None
                result = self.gate_service.gate_status(parts[2])
            elif (
                len(parts) == 6
                and parts[0] == "api"
                and parts[1] == "sessions"
                and parts[3] == "gates"
                and parts[5] == "allocation"
            ):
                assert self.gate_service is not None
                result = self.gate_service.get_allocation(parts[2], parts[4])

            # ------------------------------------------------ rental ledger
            elif parts == ["api", "rental", "ledger"]:
                assert self.rental_service is not None
                result = self.rental_service.ledger()
            elif parts == ["api", "rental", "shoes"]:
                assert self.rental_service is not None
                result = self.rental_service.list_shoes()
            elif parts == ["api", "rental", "orders"]:
                assert self.rental_service is not None
                result = self.rental_service.list_orders()
            elif (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "rental"
                and parts[2] == "orders"
            ):
                assert self.rental_service is not None
                result = self.rental_service.get_order(parts[3])

            # ------------------------------------------------ ticket refund ledger
            elif parts == ["api", "refund", "ledger"]:
                assert self.refund_service is not None
                result = self.refund_service.ledger()
            elif (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "refund"
                and parts[2] == "orders"
            ):
                assert self.refund_service is not None
                result = self.refund_service.get_order(parts[3])
            elif (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "refund"
                and parts[2] == "tickets"
            ):
                assert self.refund_service is not None
                session_id = None
                query = urlparse(self.path).query
                for item in query.split("&"):
                    if item.startswith("session_id="):
                        session_id = item.split("=", 1)[1] or None
                result = self.refund_service.get_ticket(parts[3], session_id=session_id)
            elif (
                len(parts) == 6
                and parts[0] == "api"
                and parts[1] == "refund"
                and parts[2] == "sessions"
                and parts[4] == "tickets"
            ):
                assert self.refund_service is not None
                result = self.refund_service.get_ticket(parts[5], session_id=parts[3])
            elif (
                len(parts) == 6
                and parts[0] == "api"
                and parts[1] == "refund"
                and parts[2] == "orders"
                and parts[4] == "tickets"
            ):
                assert self.refund_service is not None
                result = self.refund_service.get_ticket(parts[5], order_id=parts[3])
            elif (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "refund"
                and parts[2] == "payments"
            ):
                assert self.refund_service is not None
                result = self.refund_service.get_payment_live(parts[3])
            else:
                raise LedgerError("NOT_FOUND", f"unknown GET path {path!r}", status=404)

            self.send_json(result.status, result.body)
        except LedgerError as exc:
            self.send_error_payload(exc)
        except Exception:  # pragma: no cover - defensive server boundary
            traceback.print_exc()
            self.send_json(
                500,
                {"error": {"code": "INTERNAL_ERROR", "message": "internal server error"}},
            )

    def do_POST(self) -> None:  # noqa: N802
        try:
            assert self.service is not None
            path = urlparse(self.path).path.rstrip("/") or "/"
            parts = [part for part in path.split("/") if part]
            body = self.read_json_body()
            request_id = self.request_id_from(body)

            if parts == ["api", "cycles"]:
                result = self.service.create_cycle(request_id, body)
            elif (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "cycles"
                and parts[3] == "passes"
            ):
                result = self.service.register_pass(parts[2], request_id, body)
            elif (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "cycles"
                and parts[3] == "readings"
            ):
                result = self.service.submit_reading(parts[2], request_id, body)
            elif (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "cycles"
                and parts[3] == "sessions"
            ):
                result = self.service.open_session(parts[2], request_id, body)
            elif (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "sessions"
                and parts[3] == "clear"
            ):
                result = self.service.clear_session(parts[2], request_id, body)

            # -------------------------------------------- gate handover ledger
            elif (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "sessions"
                and parts[3] == "gate-grants"
            ):
                assert self.gate_service is not None
                result = self.gate_service.grant_quota(parts[2], request_id, body)
            elif (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "sessions"
                and parts[3] == "gate-records"
            ):
                assert self.gate_service is not None
                result = self.gate_service.upload_records(parts[2], request_id, body)

            # ------------------------------------------------ rental ledger
            elif parts == ["api", "rental", "shoes"]:
                assert self.rental_service is not None
                result = self.rental_service.add_shoes(request_id, body)
            elif parts == ["api", "rental", "clock", "advance"]:
                assert self.rental_service is not None
                result = self.rental_service.advance_clock(request_id, body)
            elif parts == ["api", "rental", "orders"]:
                assert self.rental_service is not None
                result = self.rental_service.create_order(request_id, body)
            elif (
                len(parts) == 5
                and parts[0] == "api"
                and parts[1] == "rental"
                and parts[2] == "shoes"
                and parts[4] in ("disable", "restore", "return")
            ):
                assert self.rental_service is not None
                shoe_id = parts[3]
                if parts[4] == "disable":
                    result = self.rental_service.disable_shoe(shoe_id, request_id, body)
                elif parts[4] == "restore":
                    result = self.rental_service.restore_shoe(shoe_id, request_id, body)
                else:
                    result = self.rental_service.return_shoe(shoe_id, request_id, body)
            elif (
                len(parts) == 5
                and parts[0] == "api"
                and parts[1] == "rental"
                and parts[2] == "orders"
                and parts[4] in ("cancel", "pickup")
            ):
                assert self.rental_service is not None
                order_id = parts[3]
                if parts[4] == "cancel":
                    result = self.rental_service.cancel_order(order_id, request_id, body)
                else:
                    result = self.rental_service.pickup_order(order_id, request_id, body)

            # ------------------------------------------------ ticket refund ledger
            elif parts == ["api", "refund", "orders"]:
                assert self.refund_service is not None
                result = self.refund_service.register_order(request_id, body)
            elif parts == ["api", "refund", "reconcile"]:
                assert self.refund_service is not None
                result = self.refund_service.reconcile(request_id, body)
            elif (
                len(parts) == 7
                and parts[0] == "api"
                and parts[1] == "refund"
                and parts[2] == "orders"
                and parts[4] == "tickets"
                and parts[6] == "refund"
            ):
                assert self.refund_service is not None
                result = self.refund_service.refund_ticket(
                    parts[3], parts[5], request_id, body
                )
            else:
                raise LedgerError("NOT_FOUND", f"unknown POST path {path!r}", status=404)

            response_body = dict(result.body)
            if result.replayed:
                response_body["replayed"] = True
            self.send_json(result.status, response_body)
        except LedgerError as exc:
            self.send_error_payload(exc)
        except Exception:  # pragma: no cover - defensive server boundary
            traceback.print_exc()
            self.send_json(
                500,
                {"error": {"code": "INTERNAL_ERROR", "message": "internal server error"}},
            )


def main() -> int:
    import argparse

    default_db = Path(__file__).resolve().parent / "data" / "ledger.db"
    parser = argparse.ArgumentParser(description="Ice-rink maintenance ledger HTTP backend")
    parser.add_argument("--host", default="127.0.0.1", help="bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="bind port (default: 8080)")
    parser.add_argument(
        "--db",
        default=str(default_db),
        help="SQLite database path (default: <project>/data/ledger.db)",
    )
    parser.add_argument(
        "--payment-url",
        default="http://127.0.0.1:8090",
        help="base URL of the independent simulated payment process "
        "(payment.py; default: http://127.0.0.1:8090)",
    )
    args = parser.parse_args()

    db = Database(args.db)
    service = LedgerService(args.db, db=db)
    rental_service = RentalService(db)
    gate_service = GateLedgerService(db)
    refund_service = RefundService(
        db, PaymentHttpClient(args.payment_url, timeout=6.0)
    )
    IceLedgerHandler.service = service
    IceLedgerHandler.rental_service = rental_service
    IceLedgerHandler.gate_service = gate_service
    IceLedgerHandler.refund_service = refund_service
    httpd = ThreadingHTTPServer((args.host, args.port), IceLedgerHandler)
    httpd.daemon_threads = True

    print(
        f"Ice-rink ledger listening on http://{args.host}:{args.port} "
        f"(db={args.db}; maintenance + skate rental + gate handover + "
        f"ticket refund ledgers enabled; payment end={args.payment_url})",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down", flush=True)
    finally:
        httpd.server_close()
        service.close()
        rental_service.close()
        gate_service.close()
        refund_service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
