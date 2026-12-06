#!/usr/bin/env python3
"""门岗交接台账（中心侧）的离线规则测试。"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from gate_ledger import GateLedgerService  # noqa: E402
from service import LedgerService  # noqa: E402
from solver import LedgerError  # noqa: E402
from storage import Database  # noqa: E402


def entry(record_id: str, gate: str, ticket: str, receipt: str | None = None,
          ts: str = "2026-01-01T10:00:00+00:00") -> dict:
    return {
        "record_id": record_id,
        "session_id": "S1",
        "gate_id": gate,
        "ticket_no": ticket,
        "receipt_id": receipt or record_id,
        "ts": ts,
    }


def exit_(record_id: str, gate: str, receipt: str,
          ts: str = "2026-01-01T11:00:00+00:00") -> dict:
    return {
        "record_id": record_id,
        "session_id": "S1",
        "gate_id": gate,
        "receipt_id": receipt,
        "ts": ts,
    }


def seal(gate: str, record_ids: list[str], seal_id: str = "SEAL-1") -> dict:
    ids_hash = hashlib.sha256(",".join(sorted(record_ids)).encode()).hexdigest()
    return {
        "seal_id": seal_id,
        "session_id": "S1",
        "gate_id": gate,
        "entry_count": len(record_ids),
        "ids_hash": ids_hash,
        "sealed_at": "2026-01-01T12:00:00+00:00",
    }


class GateLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ice-gate-test-")
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = Database(self.db_path)
        self.ledger = LedgerService(str(self.db_path), db=self.db)
        self.gates = GateLedgerService(self.db)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # ------------------------------------------------------------- helpers

    def make_cycle(self, open_min: int = 0, open_max: int = 200) -> None:
        self.ledger.create_cycle(
            "req-cycle",
            {"id": "T", "cells": [
                {"id": "C1", "initial_mm": 100,
                 "open_min_mm": open_min, "open_max_mm": open_max},
            ]},
        )

    def open_session(self, session_id: str = "S1", max_occupancy: int | None = 3,
                     request_id: str | None = None) -> None:
        payload: dict = {"id": session_id, "cell_ids": ["C1"]}
        if max_occupancy is not None:
            payload["gate_ledger"] = {"max_occupancy": max_occupancy}
        result = self.ledger.open_session(
            "T", request_id or f"req-open-{session_id}", payload
        )
        assert result.status == 201, result.body

    def grant(self, gate: str, amount: int, tickets: list[str],
              request_id: str | None = None) -> dict:
        return self.gates.grant_quota(
            "S1", request_id or f"req-grant-{gate}-{amount}-{len(tickets)}",
            {"gate_id": gate, "amount": amount, "tickets": tickets},
        ).body

    def upload(self, gate: str, entries: list | None = None,
               exits: list | None = None, seal_doc: dict | None = None,
               request_id: str | None = None) -> dict:
        return self.gates.upload_records(
            "S1", request_id or f"req-up-{gate}-{hashlib.md5(repr([entries, exits, seal_doc]).encode()).hexdigest()[:10]}",
            {"gate_id": gate, "entries": entries or [],
             "exits": exits or [], "seal": seal_doc},
        ).body

    def status(self) -> dict:
        return self.gates.gate_status("S1").body

    # ------------------------------------------------------------- tests

    def test_grant_capacity_ticket_uniqueness_and_idempotency(self) -> None:
        self.make_cycle()
        self.open_session(max_occupancy=2)
        body = self.grant("A", 2, ["T1", "T2"], "req-g1")
        self.assertEqual(body["issuable_now"], 0)

        # 容量不变量：已核实在场 + 已发额度留位 + 新发 <= 上限
        with self.assertRaises(LedgerError) as ctx:
            self.grant("B", 1, ["T3"], "req-g2")
        self.assertEqual(ctx.exception.code, "QUOTA_CAPACITY_EXCEEDED")

        # 每张票只归一个入口
        with self.assertRaises(LedgerError) as ctx:
            self.grant("B", 1, ["T1"], "req-g3")
        self.assertEqual(ctx.exception.code, "TICKET_ALREADY_ASSIGNED")

        # 同一成功请求重送取回原结果；同号不同内容拒绝
        replay = self.gates.grant_quota(
            "S1", "req-g1", {"gate_id": "A", "amount": 2, "tickets": ["T1", "T2"]}
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.body["grant"]["grant_id"], body["grant"]["grant_id"])
        with self.assertRaises(LedgerError) as ctx:
            self.gates.grant_quota(
                "S1", "req-g1", {"gate_id": "A", "amount": 1, "tickets": []}
            )
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")

        # 中心视图：A 的 2 个额度全部留位，可发名额为 0
        view = self.status()
        self.assertEqual(view["gates"]["A"]["outstanding"], 2)
        self.assertEqual(view["issuable_now"], 0)

    def test_gate_ledger_not_enabled_rejected(self) -> None:
        self.make_cycle()
        self.open_session(max_occupancy=None)  # 不启用门岗台账
        with self.assertRaises(LedgerError) as ctx:
            self.gates.grant_quota(
                "S1", "req-x", {"gate_id": "A", "amount": 1, "tickets": []}
            )
        self.assertEqual(ctx.exception.code, "GATE_LEDGER_NOT_ENABLED")

    def test_exit_before_entry_settles_and_releases_one_slot(self) -> None:
        self.make_cycle()
        self.open_session(max_occupancy=2)
        self.grant("A", 2, ["T1", "T2"], "req-g1")

        # 离场先于进场到达中心：挂起，不释放名额
        body = self.upload("A", exits=[exit_("X1", "B", "R1")], request_id="req-u1")
        self.assertEqual(body["results"]["exits"]["X1"], "accepted_pending")
        view = self.status()
        self.assertEqual(view["pending_exits"], 1)
        self.assertEqual(view["issuable_now"], 0)

        # 对应进场到达后结清，一次进场只释放一个名额
        body = self.upload("A", entries=[entry("E1", "A", "T1", "R1")],
                           request_id="req-u2")
        self.assertEqual(body["results"]["entries"]["E1"], "accepted_settled")
        view = self.status()
        self.assertEqual(view["verified_present"], 0)
        self.assertEqual(view["pending_exits"], 0)
        self.assertEqual(view["issuable_now"], 1)  # 2 - 0在场 - 1未消耗额度

        # 同一凭条的第二条离场被拒：一次进场只释放一个名额
        body = self.upload("B", exits=[exit_("X2", "B", "R1")], request_id="req-u3")
        self.assertEqual(body["results"]["exits"]["X2"], "rejected:duplicate_exit")

    def test_record_dedup_and_content_conflict(self) -> None:
        self.make_cycle()
        self.open_session(max_occupancy=3)
        self.grant("A", 2, ["T1", "T2"], "req-g1")
        record = entry("E1", "A", "T1", "R1")
        body = self.upload("A", entries=[record], request_id="req-u1")
        self.assertEqual(body["results"]["entries"]["E1"], "accepted")

        # 相同记录重传只记一次
        body = self.upload("A", entries=[record], request_id="req-u2")
        self.assertEqual(body["results"]["entries"]["E1"], "duplicate")
        self.assertEqual(self.status()["verified_present"], 1)

        # 同一记录编号改了内容须拒绝
        tampered = dict(record, ticket_no="T2")
        body = self.upload("A", entries=[tampered], request_id="req-u3")
        self.assertEqual(body["results"]["entries"]["E1"],
                         "rejected:content_conflict")

        # 每张票只能进场一次（不同记录编号、同一票）
        body = self.upload("A", entries=[entry("E2", "A", "T1", "R2")],
                           request_id="req-u4")
        self.assertEqual(body["results"]["entries"]["E2"],
                         "rejected:ticket_already_entered")

        # 同一成功请求重送取回原结果
        replay = self.gates.upload_records(
            "S1", "req-u1",
            {"gate_id": "A", "entries": [record], "exits": [], "seal": None},
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.body["results"]["entries"]["E1"], "accepted")

    def test_seal_reclaim_out_of_order(self) -> None:
        self.make_cycle()
        self.open_session(max_occupancy=2)
        self.grant("A", 2, ["T1", "T2"], "req-g1")

        # 停用确认（封存单）先于记录到达：等记录齐全才回收
        body = self.upload("A", seal_doc=seal("A", ["E1"]), request_id="req-u1")
        self.assertEqual(body["results"]["seal"], "accepted_pending_records")
        self.assertFalse(self.status()["gates"]["A"]["reclaimed"])

        # 封存前的进场记录到齐后回收，未用额度退回可发名额
        body = self.upload("A", entries=[entry("E1", "A", "T1", "R1")],
                           request_id="req-u2")
        self.assertEqual(body["results"]["entries"]["E1"], "accepted")
        view = self.status()
        self.assertTrue(view["gates"]["A"]["reclaimed"])
        self.assertEqual(view["gates"]["A"]["outstanding"], 0)
        self.assertEqual(view["issuable_now"], 1)  # 2 - 1在场 - 0留位

        # 封存单重传只记一次；内容变更拒绝
        body = self.upload("A", seal_doc=seal("A", ["E1"]), request_id="req-u3")
        self.assertEqual(body["results"]["seal"], "duplicate")
        body = self.upload("A", seal_doc=seal("A", ["E1", "E2"], "SEAL-9"),
                           request_id="req-u4")
        self.assertEqual(body["results"]["seal"], "rejected:seal_conflict")

    def test_clear_blocked_until_handover_complete(self) -> None:
        self.make_cycle()
        self.open_session(max_occupancy=1)
        self.grant("A", 1, ["T1"], "req-g1")
        self.upload("A", entries=[entry("E1", "A", "T1", "R1")], request_id="req-u1")

        # 有门岗未交接/仍有在场：原清场入口拒绝
        with self.assertRaises(LedgerError) as ctx:
            self.ledger.clear_session("S1", "req-clear-1", {})
        self.assertEqual(ctx.exception.code, "GATE_HANDOVER_INCOMPLETE")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.details["gates_not_handed_over"], ["A"])
        self.assertEqual(ctx.exception.details["verified_present"], 1)

        # 离场结清 + 封存记录齐全 → 交接完成 → 允许清场
        self.upload("B", exits=[exit_("X1", "B", "R1")], request_id="req-u2")
        self.upload("A", seal_doc=seal("A", ["E1"]), request_id="req-u3")
        self.assertTrue(self.status()["handover_complete"])
        result = self.ledger.clear_session("S1", "req-clear-2", {})
        self.assertTrue(result.body["changed"])

    def test_plain_session_uses_original_rules(self) -> None:
        self.make_cycle()
        self.open_session(max_occupancy=None)  # 未启用门岗台账
        result = self.ledger.clear_session("S1", "req-clear-plain", {})
        self.assertTrue(result.body["changed"])

    def test_pending_clearance_stops_issuing_but_keeps_offline_quota(self) -> None:
        # C1 开放区间 [90,110]；P1 可能走 0/1 格（+25），读数先钉住 0 格
        self.make_cycle(open_min=90, open_max=110)
        self.ledger.register_pass(
            "T", "req-p1",
            {"id": "P1", "route": ["C1"], "delta_mm": 25,
             "possible_lengths": [0, 1]},
        )
        self.ledger.submit_reading(
            "T", "req-r1",
            {"id": "R1", "cell_id": "C1", "value_mm": 100,
             "anchor_type": "pass", "anchor_pass_id": "P1"},
        )
        self.open_session(max_occupancy=2)
        self.grant("A", 2, ["T1", "T2"], "req-g1")

        # 订正读数迫使 P1 走 1 格：C1=125 超出区间 → 待清场
        result = self.ledger.submit_reading(
            "T", "req-r2",
            {"id": "R2", "cell_id": "C1", "value_mm": 125,
             "anchor_type": "pass", "anchor_pass_id": "P1",
             "replaces_reading_id": "R1"},
        )
        self.assertIn("S1", result.body["affected_session_ids"])

        # 立即停发；已下发给断网门岗的额度不自动收回
        with self.assertRaises(LedgerError) as ctx:
            self.grant("A", 1, ["T3"], "req-g2")
        self.assertEqual(ctx.exception.code, "QUOTA_ISSUING_STOPPED")
        view = self.status()
        self.assertEqual(view["session_status"], "pending_clearance")
        self.assertEqual(view["gates"]["A"]["outstanding"], 2)
        self.assertEqual(view["issuable_now"], 0)

        # 断网门岗此前收到的额度仍按实际回传交接
        body = self.upload("A", entries=[entry("E1", "A", "T1", "R1")],
                           request_id="req-u1")
        self.assertEqual(body["results"]["entries"]["E1"], "accepted")
        self.assertEqual(self.status()["verified_present"], 1)

        # 交接完成后才允许清场
        self.upload("A", exits=[exit_("X1", "A", "R1")], request_id="req-u2")
        self.upload("A", seal_doc=seal("A", ["E1"]), request_id="req-u3")
        result = self.ledger.clear_session("S1", "req-clear", {})
        self.assertTrue(result.body["changed"])

    def test_restart_persistence(self) -> None:
        self.make_cycle()
        self.open_session(max_occupancy=2)
        self.grant("A", 2, ["T1", "T2"], "req-g1")
        self.upload("A", entries=[entry("E1", "A", "T1", "R1")], request_id="req-u1")

        # 用同一数据库文件重建服务（模拟重启）
        db2 = Database(self.db_path)
        ledger2 = LedgerService(str(self.db_path), db=db2)
        gates2 = GateLedgerService(db2)
        view = gates2.gate_status("S1").body
        self.assertEqual(view["verified_present"], 1)
        self.assertEqual(view["gates"]["A"]["outstanding"], 1)

        # 请求号结果仍可重放
        replay = gates2.grant_quota(
            "S1", "req-g1", {"gate_id": "A", "amount": 2, "tickets": ["T1", "T2"]}
        )
        self.assertTrue(replay.replayed)
        with self.assertRaises(LedgerError):
            ledger2.clear_session("S1", "req-clear", {})


if __name__ == "__main__":
    unittest.main()
