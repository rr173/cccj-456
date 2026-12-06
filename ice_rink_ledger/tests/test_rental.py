#!/usr/bin/env python3
"""Offline tests for the skate-rental ledger: retention greedy, the three
showcase situations (overlapping options, rearrangement, overdue cascade
with priority recovery), pickup gates, returns/repair, clock, idempotency,
restart and concurrency."""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from rental import RentalService  # noqa: E402
from solver import LedgerError  # noqa: E402
from storage import Database  # noqa: E402


def shoe(sid: str, size: int | str, style: str) -> dict:
    return {"id": sid, "size": size, "style": style}


def option(size: int | str, style: str) -> dict:
    return {"size": size, "style": style}


class RentalServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="rental-test-")
        self.db_path = Path(self.tmp.name) / "rental.db"
        self.db = Database(str(self.db_path))
        self.svc = RentalService(self.db)
        self._rid = 0

    def tearDown(self) -> None:
        self.svc.close()
        self.tmp.cleanup()

    def rid(self, name: str) -> str:
        self._rid += 1
        return f"req-{name}-{self._rid}"

    def add_shoes(self, shoes: list[dict], name: str = "shoes") -> dict:
        result = self.svc.add_shoes(self.rid(name), {"shoes": shoes})
        self.assertEqual(result.status, 201)
        return result.body

    def advance(self, to: int, name: str = "clock") -> dict:
        result = self.svc.advance_clock(self.rid(name), {"to": to})
        self.assertEqual(result.status, 200)
        return result.body

    def create_order(self, order_id: str, start: int, end: int, members: list[dict],
                     name: str | None = None) -> dict:
        result = self.svc.create_order(
            self.rid(name or f"order-{order_id}"),
            {"id": order_id, "start": start, "end": end, "members": members},
        )
        self.assertEqual(result.status, 201, result.body)
        return result.body

    def get_order(self, order_id: str) -> dict:
        return self.svc.get_order(order_id).body["order"]

    def pickup(self, order_id: str, assignments: dict[str, str], name: str = "pickup") -> dict:
        result = self.svc.pickup_order(
            order_id, self.rid(name),
            {"assignments": [{"member_id": m, "shoe_id": s} for m, s in assignments.items()]},
        )
        self.assertEqual(result.status, 200, result.body)
        return result.body

    def return_shoe(self, shoe_id: str, *, needs_repair: bool = False,
                    name: str = "return") -> dict:
        result = self.svc.return_shoe(
            shoe_id, self.rid(name), {"needs_repair": needs_repair}
        )
        self.assertEqual(result.status, 200, result.body)
        return result.body

    # ------------------------------------------------------------ showcase 1

    def test_overlapping_member_options_get_distinct_shoes(self) -> None:
        self.add_shoes([
            shoe("A41", 41, "花样刀"), shoe("A42", 42, "花样刀"), shoe("A43", 43, "花样刀"),
        ])
        body = self.create_order(
            "RA1", 10, 20,
            [
                {"id": "M1", "options": [option(41, "花样刀"), option(42, "花样刀")]},
                {"id": "M2", "options": [option(41, "花样刀")]},
            ],
        )
        order = body["order"]
        self.assertEqual(order["status"], "committed")
        self.assertEqual(order["plan"], {"M1": "A42", "M2": "A41"})

        self.advance(10)
        body = self.pickup("RA1", {"M1": "A42", "M2": "A41"})
        picked = body["order"]
        self.assertEqual(picked["status"], "picked_up")
        self.assertEqual(
            {r["shoe_id"]: r["member_id"] for r in picked["returns"]},
            {"A42": "M1", "A41": "M2"},
        )
        # Re-pickup of the same order with a fresh request is a conflict.
        with self.assertRaises(LedgerError) as ctx:
            self.svc.pickup_order(
                "RA1", self.rid("repick"),
                {"assignments": [{"member_id": "M1", "shoe_id": "A42"},
                                 {"member_id": "M2", "shoe_id": "A41"}]},
            )
        self.assertEqual(ctx.exception.code, "ORDER_NOT_COMMITTED")

        # Per-shoe returns: one plain, one flagged for repair -> disabled.
        self.return_shoe("A41")
        body = self.return_shoe("A42", needs_repair=True)
        self.assertEqual(body["order"]["status"], "returned")
        shoe_a42 = next(s for s in body["shoes"] if s["id"] == "A42")
        self.assertEqual(shoe_a42["status"], "disabled")
        self.assertTrue(body["return"]["needs_repair"])

        # Repair finished -> available again; an un-lent shoe can be sent off.
        restored = self.svc.restore_shoe("A42", self.rid("restore"), {"reason": "修好"})
        self.assertEqual(restored.status, 200)
        self.assertTrue(restored.body["changed"])
        disabled = self.svc.disable_shoe("A43", self.rid("disable"), {"reason": "检修"})
        self.assertEqual(disabled.body["shoe"]["status"], "disabled")
        # Disabling a shoe that is currently lent is rejected.
        self.add_shoes([shoe("L1", 38, "球刀")])
        self.create_order("RL", 10, 15, [{"id": "M", "options": [option(38, "球刀")]}])
        self.pickup("RL", {"M": "L1"})
        with self.assertRaises(LedgerError) as ctx:
            self.svc.disable_shoe("L1", self.rid("disable-lent"), {})
        self.assertEqual(ctx.exception.code, "SHOE_IN_USE")

    # ------------------------------------------------------------ showcase 2

    def test_new_order_rearranges_unpicked_allocations(self) -> None:
        self.add_shoes([shoe(f"B{n}", n, "球刀") for n in range(40, 47)])
        b1 = self.create_order(
            "RB1", 30, 40,
            [
                {"id": "B1-M1", "options": [option(40, "球刀"), option(41, "球刀"), option(44, "球刀")]},
                {"id": "B1-M2", "options": [option(40, "球刀"), option(41, "球刀"), option(44, "球刀")]},
            ],
        )["order"]
        b2 = self.create_order(
            "RB2", 30, 40,
            [
                {"id": "B2-M1", "options": [option(41, "球刀"), option(42, "球刀"), option(45, "球刀")]},
                {"id": "B2-M2", "options": [option(42, "球刀"), option(43, "球刀"), option(45, "球刀")]},
            ],
        )["order"]
        self.assertEqual(b1["plan"], {"B1-M1": "B40", "B1-M2": "B41"})
        self.assertEqual(b2["plan"], {"B2-M1": "B42", "B2-M2": "B43"})

        b3 = self.create_order(
            "RB3", 30, 40,
            [
                {"id": "B3-M1", "options": [option(40, "球刀"), option(41, "球刀")]},
                {"id": "B3-M2", "options": [option(41, "球刀"), option(42, "球刀")]},
            ],
        )["order"]
        # The new order is retained and the old un-picked plans are reshuffled.
        self.assertEqual(b3["status"], "committed")
        self.assertEqual(b3["plan"], {"B3-M1": "B40", "B3-M2": "B42"})
        b1_after = self.get_order("RB1")
        b2_after = self.get_order("RB2")
        self.assertEqual(b1_after["plan"], {"B1-M1": "B41", "B1-M2": "B44"})
        self.assertEqual(b2_after["plan"], {"B2-M1": "B45", "B2-M2": "B43"})
        rearranged = [e["event_type"] for e in b1_after["events"]]
        self.assertIn("plan_rearranged", rearranged)

        # The rearranged plan is directly usable for pickup and keeps the rest.
        self.advance(30)
        body = self.pickup("RB1", b1_after["plan"])
        self.assertEqual(body["order"]["status"], "picked_up")
        next_plan = next(o for o in body["orders"] if o["id"] == "RB2")["plan"]
        self.assertEqual(next_plan, {"B2-M1": "B45", "B2-M2": "B43"})
        self.pickup("RB2", next_plan)
        b3_plan = next(o for o in self.svc.ledger().body["orders"] if o["id"] == "RB3")["plan"]
        self.assertEqual(b3_plan, {"B3-M1": "B40", "B3-M2": "B42"})
        self.pickup("RB3", b3_plan)
        # All six shoes are actually out on distinct members.
        ledger = self.svc.ledger().body
        active = {s["id"]: s["active_loan"] for s in ledger["shoes"] if s["active_loan"]}
        self.assertEqual(set(active), {"B40", "B41", "B42", "B43", "B44", "B45"})

    # ------------------------------------------------------------ showcase 3

    def test_overdue_cascade_partial_return_and_priority_recovery(self) -> None:
        self.add_shoes([shoe(f"C{n}", n, "速滑") for n in range(38, 44)])
        self.advance(50)
        early = self.create_order(
            "EARLY", 50, 60,
            [
                {"id": "E1", "options": [option(38, "速滑"), option(39, "速滑")]},
                {"id": "E2", "options": [option(38, "速滑")]},
            ],
        )["order"]
        self.assertEqual(early["plan"], {"E1": "C39", "E2": "C38"})
        self.pickup("EARLY", {"E1": "C39", "E2": "C38"})

        g1 = self.create_order(
            "G1", 80, 90,
            [
                {"id": "G1-M1", "options": [option(38, "速滑")]},
                {"id": "G1-M2", "options": [option(38, "速滑"), option(40, "速滑")]},
            ],
        )["order"]
        g2 = self.create_order(
            "G2", 80, 90,
            [
                {"id": "G2-M1", "options": [option(39, "速滑")]},
                {"id": "G2-M2", "options": [option(39, "速滑"), option(41, "速滑")]},
            ],
        )["order"]
        # Before the due moment the later slots may plan the overdue-group
        # shoes at the original return time.
        self.assertEqual(g1["status"], "committed")
        self.assertEqual(g2["status"], "committed")
        self.assertEqual(g1["plan"], {"G1-M1": "C38", "G1-M2": "C40"})
        self.assertEqual(g2["plan"], {"G2-M1": "C39", "G2-M2": "C41"})

        # Clock past the EARLY return moment with shoes still out: both shoes
        # become overdue and are removed from planning; G1/G2 both defer.
        body = self.advance(65)
        self.assertEqual(set(body["overdue_shoe_ids"]), {"C38", "C39"})
        self.assertEqual(body["retention"]["committed_order_ids"], [])
        self.assertEqual(body["retention"]["pending_order_ids"], ["G1", "G2"])
        self.assertEqual(self.get_order("G1")["status"], "pending_adjustment")
        self.assertEqual(self.get_order("G2")["status"], "pending_adjustment")
        with self.assertRaises(LedgerError) as ctx:
            self.svc.pickup_order("G1", self.rid("pickup-pending"),
                                  {"assignments": [{"member_id": "G1-M1", "shoe_id": "C38"},
                                                   {"member_id": "G1-M2", "shoe_id": "C40"}]})
        self.assertEqual(ctx.exception.code, "ORDER_PENDING_ADJUSTMENT")

        # Partial return (C38 only): the oldest pending group G1 is restored
        # in acceptance order; G2 still waits on overdue C39.
        self.advance(66)
        self.return_shoe("C38")
        g1_now = self.get_order("G1")
        g2_now = self.get_order("G2")
        self.assertEqual(g1_now["status"], "committed")
        self.assertEqual(g1_now["plan"], {"G1-M1": "C38", "G1-M2": "C40"})
        self.assertIn("commitment_restored", [e["event_type"] for e in g1_now["events"]])
        self.assertEqual(g2_now["status"], "pending_adjustment")

        # A later new order can be retained while the older G2 is still skipped.
        new = self.create_order(
            "NEW", 80, 90, [{"id": "N1", "options": [option(41, "速滑")]}]
        )["order"]
        self.assertEqual(new["status"], "committed")
        self.assertEqual(new["plan"], {"N1": "C41"})

        # Return the last overdue shoe: G2 (older than NEW) is restored and
        # takes C41; the newer NEW loses priority and becomes 待调剂.
        self.advance(67)
        body = self.return_shoe("C39")
        self.assertTrue(body["order_fully_returned"])
        self.assertEqual(body["order"]["status"], "returned")
        g2_after = self.get_order("G2")
        new_after = self.get_order("NEW")
        self.assertEqual(g2_after["status"], "committed")
        self.assertEqual(g2_after["plan"], {"G2-M1": "C39", "G2-M2": "C41"})
        self.assertIn("commitment_restored", [e["event_type"] for e in g2_after["events"]])
        self.assertEqual(new_after["status"], "pending_adjustment")

        # Adding another size-41 shoe (unique id, same attributes) lets the
        # deferred new order recover as well.
        self.add_shoes([shoe("C41X", 41, "速滑")], name="dup-shoe")
        new_recovered = self.get_order("NEW")
        self.assertEqual(new_recovered["status"], "committed")
        self.assertEqual(new_recovered["plan"], {"N1": "C41X"})

    # ------------------------------------------------------------- lifecycle

    def test_pickup_preference_violation_is_atomic(self) -> None:
        self.add_shoes([shoe("S1", 40, "花"), shoe("S2", 41, "花"),
                        shoe("W1", 40, "球")])
        self.create_order(
            "O1", 0, 10,
            [{"id": "A", "options": [option(40, "花"), option(41, "花")]},
             {"id": "B", "options": [option(40, "花")]}],
        )
        # Wrong style for member A -> 422, nothing is loaned and order stays.
        with self.assertRaises(LedgerError) as ctx:
            self.pickup("O1", {"A": "W1", "B": "S1"}, name="bad-choice")
        self.assertEqual(ctx.exception.code, "ASSIGNMENT_NOT_ACCEPTABLE")
        order = self.get_order("O1")
        self.assertEqual(order["status"], "committed")
        self.assertEqual(order["returns"], [])
        ledger = self.svc.ledger().body
        self.assertTrue(all(s["active_loan"] is None for s in ledger["shoes"]))
        # Duplicate shoe in the choice is rejected.
        with self.assertRaises(LedgerError) as ctx2:
            self.svc.pickup_order("O1", self.rid("dup-choice"),
                                  {"assignments": [{"member_id": "A", "shoe_id": "S1"},
                                                   {"member_id": "B", "shoe_id": "S1"}]})
        self.assertEqual(ctx2.exception.code, "ASSIGNMENT_NOT_ACCEPTABLE")
        # Valid choice.
        body = self.pickup("O1", {"A": "S2", "B": "S1"})
        self.assertEqual(body["order"]["status"], "picked_up")

    def test_pickup_outside_window_and_expiry_and_cancel(self) -> None:
        self.add_shoes([shoe("E1", 38, "花")])
        self.create_order("FUTURE", 20, 30,
                           [{"id": "M", "options": [option(38, "花")]}])
        self.advance(10)
        with self.assertRaises(LedgerError) as ctx:
            self.svc.pickup_order("FUTURE", self.rid("early-pickup"),
                                  {"assignments": [{"member_id": "M", "shoe_id": "E1"}]})
        self.assertEqual(ctx.exception.code, "PICKUP_NOT_STARTED")

        self.create_order("CANC", 40, 50,
                           [{"id": "M", "options": [option(38, "花")]}])
        canceled = self.svc.cancel_order("CANC", self.rid("cancel"), {"note": "团体改期"})
        self.assertEqual(canceled.status, 200)
        self.assertEqual(canceled.body["order"]["status"], "canceled")
        with self.assertRaises(LedgerError) as ctx2:
            self.svc.cancel_order("CANC", self.rid("cancel-again"), {})
        self.assertEqual(ctx2.exception.code, "ORDER_NOT_CANCELLABLE")

        self.advance(30)  # FUTURE end 30 <= clock -> expired
        expired = self.get_order("FUTURE")
        self.assertEqual(expired["status"], "expired")
        with self.assertRaises(LedgerError) as ctx3:
            self.svc.pickup_order("FUTURE", self.rid("pickup-expired"),
                                  {"assignments": [{"member_id": "M", "shoe_id": "E1"}]})
        self.assertEqual(ctx3.exception.code, "ORDER_NOT_COMMITTED")

        # Clock cannot move backwards.
        with self.assertRaises(LedgerError) as ctx4:
            self.svc.advance_clock(self.rid("back"), {"to": 5})
        self.assertEqual(ctx4.exception.code, "CLOCK_NOT_MONOTONIC")
        # A start in the past is rejected at creation.
        with self.assertRaises(LedgerError) as ctx5:
            self.svc.create_order(self.rid("past"),
                                  {"id": "PAST", "start": 1, "end": 2,
                                   "members": [{"id": "M", "options": [option(38, "花")]}]})
        self.assertEqual(ctx5.exception.code, "START_BEFORE_CLOCK")

    def test_return_unknown_and_double_return(self) -> None:
        self.add_shoes([shoe("R1", 38, "花")])
        self.create_order("RO", 0, 10, [{"id": "M", "options": [option(38, "花")]}])
        self.pickup("RO", {"M": "R1"})
        self.return_shoe("R1")
        with self.assertRaises(LedgerError) as ctx:
            self.svc.return_shoe("R1", self.rid("double-return"), {})
        self.assertEqual(ctx.exception.code, "SHOE_NOT_ON_LOAN")
        with self.assertRaises(LedgerError) as ctx2:
            self.svc.return_shoe("NOPE", self.rid("return-missing"), {})
        self.assertEqual(ctx2.exception.code, "SHOE_NOT_FOUND")

    def test_idempotency_replay_and_content_conflict(self) -> None:
        self.add_shoes([shoe("I1", 38, "花")])
        payload = {"id": "IDEM", "start": 0, "end": 10,
                   "members": [{"id": "M", "options": [option(38, "花")]}]}
        first = self.svc.create_order("req-rental-idem", payload)
        self.assertEqual(first.status, 201)
        replay = self.svc.create_order("req-rental-idem", payload)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.body, first.body)
        changed = dict(payload)
        changed["end"] = 11
        with self.assertRaises(LedgerError) as ctx:
            self.svc.create_order("req-rental-idem", changed)
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")

        # Replay of a successful clock advance returns the original result.
        adv1 = self.svc.advance_clock("req-clk", {"to": 5})
        adv2 = self.svc.advance_clock("req-clk", {"to": 5})
        self.assertTrue(adv2.replayed)
        self.assertEqual(adv2.body["clock"], adv1.body["clock"])

    def test_restart_persistence(self) -> None:
        self.add_shoes([shoe("P1", 38, "花"), shoe("P2", 39, "花")])
        self.advance(0)
        self.create_order("PO", 0, 20,
                          [{"id": "M1", "options": [option(38, "花")]},
                           {"id": "M2", "options": [option(39, "花")]}])
        self.pickup("PO", {"M1": "P1", "M2": "P2"})
        self.return_shoe("P1")
        self.return_shoe("P2", needs_repair=True)
        self.advance(30)

        self.svc.close()
        db2 = Database(str(self.db_path))
        restarted = RentalService(db2)
        snap = restarted.ledger().body
        self.assertEqual(snap["clock"], 30)
        order = next(o for o in snap["orders"] if o["id"] == "PO")
        self.assertEqual(order["status"], "returned")
        self.assertEqual(len(order["returns"]), 2)
        p2 = next(s for s in snap["shoes"] if s["id"] == "P2")
        self.assertEqual(p2["status"], "disabled")
        # A deferred order created before restart stays deferred and can
        # recover after the repaired shoe is restored.
        restarted.add_shoes("req-restart-add", {"shoes": [shoe("P3", 40, "花")]})
        restarted.create_order(
            "req-restart-order",
            {"id": "PEND", "start": 40, "end": 50,
             "members": [{"id": "M", "options": [option(39, "花")]}]},
        )
        pend = restarted.get_order("PEND").body["order"]
        # P2 is disabled (repair), so size 39 is unavailable -> deferred.
        self.assertEqual(pend["status"], "pending_adjustment")
        restarted.restore_shoe("P2", "req-restore", {})
        pend2 = restarted.get_order("PEND").body["order"]
        self.assertEqual(pend2["status"], "committed")
        self.assertEqual(pend2["plan"], {"M": "P2"})

    def test_concurrent_orders_greedy_priority_is_serializable(self) -> None:
        self.add_shoes([shoe("CONC", 39, "并发刀")])
        payload = {
            "start": 100, "end": 110,
            "members": [{"id": "M", "options": [option(39, "并发刀")]}],
        }

        def create_one(index: int) -> str:
            result = self.svc.create_order(f"conc-req-{index}", {**payload, "id": f"CO-{index}"})
            return result.body["order"]["status"]

        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(create_one, range(8)))
        committed = [i for i, status in enumerate(statuses) if status == "committed"]
        pending = [i for i, status in enumerate(statuses) if status == "pending_adjustment"]
        self.assertEqual(len(committed), 1, statuses)
        self.assertEqual(len(pending), 7, statuses)

        ledger = self.svc.ledger().body
        winner_id = ledger["retention"]["committed_order_ids"][0]
        winner_seq = next(o["accept_seq"] for o in ledger["orders"] if o["id"] == winner_id)
        # The winner is the earliest accepted among the eight.
        conc_seqs = {o["id"]: o["accept_seq"] for o in ledger["orders"] if o["id"].startswith("CO-")}
        self.assertEqual(winner_seq, min(conc_seqs.values()))

        # Concurrent pickup attempts: exactly one transition.
        self.advance(100)
        plan = next(o["plan"] for o in ledger["orders"] if o["id"] == winner_id)

        def pickup_one(index: int) -> int:
            try:
                self.svc.pickup_order(
                    winner_id, f"conc-pickup-{index}",
                    {"assignments": [{"member_id": "M", "shoe_id": plan["M"]}]},
                )
                return 200
            except LedgerError as exc:
                return exc.status

        with ThreadPoolExecutor(max_workers=8) as pool:
            codes = list(pool.map(pickup_one, range(8)))
        self.assertEqual(codes.count(200), 1, codes)
        self.assertEqual(codes.count(409), 7, codes)

        # Concurrent returns of the same shoe: exactly one closes the loan.
        def return_one(index: int) -> int:
            try:
                self.svc.return_shoe("CONC", f"conc-return-{index}", {})
                return 200
            except LedgerError as exc:
                return exc.status

        with ThreadPoolExecutor(max_workers=8) as pool:
            codes = list(pool.map(return_one, range(8)))
        self.assertEqual(codes.count(200), 1, codes)
        self.assertEqual(codes.count(409), 7, codes)

    def test_concurrent_clock_deltas_accumulate(self) -> None:
        def advance_one(index: int) -> int:
            result = self.svc.advance_clock(f"clk-delta-{index}", {"delta": 1})
            return result.body["clock"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            clocks = list(pool.map(advance_one, range(4)))
        self.assertEqual(sorted(clocks), [1, 2, 3, 4])
        self.assertEqual(self.svc.ledger().body["clock"], 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
