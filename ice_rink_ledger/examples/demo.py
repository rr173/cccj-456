#!/usr/bin/env python3
"""Reproducible end-to-end HTTP demonstration for the ice-rink ledger.

By default this script starts a temporary server on an ephemeral port with a
fresh SQLite database, runs the full scenario, checks the outcomes, restarts
the server against the same database, and runs a small concurrency check.

To run against an already running server:
    python3 examples/demo.py --base-url http://127.0.0.1:8080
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
            with urllib.request.urlopen(request, timeout=15) as response:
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
    for _ in range(120):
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
            sys.executable,
            "-I",
            str(PROJECT_ROOT / "server.py"),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--db",
            str(db_path),
        ],
        stdout=log_handle,
        stderr=subprocess.STDOUT,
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


def curl_line(method: str, path: str, payload: dict[str, Any] | None, rid: str | None, base: str) -> str:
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


class Demo:
    def __init__(self, client: HttpClient, fixed_ids: bool) -> None:
        self.client = client
        self.fixed_ids = fixed_ids
        self.token = "" if fixed_ids else uuid_token()
        self.cycle_id = "DEMO" if fixed_ids else f"DEMO-{self.token}"
        self.rid_prefix = "demo" if fixed_ids else f"demo-{self.token}"
        self.failures: list[str] = []
        self.step_number = 0

    def rid(self, name: str) -> str:
        return f"{self.rid_prefix}-{name}"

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
            print(json.dumps(body, ensure_ascii=False, indent=2)[:6000])
            if len(json.dumps(body, ensure_ascii=False, indent=2)) > 6000:
                print("... (response truncated in transcript display)")
        if expected_status is not None:
            self.check(status == expected_status, f"{title} returned HTTP {expected_status}",
                       f"got {status}: {body}")
        return status, body

    def ranges(self, body: dict[str, Any]) -> dict[str, dict[str, int]]:
        evaluation = body.get("evaluation") or body.get("cycle", {}).get("thickness") or {}
        raw_ranges = evaluation.get("ranges", {})
        if isinstance(raw_ranges, dict):
            return raw_ranges
        return {item["cell_id"]: item for item in raw_ranges}

    def find_session(self, body: dict[str, Any], session_id: str) -> dict[str, Any] | None:
        for session in body.get("sessions", []):
            if session.get("id") == session_id:
                return session
        if body.get("session", {}).get("id") == session_id:
            return body["session"]
        return None

    def run_scenario(self) -> str:
        cid = self.cycle_id
        print("=" * 78)
        print("Ice-rink ledger HTTP demonstration")
        print(f"Base URL: {self.client.base_url}")
        print(f"Cycle: {cid}")
        print("=" * 78)

        # 1. Register the cycle, four cells and operator-chosen intervals.
        create_payload = {
            "id": cid,
            "name": "社区冰场 · 分区养护演示",
            "cells": [
                {"id": "C1", "initial_mm": 100, "open_min_mm": 102, "open_max_mm": 118},
                {"id": "C2", "initial_mm": 100, "open_min_mm": 90, "open_max_mm": 110},
                {"id": "C3", "initial_mm": 100, "open_min_mm": 90, "open_max_mm": 110},
                {"id": "C4", "initial_mm": 100, "open_min_mm": 60, "open_max_mm": 80},
            ],
            "edges": [["C1", "C2"], ["C2", "C3"], ["C3", "C4"]],
        }
        status, body = self.call(
            "Register cycle and operator-defined open intervals",
            "POST", "/api/cycles", create_payload, "create-cycle", 201,
        )
        self.check(body.get("cycle", {}).get("id") == cid, "cycle created", body)

        # 2-4. Three passes. P1 and P2 overlap at measurement cell C3.
        p1 = {"id": "P1", "route": ["C1", "C2", "C3"], "delta_mm": 10,
              "possible_lengths": [0, 1, 2, 3]}
        status, body = self.call(
            "Pass P1: ambiguous stop prefix, reaches shared C3 only at length 3",
            "POST", f"/api/cycles/{cid}/passes", p1, "p1", 201, print_body=False,
        )
        self.check(status == 201, "P1 registered", body)
        r = self.ranges(body)
        self.check(r.get("C1") == {"cell_id": "C1", "min_mm": 100, "max_mm": 110},
                    "P1 leaves C1 possible range [100,110]", r.get("C1"))

        p2 = {"id": "P2", "route": ["C3", "C4"], "delta_mm": 10,
              "possible_lengths": [0, 1]}
        status, body = self.call(
            "Pass P2: shares C3 with P1 and may be empty or reach C3",
            "POST", f"/api/cycles/{cid}/passes", p2, "p2", 201, print_body=False,
        )
        self.check(status == 201, "P2 registered", body)
        r = self.ranges(body)
        self.check(r.get("C1", {}).get("min_mm") == 100 and r.get("C1", {}).get("max_mm") == 110,
                    "C1 still broad before the late reading", r.get("C1"))
        self.check(r.get("C3", {}).get("max_mm") == 120, "shared C3 can reach 120", r.get("C3"))

        p3 = {"id": "P3", "route": ["C4"], "delta_mm": -30, "length": 1}
        status, body = self.call(
            "Pass P3: exact negative change demonstrates thickness decreases",
            "POST", f"/api/cycles/{cid}/passes", p3, "p3", 201, print_body=False,
        )
        self.check(status == 201, "P3 registered", body)
        r = self.ranges(body)
        self.check(r.get("C4") == {"cell_id": "C4", "min_mm": 70, "max_mm": 70},
                    "C4 becomes exactly 70 mm", r.get("C4"))

        # Before the late reading, C1 is not safe for [102,118].
        open_before = {"id": "S1-ATTEMPT-BEFORE", "cell_ids": ["C1"]}
        status, body = self.call(
            "Opening C1 before late reading is rejected: min 100 < open_min 102",
            "POST", f"/api/cycles/{cid}/sessions", open_before, "open-before", 422,
            print_body=False,
        )
        self.check(body.get("error", {}).get("code") == "SESSION_NOT_OPENABLE",
                    "baseline opening rejected", body)

        # 5. Late reading at shared C3, anchored after P1 (submitted after P2/P3).
        late_reading = {
            "id": "R-LATE-P1C3",
            "cell_id": "C3",
            "value_mm": 110,
            "anchor_type": "pass",
            "anchor_pass_id": "P1",
        }
        status, body = self.call(
            "Late reading R-LATE at C3 sampled after P1 but reported after later passes",
            "POST", f"/api/cycles/{cid}/readings", late_reading, "late-reading", 201,
            print_body=False,
        )
        self.check(status == 201, "late reading accepted", body)
        r = self.ranges(body)
        self.check(r.get("C1") == {"cell_id": "C1", "min_mm": 110, "max_mm": 110},
                    "late reading forces P1 length 3 and narrows C1 to 110", r.get("C1"))
        self.check(102 <= r["C1"]["min_mm"] and r["C1"]["max_mm"] <= 118,
                    "C1 now satisfies operator interval [102,118]", r.get("C1"))

        # 6. Open the session on C1 using the narrowed all-world range.
        s1_payload = {"id": "S1-C1", "cell_ids": ["C1"], "note": "C1 开放场次"}
        status, body = self.call(
            "Open session S1 on C1 using the thickness range relied upon",
            "POST", f"/api/cycles/{cid}/sessions", s1_payload, "open-s1", 201,
        )
        self.check(status == 201, "S1 opened", body)
        s1 = body.get("session", {})
        self.check(s1.get("status") == "active" and s1.get("id") == "S1-C1",
                    "S1 is active", s1)
        basis_c1 = next((b for b in s1.get("basis", []) if b["cell_id"] == "C1"), None)
        self.check(basis_c1 == {
            "cell_id": "C1", "possible_min_mm": 110, "possible_max_mm": 110,
            "open_min_mm": 102, "open_max_mm": 118,
        }, "opening basis records [110,110] and interval [102,118]", basis_c1)

        # 7. Idempotent replay of the exact successful opening.
        status, replay_body = self.client.call(
            "POST", f"/api/cycles/{cid}/sessions", s1_payload, self.rid("open-s1")
        )
        self.check(status == 201 and replay_body.get("session", {}).get("id") == "S1-C1",
                    "same request number + same content replays S1", replay_body)
        self.check(replay_body.get("replayed") is True, "replay is marked", replay_body)

        # Same request number, changed content must be rejected.
        changed_payload = {"id": "S1-CHANGED", "cell_ids": ["C2"]}
        status, conflict_body = self.client.call(
            "POST", f"/api/cycles/{cid}/sessions", changed_payload, self.rid("open-s1")
        )
        self.check(status == 409 and conflict_body.get("error", {}).get("code") == "IDEMPOTENCY_CONFLICT",
                    "same request number with changed content rejected", conflict_body)

        # 8. Second reading at the same measurement cell C3, anchored after P2.
        shared_reading = {
            "id": "R-SHARED-P2C3",
            "cell_id": "C3",
            "value_mm": 110,
            "anchor": {"type": "pass", "pass_id": "P2"},
        }
        status, body = self.call(
            "Reading at the same shared point C3 after P2 explains cumulative P1+P2 effects",
            "POST", f"/api/cycles/{cid}/readings", shared_reading, "shared-reading", 201,
            print_body=False,
        )
        self.check(status == 201, "shared-point reading accepted", body)
        r = self.ranges(body)
        self.check(r.get("C3") == {"cell_id": "C3", "min_mm": 110, "max_mm": 110},
                    "two readings resolve shared C3 to 110", r.get("C3"))
        self.check(body.get("evaluation", {}).get("feasible_scenarios") == 1,
                    "exactly one complete scenario remains", body.get("evaluation"))

        # 9. Correct the late reading: 110 -> 100 at the same P1 anchor.
        correction_1 = {
            "id": "R-CORRECT-P1C3-1",
            "cell_id": "C3",
            "value_mm": 100,
            "anchor_type": "pass",
            "anchor_pass_id": "P1",
            "replaces_reading_id": "R-LATE-P1C3",
        }
        status, body = self.call(
            "Correction #1 replaces R-LATE (original retained); it loosens P1 length",
            "POST", f"/api/cycles/{cid}/readings", correction_1, "correct-1", 201,
        )
        self.check(status == 201, "correction accepted atomically", body)
        r = self.ranges(body)
        self.check(r.get("C1") == {"cell_id": "C1", "min_mm": 100, "max_mm": 110},
                    "correction restores C1 possible range [100,110]", r.get("C1"))
        s1_now = self.find_session(body, "S1-C1") or {}
        self.check(s1_now.get("status") == "pending_clearance",
                    "S1 enters pending_clearance in the same submission", s1_now)
        reason = s1_now.get("pending_reason") or {}
        failures = reason.get("failures", [])
        self.check(any(f.get("cell_id") == "C1"
                       and f.get("reason") == "possible_min_below_open_min"
                       for f in failures),
                    "pending reason records C1 min 100 below open min 102", reason)
        self.check(body.get("replaced_reading", {}).get("id") == "R-LATE-P1C3",
                    "original reading is returned as replaced but retained", body.get("replaced_reading"))

        # 10. A new pass that could enter occupied C1 is blocked before clearance.
        blocked_pass = {"id": "P4-BLOCKED", "route": ["C1", "C2"], "delta_mm": 5,
                        "possible_lengths": [0, 1, 2]}
        status, body = self.call(
            "New maintenance pass over pending C1 is refused before clearance",
            "POST", f"/api/cycles/{cid}/passes", blocked_pass, "p4-blocked", 409,
        )
        self.check(body.get("error", {}).get("code") == "OCCUPIED_CELL",
                    "blocked by occupied-cell rule", body)
        self.check(any(x.get("session_id") == "S1-C1"
                       for x in body.get("error", {}).get("details", {}).get("conflicting_sessions", [])),
                    "error names S1-C1", body)

        # A disjoint, still-qualified area is not blocked by the pending C1 session.
        c4_payload = {"id": "S3-C4-DISJOINT", "cell_ids": ["C4"]}
        status, body = self.call(
            "Disjoint C4 area is opened normally while S1-C1 is pending",
            "POST", f"/api/cycles/{cid}/sessions", c4_payload, "open-c4-disjoint", 201,
            print_body=False,
        )
        self.check(status == 201, "disjoint C4 opening accepted", body)
        c4_session = body.get("session", {})
        c4_basis = c4_session.get("basis", [{}])[0] if c4_session.get("basis") else {}
        self.check(
            c4_session.get("status") == "active"
            and c4_session.get("id") == "S3-C4-DISJOINT"
            and c4_basis.get("possible_min_mm") == 70
            and c4_basis.get("possible_max_mm") == 70,
            "C4 session is active with stored basis 70 mm",
            c4_session,
        )

        # 11. Restore qualification with a second correction; status still pending.
        correction_2 = {
            "id": "R-CORRECT-P1C3-2",
            "cell_id": "C3",
            "value_mm": 110,
            "anchor_type": "pass",
            "anchor_pass_id": "P1",
            "replaces_reading_id": "R-CORRECT-P1C3-1",
        }
        status, body = self.call(
            "Correction #2 restores C1 qualification, but clearance has not happened",
            "POST", f"/api/cycles/{cid}/readings", correction_2, "correct-2", 201,
            print_body=False,
        )
        self.check(status == 201, "second correction accepted", body)
        r = self.ranges(body)
        self.check(r.get("C1", {}).get("min_mm") == 110 and r.get("C1", {}).get("max_mm") == 110,
                    "C1 is qualified again", r.get("C1"))
        s1_now = self.find_session(body, "S1-C1") or {}
        self.check(s1_now.get("status") == "pending_clearance",
                    "S1 remains pending after qualification recovers", s1_now)
        event_types = [e.get("event_type") for e in s1_now.get("events", [])]
        self.check("qualification_restored" in event_types,
                    "qualification restoration is audited", event_types)

        # New session and new pass still blocked while the pending session occupies C1.
        reopen_attempt = {"id": "S2-ATTEMPT", "cell_ids": ["C1"]}
        status, body = self.call(
            "Opening another C1 session before clearance is refused",
            "POST", f"/api/cycles/{cid}/sessions", reopen_attempt, "open-before-clear", 409,
            print_body=False,
        )
        self.check(body.get("error", {}).get("code") == "SESSION_OVERLAP",
                    "reopen blocked by uncleared S1", body)

        blocked_pass_2 = {"id": "P4-BLOCKED-2", "route": ["C1"], "delta_mm": 5, "length": 1}
        status, body = self.call(
            "Even with qualification restored, a maintenance pass over C1 is refused",
            "POST", f"/api/cycles/{cid}/passes", blocked_pass_2, "p4-blocked-2", 409,
            print_body=False,
        )
        self.check(body.get("error", {}).get("code") == "OCCUPIED_CELL",
                    "maintenance remains blocked until actual clearance", body)

        # 12. Operator confirms actual clearance.
        clear_payload = {"note": "值班员确认 C1 区域人员已撤离、实际清场完成"}
        status, body = self.call(
            "Confirm actual clearance of S1-C1",
            "POST", "/api/sessions/S1-C1/clear", clear_payload, "clear-s1", 200,
        )
        self.check(status == 200 and body.get("changed") is True, "S1 cleared", body)
        self.check(body.get("session", {}).get("status") == "cleared", "status cleared", body)

        # Replay the clearance request.
        status, replay_clear = self.client.call(
            "POST", "/api/sessions/S1-C1/clear", clear_payload, self.rid("clear-s1")
        )
        self.check(status == 200 and replay_clear.get("session", {}).get("status") == "cleared",
                    "clearance replay returns same result", replay_clear)
        self.check(replay_clear.get("replayed") is True, "clearance replay marked", replay_clear)

        # 13. Now maintenance may run and a new session may be opened separately.
        p4 = {"id": "P4-MAINTAIN", "route": ["C1", "C2"], "delta_mm": 5, "length": 2}
        status, body = self.call(
            "After clearance, register maintenance P4 over C1/C2",
            "POST", f"/api/cycles/{cid}/passes", p4, "p4-after-clear", 201,
            print_body=False,
        )
        self.check(status == 201, "P4 maintenance registered after clearance", body)
        r = self.ranges(body)
        self.check(r.get("C1") == {"cell_id": "C1", "min_mm": 115, "max_mm": 115},
                    "P4 raises C1 from 110 to 115", r.get("C1"))

        s2_payload = {"id": "S2-C1-REOPEN", "cell_ids": ["C1"]}
        status, body = self.call(
            "Open a new session S2 on C1 only after clearance and new maintenance",
            "POST", f"/api/cycles/{cid}/sessions", s2_payload, "open-s2", 201,
        )
        self.check(status == 201 and body.get("session", {}).get("status") == "active",
                    "new session S2 opened", body)
        basis = body.get("session", {}).get("basis", [])
        self.check(basis and basis[0].get("possible_max_mm") == 115,
                    "S2 basis uses post-maintenance range 115", basis)

        # Audit query for the original pending session.
        status, body = self.call(
            "Query S1 history: opening basis, pending reason and events",
            "GET", "/api/sessions/S1-C1", None, None, 200,
        )
        s1 = body.get("session", {})
        self.check(s1.get("status") == "cleared", "S1 query shows cleared", s1)
        self.check(bool(s1.get("pending_reason")), "S1 retains pending reason", s1)
        self.check(len(s1.get("events", [])) >= 4, "S1 retains full event history",
                    s1.get("events"))

        return cid

    def concurrency_check(self, cycle_id: str) -> None:
        print("\n" + "=" * 78)
        print("Concurrency check: simultaneous opens and clearance")
        print("=" * 78)
        concycle = f"CONC-{self.token}" if self.token else "CONC"
        payload = {
            "id": concycle,
            "name": "concurrency",
            "cells": [{"id": "C1", "initial_mm": 100, "open_min_mm": 0, "open_max_mm": 200}],
            "edges": [],
        }
        status, body = self.client.call("POST", "/api/cycles", payload, self.rid("conc-cycle"))
        self.check(status == 201, "concurrency cycle created", body)

        def open_once(index: int) -> tuple[int, dict[str, Any]]:
            return self.client.call(
                "POST", f"/api/cycles/{concycle}/sessions",
                {"cell_ids": ["C1"]}, self.rid(f"conc-open-{index}"),
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            open_results = list(pool.map(open_once, range(8)))
        successes = [item for item in open_results if item[0] == 201]
        conflicts = [item for item in open_results if item[0] == 409
                     and item[1].get("error", {}).get("code") == "SESSION_OVERLAP"]
        self.check(len(successes) == 1 and len(conflicts) == 7,
                    "eight concurrent opens: exactly one succeeds",
                    {"success": len(successes), "conflicts": len(conflicts)})
        session_id = successes[0][1]["session"]["id"]

        def clear_once(index: int) -> tuple[int, dict[str, Any]]:
            return self.client.call(
                "POST", f"/api/sessions/{session_id}/clear",
                {"note": f"concurrent clear {index}"}, self.rid(f"conc-clear-{index}"),
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            clear_results = list(pool.map(clear_once, range(8)))
        changed = [item for item in clear_results if item[1].get("changed") is True]
        already = [item for item in clear_results if item[1].get("changed") is False]
        self.check(len(clear_results) == 8 and len(changed) == 1 and len(already) == 7,
                    "eight concurrent clear confirmations: exactly one transition",
                    {"changed": len(changed), "already_cleared": len(already)})

        def pass_once(index: int) -> tuple[int, dict[str, Any]]:
            return self.client.call(
                "POST", f"/api/cycles/{concycle}/passes",
                {"route": ["C1"], "delta_mm": 1, "length": 1},
                self.rid(f"conc-pass-{index}"),
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            pass_results = list(pool.map(pass_once, range(8)))
        self.check(all(status == 201 for status, _ in pass_results),
                    "eight concurrent pass registrations all commit", pass_results[:2])
        status, body = self.client.get(f"/api/cycles/{concycle}")
        seqs = sorted(p["seq"] for p in body["cycle"]["passes"])
        self.check(seqs == list(range(1, 9)), "concurrent passes receive unique ordered seq", seqs)

        def reading_once(index: int) -> tuple[int, dict[str, Any]]:
            return self.client.call(
                "POST", f"/api/cycles/{concycle}/readings",
                {
                    "id": f"R-CONC-{index}",
                    "cell_id": "C1",
                    "value_mm": 100,
                    "anchor_type": "initial",
                },
                self.rid(f"conc-reading-{index}"),
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            reading_results = list(pool.map(reading_once, range(8)))
        self.check(all(status == 201 for status, _ in reading_results),
                    "eight concurrent late/initial readings all commit", reading_results[:2])

        def correct_target_once(index: int) -> tuple[int, dict[str, Any]]:
            return self.client.call(
                "POST", f"/api/cycles/{concycle}/readings",
                {
                    "id": f"R-CONC-CORR-{index}",
                    "cell_id": "C1",
                    "value_mm": 100,
                    "anchor_type": "initial",
                    "replaces_reading_id": "R-CONC-0",
                },
                self.rid(f"conc-correct-reading-{index}"),
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            correction_results = list(pool.map(correct_target_once, range(8)))
        correction_ok = [item for item in correction_results if item[0] == 201]
        correction_rejected = [
            item for item in correction_results
            if item[0] == 409 and item[1].get("error", {}).get("code") == "READING_NOT_ACTIVE"
        ]
        self.check(len(correction_ok) == 1 and len(correction_rejected) == 7,
                    "concurrent corrections to one active reading: one wins, seven reject",
                    {"accepted": len(correction_ok), "rejected": len(correction_rejected)})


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
        demo = Demo(client, fixed_ids=False)
    else:
        temp_dir = tempfile.TemporaryDirectory(prefix="ice-rink-demo-")
        db_path = Path(temp_dir.name) / "ledger.db"
        log_path = Path(temp_dir.name) / "server.log"
        port = free_port()
        client = HttpClient(f"http://127.0.0.1:{port}")
        proc = start_server(port, db_path, log_path)
        demo = Demo(client, fixed_ids=True)

    try:
        cid = demo.run_scenario()

        if proc is not None and log_path is not None:
            print("\n" + "=" * 78)
            print("Restart check: stop server and reopen the same SQLite database")
            print("=" * 78)
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=8)
            port = free_port()
            client = HttpClient(f"http://127.0.0.1:{port}")
            demo.client = client
            proc = start_server(port, db_path, log_path)  # type: ignore[possibly-undefined]
            status, body = client.get(f"/api/cycles/{cid}")
            demo.check(status == 200 and body["cycle"]["id"] == cid,
                        "cycle survives restart", body.get("cycle", {}).get("id"))
            session_statuses = {s["id"]: s["status"] for s in body["cycle"]["sessions"]}
            demo.check(
                session_statuses.get("S1-C1") == "cleared"
                and session_statuses.get("S2-C1-REOPEN") == "active"
                and session_statuses.get("S3-C4-DISJOINT") == "active",
                "session states survive restart (including disjoint C4)",
                session_statuses,
            )
            demo.check(len(body["cycle"]["passes"]) == 4, "four passes survive restart",
                        [p["id"] for p in body["cycle"]["passes"]])

        demo.concurrency_check(cid)
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if temp_dir is not None:
            temp_dir.cleanup()

    print("\n" + "=" * 78)
    if demo.failures:
        print(f"DEMO FAILED: {len(demo.failures)} check(s)")
        for failure in demo.failures:
            print(f" - {failure}")
        return 1
    print("ALL DEMO CHECKS PASSED")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
