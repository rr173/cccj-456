#!/usr/bin/env python3
"""Fast offline tests for persistence, atomic rejection and core rules."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from service import LedgerService  # noqa: E402
from solver import LedgerError  # noqa: E402


class LedgerServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ice-ledger-test-")
        self.db_path = Path(self.tmp.name) / "test.db"
        self.service = LedgerService(str(self.db_path))

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def create_cycle(
        self,
        cycle_id: str = "T",
        cells: list[dict] | None = None,
        edges: list[list[str]] | None = None,
    ) -> None:
        if cells is None:
            cells = [
                {"id": "C1", "initial_mm": 100, "open_min_mm": 0, "open_max_mm": 200},
                {"id": "C2", "initial_mm": 100, "open_min_mm": 0, "open_max_mm": 200},
            ]
        if edges is None:
            cell_ids = {cell["id"] for cell in cells}
            edges = [["C1", "C2"]] if {"C1", "C2"} <= cell_ids else []
        self.service.create_cycle(
            f"req-create-{cycle_id}",
            {"id": cycle_id, "cells": cells, "edges": edges},
        )

    def test_infeasible_reading_is_rolled_back(self) -> None:
        self.create_cycle()
        # A -120 mm pass makes every non-empty prefix negative at its first
        # visited cell; only the empty-prefix world remains valid.
        self.service.register_pass(
            "T",
            "req-p1",
            {"id": "P1", "route": ["C1", "C2"], "delta_mm": -120,
             "possible_lengths": [0, 1, 2]},
        )

        with self.assertRaises(LedgerError) as ctx:
            self.service.submit_reading(
                "T",
                "req-bad-reading",
                {"id": "R-BAD", "cell_id": "C1", "value_mm": 80,
                 "anchor_type": "pass", "anchor_pass_id": "P1"},
            )
        self.assertEqual(ctx.exception.code, "INFEASIBLE_SUBMISSION")
        self.assertEqual(ctx.exception.status, 422)

        cycle = self.service.get_cycle("T").body["cycle"]
        self.assertEqual(cycle["readings"], [])
        self.assertEqual(len(cycle["passes"]), 1)
        thickness = self.service.thickness("T").body
        raw_ranges = thickness["ranges"]
        ranges = raw_ranges if isinstance(raw_ranges, dict) else {
            item["cell_id"]: item for item in raw_ranges
        }
        self.assertEqual(ranges["C1"], {"cell_id": "C1", "min_mm": 100, "max_mm": 100})
        self.assertEqual(ranges["C2"], {"cell_id": "C2", "min_mm": 100, "max_mm": 100})

    def test_valid_reading_and_replacement_chain(self) -> None:
        self.create_cycle()
        self.service.register_pass(
            "T", "req-p1",
            {"id": "P1", "route": ["C1", "C2"], "delta_mm": 10, "length": 2},
        )
        first = self.service.submit_reading(
            "T", "req-r1",
            {"id": "R1", "cell_id": "C1", "value_mm": 110,
             "anchor_type": "pass", "anchor_pass_id": "P1"},
        )
        self.assertEqual(first.status, 201)

        replacement = self.service.submit_reading(
            "T", "req-r2",
            {"id": "R2", "cell_id": "C1", "value_mm": 110,
             "anchor_type": "pass", "anchor_pass_id": "P1",
             "replaces_reading_id": "R1"},
        )
        self.assertEqual(replacement.status, 201)
        cycle = self.service.get_cycle("T").body["cycle"]
        statuses = {r["id"]: r["status"] for r in cycle["readings"]}
        self.assertEqual(statuses, {"R1": "superseded", "R2": "active"})

        with self.assertRaises(LedgerError) as ctx:
            self.service.submit_reading(
                "T", "req-r3",
                {"id": "R3", "cell_id": "C1", "value_mm": 999,
                 "anchor_type": "pass", "anchor_pass_id": "P1",
                 "replaces_reading_id": "R2"},
            )
        self.assertEqual(ctx.exception.code, "INFEASIBLE_SUBMISSION")
        cycle = self.service.get_cycle("T").body["cycle"]
        statuses = {r["id"]: r["status"] for r in cycle["readings"]}
        self.assertEqual(statuses, {"R1": "superseded", "R2": "active"})
        self.assertNotIn("R3", statuses)

    def test_at_most_five_ambiguous_passes(self) -> None:
        self.create_cycle(
            "LIMIT",
            [{"id": "C1", "initial_mm": 100, "open_min_mm": 0, "open_max_mm": 200}],
        )
        for index in range(5):
            result = self.service.register_pass(
                "LIMIT", f"req-amb-{index}",
                {"id": f"PA{index}", "route": ["C1"], "delta_mm": 0,
                 "possible_lengths": [0, 1]},
            )
            self.assertEqual(result.status, 201)

        with self.assertRaises(LedgerError) as ctx:
            self.service.register_pass(
                "LIMIT", "req-amb-5",
                {"id": "PA5", "route": ["C1"], "delta_mm": 0,
                 "possible_lengths": [0, 1]},
            )
        self.assertEqual(ctx.exception.code, "AMBIGUOUS_PASS_LIMIT")

    def test_idempotency_replay_and_content_conflict(self) -> None:
        payload = {
            "id": "IDEM",
            "cells": [{"id": "C1", "initial_mm": 1, "open_min_mm": 0, "open_max_mm": 10}],
        }
        first = self.service.create_cycle("req-idem", payload)
        self.assertEqual(first.status, 201)
        replay = self.service.create_cycle("req-idem", payload)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.body, first.body)

        changed = dict(payload)
        changed["name"] = "different"
        with self.assertRaises(LedgerError) as ctx:
            self.service.create_cycle("req-idem", changed)
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_session_lifecycle_and_restart(self) -> None:
        self.create_cycle()
        opened = self.service.open_session(
            "T", "req-open", {"id": "S1", "cell_ids": ["C1"]}
        )
        self.assertEqual(opened.status, 201)
        self.assertEqual(opened.body["session"]["status"], "active")

        # A new overlapping session is rejected.
        with self.assertRaises(LedgerError) as ctx:
            self.service.open_session("T", "req-open2", {"id": "S2", "cell_ids": ["C1", "C2"]})
        self.assertEqual(ctx.exception.code, "SESSION_OVERLAP")

        # A pass that may enter occupied C1 is rejected.
        with self.assertRaises(LedgerError) as ctx:
            self.service.register_pass(
                "T", "req-maintain-blocked",
                {"id": "P9", "route": ["C1"], "delta_mm": 1, "length": 1},
            )
        self.assertEqual(ctx.exception.code, "OCCUPIED_CELL")

        cleared = self.service.clear_session("S1", "req-clear", {"note": "done"})
        self.assertEqual(cleared.status, 200)
        self.assertTrue(cleared.body["changed"])

        # Reopen the database from a new service instance, as after restart.
        restarted = LedgerService(str(self.db_path))
        try:
            cycle = restarted.get_cycle("T").body["cycle"]
            self.assertEqual([s["id"] for s in cycle["sessions"]], ["S1"])
            self.assertEqual(cycle["sessions"][0]["status"], "cleared")
            allowed = restarted.register_pass(
                "T", "req-after-clear",
                {"id": "P9", "route": ["C1"], "delta_mm": 1, "length": 1},
            )
            self.assertEqual(allowed.status, 201)
            reopened = restarted.open_session(
                "T", "req-reopen", {"id": "S3", "cell_ids": ["C1"]}
            )
            self.assertEqual(reopened.status, 201)
        finally:
            restarted.close()

    def test_non_adjacent_route_rejected(self) -> None:
        self.create_cycle()
        with self.assertRaises(LedgerError) as ctx:
            self.service.register_pass(
                "T", "req-duplicate-route",
                {"id": "P-BAD", "route": ["C1", "C2", "C1"], "delta_mm": 1, "length": 2},
            )
        self.assertEqual(ctx.exception.code, "VALIDATION_ERROR")

        self.service.create_cycle(
            "req-create-edge",
            {
                "id": "EDGE",
                "cells": [
                    {"id": "C1", "initial_mm": 10, "open_min_mm": 0, "open_max_mm": 20},
                    {"id": "C2", "initial_mm": 10, "open_min_mm": 0, "open_max_mm": 20},
                    {"id": "C3", "initial_mm": 10, "open_min_mm": 0, "open_max_mm": 20},
                ],
                "edges": [["C1", "C2"]],
            },
        )
        with self.assertRaises(LedgerError) as ctx:
            self.service.register_pass(
                "EDGE", "req-edge-gap",
                {"id": "PE", "route": ["C2", "C3"], "delta_mm": 1, "length": 1},
            )
        self.assertEqual(ctx.exception.code, "ROUTE_NOT_ADJACENT")


if __name__ == "__main__":
    unittest.main(verbosity=2)
