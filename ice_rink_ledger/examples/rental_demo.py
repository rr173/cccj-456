#!/usr/bin/env python3
"""Reproducible end-to-end HTTP demonstration for the skate-rental ledger.

Covers the three required situations:
  1. different members' acceptable shoes overlap and the group still gets
     distinct shoes (Act 1);
  2. a new order forces the server to re-arrange the planned assignments of
     not-yet-picked groups (Act 2);
  3. a concrete overdue loan removes shoes from planning, a whole group moves
     to 待调剂, and partial returns restore commitments in acceptance order;
     a later new order cannot preempt the older pending group (Act 3).

Also exercises request-id replay/content conflict, per-shoe returns with
repair, disable/restore, expiry/cancel, restart against the same SQLite
file and a mixed concurrency check.

Default mode spawns a temporary server on an ephemeral port with a fresh
database and runs fixed IDs.  Against an already running server:

    python3 -I examples/rental_demo.py --base-url http://127.0.0.1:8080

(The --base-url mode suffixes every entity id and offsets the integer clock
by the server's current clock, so it is repeatable on a shared ledger.)
"""

from __future__ import annotations

import argparse
import atexit
import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class HttpClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def call(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        body = dict(payload) if payload is not None else None
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            if request_id is not None:
                body["request_id"] = request_id
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if request_id is not None:
            headers["X-Request-Id"] = request_id
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                raw = response.read().decode("utf-8")
                return response.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}

    def get(self, path: str) -> tuple[int, dict[str, Any]]:
        return self.call("GET", path)


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def wait_for_health(client: HttpClient, proc: subprocess.Popen[bytes] | None) -> None:
    last_error = None
    for _ in range(150):
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"server exited early with code {proc.returncode}")
        try:
            status, body = client.get("/healthz")
            if status == 200 and body.get("ok") is True:
                return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        time.sleep(0.1)
    raise RuntimeError(f"server did not become healthy: {last_error}")


def start_server(port: int, db_path: Path, log_path: Path) -> subprocess.Popen[bytes]:
    log_handle = log_path.open("ab")
    proc = subprocess.Popen(
        [
            sys.executable, "-I", str(PROJECT_ROOT / "server.py"),
            "--host", "127.0.0.1", "--port", str(port), "--db", str(db_path),
        ],
        stdout=log_handle, stderr=subprocess.STDOUT,
    )

    def stop() -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_handle.close()

    atexit.register(stop)
    client = HttpClient(f"http://127.0.0.1:{port}")
    wait_for_health(client, proc)
    return proc


def curl_line(method: str, path: str, payload: dict[str, Any] | None,
              rid: str | None, base: str) -> str:
    parts = [f"curl -sS -X {method} '{base}{path}'"]
    parts.append("  -H 'Content-Type: application/json'")
    if rid:
        parts.append(f"  -H 'X-Request-Id: {rid}'")
    if payload is not None:
        data = dict(payload)
        if rid:
            data["request_id"] = rid
        parts.append("  --data '" + json.dumps(data, ensure_ascii=False) + "'")
    return " \\\n".join(parts)


def opt(size: int, style: str) -> dict[str, Any]:
    return {"size": size, "style": style}


class RentalDemo:
    def __init__(self, client: HttpClient, fixed_ids: bool) -> None:
        self.client = client
        self.fixed_ids = fixed_ids
        self.token = "" if fixed_ids else uuid_token()
        self.rid_prefix = "rentdemo" if fixed_ids else f"rentdemo-{self.token}"
        self.failures: list[str] = []
        self.step_number = 0
        status, ledger = client.get("/api/rental/ledger")
        assert status == 200, ledger
        self.t0 = int(ledger["clock"])

    def rid(self, name: str) -> str:
        return f"{self.rid_prefix}-{name}"

    def ID(self, name: str) -> str:
        return f"{name}-{self.token}" if self.token else name

    def T(self, offset: int) -> int:
        return self.t0 + offset

    def check(self, condition: bool, label: str, detail: Any = None) -> None:
        if condition:
            print(f"  ✓ {label}")
        else:
            self.failures.append(label)
            print(f"  ✗ {label}: {detail}")

    def call(
        self,
        title: str,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        rid_name: str | None = None,
        expected_status: int | None = None,
        print_body: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        self.step_number += 1
        rid = self.rid(rid_name) if rid_name else None
        print(f"\n--- [{self.step_number:02d}] {title}")
        print(curl_line(method, path, payload, rid, self.client.base_url))
        status, body = self.client.call(method, path, payload, rid)
        print(f"-> HTTP {status}")
        if print_body:
            text = json.dumps(body, ensure_ascii=False, indent=2)
            print(text[:5000])
            if len(text) > 5000:
                print("... (response truncated in transcript display)")
        if expected_status is not None:
            self.check(status == expected_status,
                       f"{title} returned HTTP {expected_status}", f"got {status}: {body}")
        return status, body

    def ledger(self) -> dict[str, Any]:
        status, body = self.client.get("/api/rental/ledger")
        assert status == 200, body
        return body

    def order(self, body: dict[str, Any], order_id: str) -> dict[str, Any]:
        if body.get("order", {}).get("id") == order_id:
            return body["order"]
        for order in body.get("orders", []):
            if order.get("id") == order_id:
                return order
        return {}

    def plan(self, order_id: str) -> dict[str, str]:
        return self.order(self.ledger(), order_id).get("plan") or {}

    def pickup_with_plan(self, order_id: str, rid_name: str, title: str) -> dict[str, Any]:
        plan = self.plan(order_id)
        assignments = [{"member_id": member, "shoe_id": shoe}
                       for member, shoe in sorted(plan.items())]
        status, body = self.call(
            title, "POST", f"/api/rental/orders/{order_id}/pickup",
            {"assignments": assignments}, rid_name, 200, print_body=False,
        )
        self.check(status == 200 and body.get("order", {}).get("status") == "picked_up",
                   f"{order_id} picked up with its current plan", body.get("order", {}).get("status"))
        return body

    # ------------------------------------------------------------------ story

    def run_scenario(self) -> None:
        print("=" * 80)
        print("Ice-rink skate-rental ledger HTTP demonstration")
        print(f"Base URL: {self.client.base_url}")
        print(f"id mode: {'fixed (fresh DB)' if self.fixed_ids else 'token-suffixed'}; "
              f"clock offset t0={self.t0}")
        print("=" * 80)

        HUA = "花样刀"
        QIU = "球刀"
        SU = "速滑"

        # ============================================================== Act 1
        print("\n########## Act 1: overlapping member options ##########")
        a_shoes = [
            {"id": self.ID("A-41-HUA"), "size": 41, "style": HUA},
            {"id": self.ID("A-42-HUA"), "size": 42, "style": HUA},
            {"id": self.ID("A-43-HUA"), "size": 43, "style": HUA},
        ]
        status, body = self.call(
            "Register three 花样刀 shoes (sizes 41/42/43)",
            "POST", "/api/rental/shoes", {"shoes": a_shoes}, "add-a-shoes", 201,
        )
        self.check(body["counts"]["shoes"] == {"available": 3, "disabled": 0},
                   "three shoes available", body.get("counts"))

        ra1 = self.ID("ORD-A1")
        ra1_payload = {
            "id": ra1, "start": self.T(10), "end": self.T(20),
            "members": [
                {"id": "M1", "options": [opt(41, HUA), opt(42, HUA)]},
                {"id": "M2", "options": [opt(41, HUA)]},
            ],
            "note": "Act1 重叠可选鞋",
        }
        status, body = self.call(
            "Reservation ORD-A1: M2 only accepts size 41, M1 accepts 41/42",
            "POST", "/api/rental/orders", ra1_payload, "create-a1", 201,
        )
        order = body["order"]
        self.check(order["status"] == "committed", "ORD-A1 committed", order["status"])
        self.check(order["plan"] == {"M1": self.ID("A-42-HUA"), "M2": self.ID("A-41-HUA")},
                   "constrained member M2 gets the unique 41 shoe; M1 gets 42",
                   order.get("plan"))

        # Idempotent replay of the successful creation.
        print("\n--- Replay ORD-A1 creation with the same request number ---")
        print(curl_line("POST", "/api/rental/orders", ra1_payload, self.rid("create-a1"),
                         self.client.base_url))
        status, replay = self.client.call(
            "POST", "/api/rental/orders", ra1_payload, self.rid("create-a1")
        )
        self.check(status == 201 and replay.get("replayed") is True
                   and replay["order"]["id"] == ra1,
                   "identical request number + content replays ORD-A1", replay)
        changed = dict(ra1_payload)
        changed["note"] = "different content"
        status, conflict = self.client.call(
            "POST", "/api/rental/orders", changed, self.rid("create-a1")
        )
        self.check(status == 409 and conflict["error"]["code"] == "IDEMPOTENCY_CONFLICT",
                   "same request number with changed content -> 409", conflict)

        self.call("Advance clock to the ORD-A1 start moment",
                  "POST", "/api/rental/clock/advance", {"to": self.T(10)},
                  "clk-a1-start", 200, print_body=False)

        # A concrete choice that violates a member's options is rejected and
        # leaves no loan behind.
        bad_pickup = {"assignments": [
            {"member_id": "M1", "shoe_id": self.ID("A-42-HUA")},
            {"member_id": "M2", "shoe_id": self.ID("A-43-HUA")},
        ]}
        status, body = self.call(
            "Bad pickup: M2 only accepts size 41 but is given size 43 -> 422",
            "POST", f"/api/rental/orders/{ra1}/pickup", bad_pickup,
            "a1-pickup-bad", 422, print_body=False,
        )
        self.check(body["error"]["code"] == "ASSIGNMENT_NOT_ACCEPTABLE",
                   "preference-violating pickup rejected atomically", body["error"]["code"])

        pickup_payload = {"assignments": [
            {"member_id": "M1", "shoe_id": self.ID("A-42-HUA")},
            {"member_id": "M2", "shoe_id": self.ID("A-41-HUA")},
        ], "note": "Act1 整组领鞋"}
        status, body = self.call(
            "Confirm whole-group pickup ORD-A1, per-person shoe numbers",
            "POST", f"/api/rental/orders/{ra1}/pickup", pickup_payload,
            "a1-pickup", 200,
        )
        self.check(body["order"]["status"] == "picked_up", "ORD-A1 picked up",
                   body["order"]["status"])
        loan_map = {r["member_id"]: r["shoe_id"] for r in body["order"]["returns"]}
        self.check(loan_map == {"M1": self.ID("A-42-HUA"), "M2": self.ID("A-41-HUA")},
                   "actual per-person loan detail recorded", loan_map)

        # Replay the pickup request: original successful result is returned.
        status, replay_pick = self.client.call(
            "POST", f"/api/rental/orders/{ra1}/pickup", pickup_payload,
            self.rid("a1-pickup"),
        )
        self.check(status == 200 and replay_pick.get("replayed") is True
                   and replay_pick["order"]["status"] == "picked_up",
                   "pickup request replay returns the original result", replay_pick.get("replayed"))

        status, body = self.call(
            "Return A-41 separately (no repair)",
            "POST", f"/api/rental/shoes/{self.ID('A-41-HUA')}/return",
            {"note": "正常归还"}, "a1-ret-41", 200, print_body=False,
        )
        self.check(body["order"]["status"] == "picked_up"
                   and body["order_fully_returned"] is False,
                   "first per-shoe return leaves the group loan open",
                   body["order"]["status"])
        status, body = self.call(
            "Return A-42 separately and mark it for repair",
            "POST", f"/api/rental/shoes/{self.ID('A-42-HUA')}/return",
            {"needs_repair": True, "note": "刃口需研磨"}, "a1-ret-42-repair", 200,
        )
        self.check(body["order"]["status"] == "returned"
                   and body["shoe"]["status"] == "disabled",
                   "last return closes ORD-A1 and sends A-42 to repair",
                   (body["order"]["status"], body["shoe"]["status"]))

        status, body = self.call(
            "Repair finished: restore A-42 to available",
            "POST", f"/api/rental/shoes/{self.ID('A-42-HUA')}/restore",
            {"reason": "研磨完成"}, "a1-restore-42", 200, print_body=False,
        )
        self.check(body["changed"] is True and body["shoe"]["status"] == "available",
                   "A-42 restored", body["shoe"]["status"])
        status, body = self.call(
            "Operator disables an un-lent shoe A-43 for maintenance",
            "POST", f"/api/rental/shoes/{self.ID('A-43-HUA')}/disable",
            {"reason": "例行检修"}, "a1-disable-43", 200, print_body=False,
        )
        self.check(body["changed"] is True and body["shoe"]["status"] == "disabled",
                   "A-43 disabled", body["shoe"]["status"])
        status, body = self.call(
            "Repair done: restore A-43",
            "POST", f"/api/rental/shoes/{self.ID('A-43-HUA')}/restore",
            {}, "a1-restore-43", 200, print_body=False,
        )
        self.check(body["shoe"]["status"] == "available", "A-43 available again",
                   body["shoe"]["status"])

        # ============================================================== Act 2
        print("\n########## Act 2: new order rearranges un-picked plans ##########")
        b_shoes = [{"id": self.ID(f"B-{n}-QIU"), "size": n, "style": QIU}
                   for n in range(40, 47)]
        status, body = self.call(
            "Register seven 球刀 shoes B-40..B-46",
            "POST", "/api/rental/shoes", {"shoes": b_shoes}, "add-b-shoes", 201,
            print_body=False,
        )
        self.check(body["counts"]["shoes"]["available"] == 10,
                   "10 available shoes now (3 Hua + 7 Qiu)", body["counts"])

        rb1 = self.ID("ORD-B1")
        rb2 = self.ID("ORD-B2")
        rb3 = self.ID("ORD-B3")
        self.call(
            "Create ORD-B1 (two members, broad 40/41/44 options)",
            "POST", "/api/rental/orders",
            {"id": rb1, "start": self.T(30), "end": self.T(40), "members": [
                {"id": "B1-M1", "options": [opt(40, QIU), opt(41, QIU), opt(44, QIU)]},
                {"id": "B1-M2", "options": [opt(40, QIU), opt(41, QIU), opt(44, QIU)]},
            ]}, "create-b1", 201, print_body=False,
        )
        b1_plan_before = self.plan(rb1)
        self.check(b1_plan_before == {"B1-M1": self.ID("B-40-QIU"),
                                      "B1-M2": self.ID("B-41-QIU")},
                   "ORD-B1 initial canonical plan uses B40/B41", b1_plan_before)

        self.call(
            "Create ORD-B2 (chain 41/42/45 and 42/43/45)",
            "POST", "/api/rental/orders",
            {"id": rb2, "start": self.T(30), "end": self.T(40), "members": [
                {"id": "B2-M1", "options": [opt(41, QIU), opt(42, QIU), opt(45, QIU)]},
                {"id": "B2-M2", "options": [opt(42, QIU), opt(43, QIU), opt(45, QIU)]},
            ]}, "create-b2", 201, print_body=False,
        )
        b2_plan_before = self.plan(rb2)
        self.check(b2_plan_before == {"B2-M1": self.ID("B-42-QIU"),
                                      "B2-M2": self.ID("B-43-QIU")},
                   "ORD-B2 initial canonical plan uses B42/B43", b2_plan_before)

        status, body = self.call(
            "Create ORD-B3: tight overlap with the old chain -> global re-arrangement",
            "POST", "/api/rental/orders",
            {"id": rb3, "start": self.T(30), "end": self.T(40), "members": [
                {"id": "B3-M1", "options": [opt(40, QIU), opt(41, QIU)]},
                {"id": "B3-M2", "options": [opt(41, QIU), opt(42, QIU)]},
            ]}, "create-b3", 201,
        )
        self.check(body["order"]["status"] == "committed", "ORD-B3 retained",
                   body["order"]["status"])
        self.check(body["order"]["plan"] == {"B3-M1": self.ID("B-40-QIU"),
                                             "B3-M2": self.ID("B-42-QIU")},
                   "ORD-B3 takes B40/B42", body["order"].get("plan"))
        b1_after = self.order(body, rb1)
        b2_after = self.order(body, rb2)
        self.check(b1_after["plan"] == {"B1-M1": self.ID("B-41-QIU"),
                                        "B1-M2": self.ID("B-44-QIU")},
                   "ORD-B1 un-picked allocation was rearranged to B41/B44",
                   b1_after.get("plan"))
        self.check(b2_after["plan"] == {"B2-M1": self.ID("B-45-QIU"),
                                        "B2-M2": self.ID("B-43-QIU")},
                   "ORD-B2 un-picked allocation was rearranged to B45/B43",
                   b2_after.get("plan"))
        self.check("plan_rearranged" in [e["event_type"] for e in b1_after.get("events", [])],
                   "rearrangement is audited as plan_rearranged",
                   [e["event_type"] for e in b1_after.get("events", [])])

        self.call("Advance clock to the shared B-group slot start",
                  "POST", "/api/rental/clock/advance", {"to": self.T(30)},
                  "clk-b-start", 200, print_body=False)

        # Wrong style on a B order is rejected.
        status, body = self.call(
            "Pickup ORD-B1 with a 花样刀 shoe instead of 球刀 -> 422",
            "POST", f"/api/rental/orders/{rb1}/pickup",
            {"assignments": [
                {"member_id": "B1-M1", "shoe_id": self.ID("A-41-HUA")},
                {"member_id": "B1-M2", "shoe_id": self.ID("B-44-QIU")},
            ]}, "b1-pickup-bad-style", 422, print_body=False,
        )
        self.check(body["error"]["code"] == "ASSIGNMENT_NOT_ACCEPTABLE",
                   "style mismatch rejected", body["error"]["code"])

        body_b1 = self.pickup_with_plan(rb1, "b1-pickup",
                                        "Pickup ORD-B1 using the rearranged plan")
        body_b2 = self.pickup_with_plan(rb2, "b2-pickup",
                                        "Pickup ORD-B2 using the refreshed plan")
        body_b3 = self.pickup_with_plan(rb3, "b3-pickup",
                                        "Pickup ORD-B3 using the refreshed plan")
        active = {s["id"]: s["active_loan"] for s in self.ledger()["shoes"]
                  if s["active_loan"]}
        self.check(len(active) == 6 and all(sid in active for sid in [
            self.ID(f"B-{n}-QIU") for n in range(40, 46)]),
            "all six B shoes B40..B45 are now actually loaned", sorted(active))

        self.call("Advance clock to the B-group return moment",
                  "POST", "/api/rental/clock/advance", {"to": self.T(40)},
                  "clk-b-end", 200, print_body=False)
        for n in range(40, 47):
            sid = self.ID(f"B-{n}-QIU")
            if n == 46:
                continue  # B46 was never assigned
            self.call(f"Return B-{n} separately",
                      "POST", f"/api/rental/shoes/{sid}/return",
                      {"note": f"B{n} 归还"}, f"b-ret-{n}", 200, print_body=False)
        final_orders = {o["id"]: o["status"] for o in self.ledger()["orders"]}
        self.check(all(final_orders.get(oid) == "returned" for oid in (rb1, rb2, rb3)),
                   "all three B groups are returned after per-shoe confirmations",
                   {oid: final_orders.get(oid) for oid in (rb1, rb2, rb3)})

        # ============================================================== Act 3
        print("\n########## Act 3: overdue cascade -> 待调剂 -> ordered recovery ##########")
        c_shoes = [{"id": self.ID(f"C-{n}-SU"), "size": n, "style": SU}
                   for n in range(38, 44)]
        self.call("Register six 速滑 shoes C-38..C-43",
                  "POST", "/api/rental/shoes", {"shoes": c_shoes}, "add-c-shoes", 201,
                  print_body=False)
        self.call("Advance clock to T+50 (EARLY slot)",
                  "POST", "/api/rental/clock/advance", {"to": self.T(50)},
                  "clk-c-early", 200, print_body=False)

        early = self.ID("ORD-EARLY")
        status, body = self.call(
            "Create EARLY group [50,60): E2 only accepts size 38",
            "POST", "/api/rental/orders",
            {"id": early, "start": self.T(50), "end": self.T(60), "members": [
                {"id": "E1", "options": [opt(38, SU), opt(39, SU)]},
                {"id": "E2", "options": [opt(38, SU)]},
            ]}, "create-early", 201, print_body=False,
        )
        self.check(body["order"]["plan"] == {"E1": self.ID("C-39-SU"),
                                              "E2": self.ID("C-38-SU")},
                   "EARLY plan puts E2 on C38 and E1 on C39", body["order"].get("plan"))
        self.pickup_with_plan(early, "early-pickup",
                              "Confirm EARLY actual pickup (C39/C38)")

        g1 = self.ID("ORD-G1")
        g2 = self.ID("ORD-G2")
        new = self.ID("ORD-NEW")
        self.call(
            "Create G1 [80,90): forced chain on C38/C40",
            "POST", "/api/rental/orders",
            {"id": g1, "start": self.T(80), "end": self.T(90), "members": [
                {"id": "G1-M1", "options": [opt(38, SU)]},
                {"id": "G1-M2", "options": [opt(38, SU), opt(40, SU)]},
            ]}, "create-g1", 201, print_body=False,
        )
        self.check(self.plan(g1) == {"G1-M1": self.ID("C-38-SU"),
                                     "G1-M2": self.ID("C-40-SU")},
                   "G1 planned to reuse EARLY's C38 after the scheduled 60 return",
                   self.plan(g1))
        self.call(
            "Create G2 [80,90): forced chain on C39/C41",
            "POST", "/api/rental/orders",
            {"id": g2, "start": self.T(80), "end": self.T(90), "members": [
                {"id": "G2-M1", "options": [opt(39, SU)]},
                {"id": "G2-M2", "options": [opt(39, SU), opt(41, SU)]},
            ]}, "create-g2", 201, print_body=False,
        )
        self.check(self.plan(g2) == {"G2-M1": self.ID("C-39-SU"),
                                     "G2-M2": self.ID("C-41-SU")},
                   "G2 planned to reuse EARLY's C39 after the scheduled return",
                   self.plan(g2))

        status, body = self.call(
            "Advance to T+65: EARLY's 60 return moment passed, C38/C39 overdue",
            "POST", "/api/rental/clock/advance", {"to": self.T(65)},
            "clk-overdue", 200,
        )
        self.check(set(body["overdue_shoe_ids"]) == {self.ID("C-38-SU"), self.ID("C-39-SU")},
                   "C38/C39 flagged overdue and blocked from planning",
                   body["overdue_shoe_ids"])
        self.check(body["retention"]["committed_order_ids"] == []
                   and body["retention"]["pending_order_ids"] == [g1, g2],
                   "both G1 and G2 move to 待调剂 in acceptance order",
                   body["retention"])
        self.check(self.order(self.ledger(), g1)["status"] == "pending_adjustment"
                   and self.order(self.ledger(), g2)["status"] == "pending_adjustment",
                   "G1/G2 query status is pending_adjustment", None)
        status, body = self.call(
            "Pickup of a 待调剂 order is refused -> 409",
            "POST", f"/api/rental/orders/{g1}/pickup",
            {"assignments": [{"member_id": "G1-M1", "shoe_id": self.ID("C-38-SU")},
                             {"member_id": "G1-M2", "shoe_id": self.ID("C-40-SU")}]},
            "g1-pickup-blocked", 409, print_body=False,
        )
        self.check(body["error"]["code"] == "ORDER_PENDING_ADJUSTMENT",
                   "pending order cannot be picked up", body["error"]["code"])

        self.call("Advance to T+66", "POST", "/api/rental/clock/advance",
                  {"to": self.T(66)}, "clk-66", 200, print_body=False)
        status, body = self.call(
            "Partial return: only C38 comes back (C39 still overdue)",
            "POST", f"/api/rental/shoes/{self.ID('C-38-SU')}/return",
            {"note": "部分归还 C38"}, "c38-partial-return", 200,
        )
        g1_now = self.order(self.ledger(), g1)
        g2_now = self.order(self.ledger(), g2)
        self.check(g1_now["status"] == "committed"
                   and g1_now["plan"] == {"G1-M1": self.ID("C-38-SU"),
                                          "G1-M2": self.ID("C-40-SU")},
                   "oldest pending G1 is restored to commitment first",
                   (g1_now["status"], g1_now.get("plan")))
        self.check("commitment_restored" in [e["event_type"] for e in g1_now["events"]],
                   "G1 restoration audited", [e["event_type"] for e in g1_now["events"]])
        self.check(g2_now["status"] == "pending_adjustment",
                   "G2 still waits for overdue C39", g2_now["status"])

        status, body = self.call(
            "New order ORD-NEW (one member accepts only size 41) arrives",
            "POST", "/api/rental/orders",
            {"id": new, "start": self.T(80), "end": self.T(90),
             "members": [{"id": "N1", "options": [opt(41, SU)]}]},
            "create-new", 201, print_body=False,
        )
        self.check(body["order"]["status"] == "committed"
                   and body["order"]["plan"] == {"N1": self.ID("C-41-SU")},
                   "NEW is retained while older G2 remains skipped",
                   (body["order"]["status"], body["order"].get("plan")))

        self.call("Advance to T+67", "POST", "/api/rental/clock/advance",
                  {"to": self.T(67)}, "clk-67", 200, print_body=False)
        status, body = self.call(
            "Return the last overdue shoe C39: EARLY fully returned",
            "POST", f"/api/rental/shoes/{self.ID('C-39-SU')}/return",
            {"note": "C39 归还，逾期解除"}, "c39-return", 200,
        )
        self.check(body["order"]["status"] == "returned"
                   and body["order_fully_returned"] is True,
                   "EARLY order becomes returned", body["order"]["status"])
        g2_after = self.order(self.ledger(), g2)
        new_after = self.order(self.ledger(), new)
        self.check(g2_after["status"] == "committed"
                   and g2_after["plan"] == {"G2-M1": self.ID("C-39-SU"),
                                             "G2-M2": self.ID("C-41-SU")},
                   "G2 (older than NEW) is restored and takes C39/C41",
                   (g2_after["status"], g2_after.get("plan")))
        self.check("commitment_restored" in [e["event_type"] for e in g2_after["events"]],
                   "G2 restoration audited", [e["event_type"] for e in g2_after["events"]])
        self.check(new_after["status"] == "pending_adjustment",
                   "later NEW cannot preempt the fulfillable old G2 -> 待调剂",
                   new_after["status"])

        status, body = self.call(
            "Add a second size-41 速滑 shoe (unique id, same attributes)",
            "POST", "/api/rental/shoes",
            {"shoes": [{"id": self.ID("C-41-X"), "size": 41, "style": SU}]},
            "add-c41x", 201, print_body=False,
        )
        new_recovered = self.order(body, new)
        self.check(new_recovered["status"] == "committed"
                   and new_recovered["plan"] == {"N1": self.ID("C-41-X")},
                   "new shoe lets the deferred NEW recover with the duplicate 41",
                   (new_recovered["status"], new_recovered.get("plan")))

        self.call("Advance to the G/G/NEW slot start T+80",
                  "POST", "/api/rental/clock/advance", {"to": self.T(80)},
                  "clk-g-start", 200, print_body=False)
        self.pickup_with_plan(g1, "g1-pickup", "Pickup restored G1")
        self.pickup_with_plan(g2, "g2-pickup", "Pickup restored G2")
        self.pickup_with_plan(new, "new-pickup", "Pickup recovered NEW")

        self.call("Advance to T+90 (slot end; loans now due)",
                  "POST", "/api/rental/clock/advance", {"to": self.T(90)},
                  "clk-g-end", 200, print_body=False)
        ledger = self.ledger()
        # All Act-3 shoes use the literal "C-" prefix; token suffixes are
        # appended after the full fixed id in --base-url mode.
        active_c = [s["id"] for s in ledger["shoes"]
                    if s["active_loan"] and s["id"].startswith("C-")]
        self.check(set(active_c) == {self.ID("C-38-SU"), self.ID("C-39-SU"),
                                      self.ID("C-40-SU"), self.ID("C-41-SU"),
                                      self.ID("C-41-X")},
                   "five C shoes are out on G1/G2/NEW", sorted(active_c))
        for index, sid in enumerate(active_c):
            repair = sid == self.ID("C-40-SU")
            self.call(f"Return {sid}" + (" with repair flag" if repair else ""),
                      "POST", f"/api/rental/shoes/{sid}/return",
                      {"needs_repair": repair, "note": "归还" + ("；需修理" if repair else "")},
                      f"c-ret-{index}", 200, print_body=False)
        self.call("Restore C-40 after its repair",
                  "POST", f"/api/rental/shoes/{self.ID('C-40-SU')}/restore",
                  {}, "c40-restore", 200, print_body=False)
        final_orders = {o["id"]: o["status"] for o in self.ledger()["orders"]}
        self.check(all(final_orders.get(oid) == "returned" for oid in (g1, g2, new)),
                   "G1/G2/NEW all returned after per-shoe confirmations",
                   {oid: final_orders.get(oid) for oid in (g1, g2, new)})

        # ============================================================== Act 4
        print("\n########## Act 4: expiry and cancellation states ##########")
        self.call("Add Z-44-HUA size 44 花样刀",
                  "POST", "/api/rental/shoes",
                  {"shoes": [{"id": self.ID("Z-44-HUA"), "size": 44, "style": HUA}]},
                  "add-z", 201, print_body=False)
        expire_id = self.ID("ORD-EXPIRE")
        cancel_id = self.ID("ORD-CANCEL")
        self.call("Create ORD-EXPIRE [100,110)",
                  "POST", "/api/rental/orders",
                  {"id": expire_id, "start": self.T(100), "end": self.T(110),
                   "members": [{"id": "Z1", "options": [opt(44, HUA)]}]},
                  "create-expire", 201, print_body=False)
        self.call("Create ORD-CANCEL [120,130)",
                  "POST", "/api/rental/orders",
                  {"id": cancel_id, "start": self.T(120), "end": self.T(130),
                   "members": [{"id": "C1", "options": [opt(43, HUA)]}]},
                  "create-cancel", 201, print_body=False)
        status, body = self.call("Cancel ORD-CANCEL before pickup",
                                 "POST", f"/api/rental/orders/{cancel_id}/cancel",
                                 {"note": "团体取消"}, "cancel-order", 200, print_body=False)
        self.check(body["order"]["status"] == "canceled", "ORD-CANCEL canceled",
                   body["order"]["status"])
        status, body = self.call("Advance to T+110: ORD-EXPIRE reaches its return moment",
                                 "POST", "/api/rental/clock/advance", {"to": self.T(110)},
                                 "clk-expire", 200, print_body=False)
        self.check(expire_id in body["expired_order_ids"], "ORD-EXPIRE marked expired",
                   body["expired_order_ids"])
        self.check(self.order(self.ledger(), expire_id)["status"] == "expired",
                   "expired order query shows expired", None)
        status, body = self.call("Pickup of an expired order -> 409",
                                 "POST", f"/api/rental/orders/{expire_id}/pickup",
                                 {"assignments": [{"member_id": "Z1",
                                                   "shoe_id": self.ID("Z-44-HUA")}]},
                                 "expired-pickup", 409, print_body=False)
        self.check(body["error"]["code"] == "ORDER_NOT_COMMITTED",
                   "expired order cannot be picked up", body["error"]["code"])
        self.call("Advance to T+130", "POST", "/api/rental/clock/advance",
                  {"to": self.T(130)}, "clk-final", 200, print_body=False)

        snapshot = self.ledger()
        print("\nFinal rental ledger summary:")
        print(json.dumps({
            "clock": snapshot["clock"], "counts": snapshot["counts"],
            "retention": snapshot["retention"],
            "orders": [{"id": o["id"], "status": o["status"], "accept_seq": o["accept_seq"],
                        "interval": [o["start"], o["end"]]} for o in snapshot["orders"]],
        }, ensure_ascii=False, indent=2)[:4000])
        return {"a1_pickup_rid": self.rid("a1-pickup"), "ra1": ra1,
                "a1_pickup_payload": pickup_payload}

    # ------------------------------------------------------------- restart

    def restart_check(self, proc: subprocess.Popen[bytes], db_path: Path,
                       log_path: Path, story: dict[str, Any]) -> subprocess.Popen[bytes]:
        print("\n" + "=" * 80)
        print("Restart check: stop the server and reopen the same SQLite database")
        print("=" * 80)
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=8)
        port = free_port()
        client = HttpClient(f"http://127.0.0.1:{port}")
        new_proc = start_server(port, db_path, log_path)
        self.client = client
        snapshot = self.ledger()
        self.check(snapshot["clock"] == self.T(130),
                   f"integer clock survives restart at T+130 (= {self.T(130)})",
                   snapshot["clock"])
        statuses = {o["id"]: o["status"] for o in snapshot["orders"]}
        expected = {
            self.ID("ORD-A1"): "returned",
            self.ID("ORD-B1"): "returned", self.ID("ORD-B2"): "returned",
            self.ID("ORD-B3"): "returned",
            self.ID("ORD-EARLY"): "returned",
            self.ID("ORD-G1"): "returned", self.ID("ORD-G2"): "returned",
            self.ID("ORD-NEW"): "returned",
            self.ID("ORD-EXPIRE"): "expired",
            self.ID("ORD-CANCEL"): "canceled",
        }
        self.check(all(statuses.get(oid) == st for oid, st in expected.items()),
                   "all ten story order states survive restart",
                   {oid: statuses.get(oid) for oid in expected})
        # Persisted idempotency result is retrievable after restart.
        status, body = self.client.get(f"/api/requests/{story['a1_pickup_rid']}")
        self.check(status == 200 and body.get("path", "").endswith("/pickup"),
                   "request-number result table survives restart", body.get("path"))
        status, replay = self.client.call(
            "POST", f"/api/rental/orders/{story['ra1']}/pickup",
            story["a1_pickup_payload"], story["a1_pickup_rid"],
        )
        self.check(status == 200 and replay.get("replayed") is True,
                   "successful pickup request can be replayed after restart",
                   replay.get("replayed"))
        return new_proc

    # ---------------------------------------------------------- concurrency

    def concurrency_check(self) -> None:
        print("\n" + "=" * 80)
        print("Concurrency check: concurrent reservations / pickups / returns / "
              "repair / clock advances")
        print("=" * 80)
        self.call("Concurrency setup: advance to T+200",
                  "POST", "/api/rental/clock/advance", {"to": self.T(200)},
                  "conc-clock", 200, print_body=False)
        conc_shoe = self.ID("CONC-SHOE")
        status, body = self.call("Add one shared concurrency shoe",
                                 "POST", "/api/rental/shoes",
                                 {"shoes": [{"id": conc_shoe, "size": 39, "style": "并发刀"}]},
                                 "conc-shoe", 201, print_body=False)
        self.check(status == 201, "concurrency shoe added", body)

        def create_one(index: int) -> tuple[int, dict[str, Any]]:
            return self.client.call(
                "POST", "/api/rental/orders",
                {"id": self.ID(f"CO-{index}"), "start": self.T(200), "end": self.T(210),
                 "members": [{"id": "M", "options": [opt(39, "并发刀")]}]},
                self.rid(f"conc-order-{index}"),
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            create_results = list(pool.map(create_one, range(8)))
        self.check(all(s == 201 for s, _ in create_results),
                   "eight concurrent reservations all persisted (each with its own request id)",
                   [s for s, _ in create_results])
        statuses = [b["order"]["status"] for _, b in create_results]
        committed_idx = [i for i, st in enumerate(statuses) if st == "committed"]
        pending_idx = [i for i, st in enumerate(statuses) if st == "pending_adjustment"]
        self.check(len(committed_idx) == 1 and len(pending_idx) == 7,
                   "eight concurrent orders for one shoe: exactly the earliest "
                   "accepted is committed, seven are 待调剂",
                   statuses)
        ledger = self.ledger()
        winner_id = ledger["retention"]["committed_order_ids"][0]
        conc_orders = [o for o in ledger["orders"] if o["id"].startswith("CO-")]
        winner_seq = next(o["accept_seq"] for o in conc_orders if o["id"] == winner_id)
        self.check(winner_seq == min(o["accept_seq"] for o in conc_orders),
                   "the committed winner is the earliest acceptance sequence",
                   {"winner": winner_id, "seqs": {o["id"]: o["accept_seq"] for o in conc_orders}})
        plan = self.plan(winner_id)
        self.check(plan == {"M": conc_shoe}, "winner plan uses the single concurrency shoe", plan)

        def pickup_one(index: int) -> int:
            s, _ = self.client.call(
                "POST", f"/api/rental/orders/{winner_id}/pickup",
                {"assignments": [{"member_id": "M", "shoe_id": plan["M"]}]},
                self.rid(f"conc-pickup-{index}"),
            )
            return s

        with ThreadPoolExecutor(max_workers=8) as pool:
            pickup_codes = list(pool.map(pickup_one, range(8)))
        self.check(pickup_codes.count(200) == 1 and pickup_codes.count(409) == 7,
                   "eight concurrent pickups of the winner: exactly one transition",
                   pickup_codes)

        def return_one(index: int) -> int:
            s, _ = self.client.call(
                "POST", f"/api/rental/shoes/{conc_shoe}/return", {},
                self.rid(f"conc-return-{index}"),
            )
            return s

        with ThreadPoolExecutor(max_workers=8) as pool:
            return_codes = list(pool.map(return_one, range(8)))
        self.check(return_codes.count(200) == 1 and return_codes.count(409) == 7,
                   "eight concurrent returns of one shoe: exactly one closes the loan",
                   return_codes)

        def disable_one(index: int) -> tuple[int, bool]:
            s, b = self.client.call(
                "POST", f"/api/rental/shoes/{conc_shoe}/disable", {"reason": "并发检修"},
                self.rid(f"conc-disable-{index}"),
            )
            return s, bool(b.get("changed"))

        with ThreadPoolExecutor(max_workers=8) as pool:
            disable_results = list(pool.map(disable_one, range(8)))
        self.check(all(s == 200 for s, _ in disable_results)
                   and sum(1 for _, changed in disable_results if changed) == 1,
                   "eight concurrent disable requests: exactly one status transition",
                   disable_results)

        def restore_one(index: int) -> tuple[int, bool]:
            s, b = self.client.call(
                "POST", f"/api/rental/shoes/{conc_shoe}/restore", {},
                self.rid(f"conc-restore-{index}"),
            )
            return s, bool(b.get("changed"))

        with ThreadPoolExecutor(max_workers=8) as pool:
            restore_results = list(pool.map(restore_one, range(8)))
        self.check(all(s == 200 for s, _ in restore_results)
                   and sum(1 for _, changed in restore_results if changed) == 1,
                   "eight concurrent restore requests: exactly one status transition",
                   restore_results)

        def advance_one(index: int) -> int:
            s, b = self.client.call(
                "POST", "/api/rental/clock/advance", {"delta": 1},
                self.rid(f"conc-clock-delta-{index}"),
            )
            return int(b.get("clock", -1))

        with ThreadPoolExecutor(max_workers=4) as pool:
            clocks = list(pool.map(advance_one, range(4)))
        self.check(sorted(clocks) == [self.T(201), self.T(202), self.T(203), self.T(204)],
                   "four concurrent clock deltas serialize as consecutive increments",
                   clocks)
        self.check(self.ledger()["clock"] == self.T(204),
                   "final clock is T+204", self.ledger()["clock"])
        # Invariant: the final retention set is feasible and no shoe is on
        # two active loans (the partial unique index + service guarantee).
        snap = self.ledger()
        active_shoes = [s["id"] for s in snap["shoes"] if s["active_loan"]]
        self.check(len(active_shoes) == len(set(active_shoes)),
                   "no shoe appears on two active loans", active_shoes)


def uuid_token() -> str:
    import uuid

    return uuid.uuid4().hex[:8]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="use an already running server instead of spawning one")
    args = parser.parse_args()

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    proc: subprocess.Popen[bytes] | None = None
    log_path: Path | None = None
    if args.base_url:
        client = HttpClient(args.base_url)
        wait_for_health(client, None)
        demo = RentalDemo(client, fixed_ids=False)
    else:
        temp_dir = tempfile.TemporaryDirectory(prefix="rental-demo-")
        db_path = Path(temp_dir.name) / "rental.db"
        log_path = Path(temp_dir.name) / "server.log"
        port = free_port()
        client = HttpClient(f"http://127.0.0.1:{port}")
        proc = start_server(port, db_path, log_path)
        demo = RentalDemo(client, fixed_ids=True)

    try:
        story = demo.run_scenario()
        if proc is not None and log_path is not None:
            proc = demo.restart_check(proc, Path(temp_dir.name) / "rental.db",
                                       log_path, story)  # type: ignore[union-attr]
        demo.concurrency_check()
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if temp_dir is not None:
            temp_dir.cleanup()

    print("\n" + "=" * 80)
    if demo.failures:
        print(f"RENTAL DEMO FAILED: {len(demo.failures)} check(s)")
        for failure in demo.failures:
            print(f" - {failure}")
        return 1
    print("ALL RENTAL DEMO CHECKS PASSED")
    print("=" * 80)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
