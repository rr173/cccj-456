#!/usr/bin/env python3
"""预付票原路退费台账的离线规则测试。

覆盖：
- 登记校验（分摊合计恰好等于实收、凭据唯一、一付款一订单、一场次一票号一次）；
- 票的四种状态与三条可退条件、已核实进场不可退、门岗待确认；
- 退款行状态机（待确认/明确失败/已退款）、丢回复后对账确认、失败重试；
- 同票并发催办的严格一次（稳定退款号）；
- 中心服务重建（等价重启）后状态与分摊不变；
- 真实 payment.py 子进程：幂等、拒绝、丢回复落账、实收上限、重启持久化。
"""

from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from gate_ledger import GateLedgerService  # noqa: E402
from refund import (  # noqa: E402
    PaymentError,
    PaymentHttpClient,
    RefundService,
    TICKET_GATE_PENDING,
    TICKET_REFUNDABLE,
    TICKET_USED,
)
from service import LedgerService, Result  # noqa: E402
from solver import LedgerError  # noqa: E402
from storage import Database, canonical_json  # noqa: E402


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def http_json(method: str, url: str, payload: dict | None = None,
               timeout: float = 10.0):
    data = canonical_json(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


class FakePaymentClient:
    """支付端的进程内等价模拟：稳定 refund_id 幂等 + 故障脚本 + 传输故障。"""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.payments: dict[str, dict] = {}
        self.faults: dict[str, list] = {}
        self.refund_calls: list[tuple[str, str, int]] = []
        self.transport_fail_next = 0

    def add_payment(self, credential: str, received_cents: int) -> None:
        with self.lock:
            self.payments[credential] = {
                "credential": credential,
                "received_cents": received_cents,
                "refunded_cents": 0,
                "refunds": {},
            }

    def set_fault(self, credential: str, mode: str, times: int = 1) -> None:
        with self.lock:
            self.faults[credential] = [mode, times]

    def _view(self, p: dict) -> dict:
        return {
            "credential": p["credential"],
            "received_cents": p["received_cents"],
            "refunded_cents": p["refunded_cents"],
            "remaining_refundable_cents": p["received_cents"] - p["refunded_cents"],
            "refunds": [dict(r) for r in p["refunds"].values()],
        }

    def get_payment(self, credential: str) -> dict:
        with self.lock:
            p = self.payments.get(credential)
            if p is None:
                raise PaymentError("PAYMENT_NOT_FOUND", f"unknown {credential}", status=404)
            return self._view(p)

    def refund(self, credential: str, refund_id: str, amount_cents: int) -> dict:
        with self.lock:
            self.refund_calls.append((credential, refund_id, amount_cents))
            p = self.payments.get(credential)
            if p is None:
                raise PaymentError("PAYMENT_NOT_FOUND", f"unknown {credential}", status=404)
            if refund_id in p["refunds"]:
                rec = p["refunds"][refund_id]
                if rec["amount_cents"] != amount_cents:
                    raise PaymentError("IDEMPOTENCY_CONFLICT", "amount mismatch", status=409)
                return {"refund": dict(rec), "payment": self._view(p), "replayed": True}

            if self.transport_fail_next > 0:
                self.transport_fail_next -= 1
                raise PaymentError("PAYMENT_UNREACHABLE", "simulated timeout/disconnect",
                                   status=502)

            fault = self.faults.get(credential)
            mode = None
            if fault and fault[0] != "none" and fault[1] > 0:
                mode = fault[0]
                fault[1] -= 1

            if mode == "reject":
                raise PaymentError("REFUND_DECLINED", "simulated explicit refusal",
                                   status=409, details={"refund_id": refund_id})

            if p["refunded_cents"] + amount_cents > p["received_cents"]:
                raise PaymentError("REFUND_EXCEEDS_RECEIVED", "cap", status=409)

            rec = {"refund_id": refund_id, "amount_cents": amount_cents,
                   "status": "succeeded", "created_at": "2026-12-06T10:00:00+00:00",
                   "settled_at": "2026-12-06T10:00:01+00:00"}
            p["refunds"][refund_id] = rec
            p["refunded_cents"] += amount_cents

            if mode == "drop_reply":
                # 钱已落账，但回复丢失（等价于真实 payment.py 的直接挂断）。
                raise PaymentError(
                    "PAYMENT_UNREACHABLE",
                    "connection closed without response after the refund was committed",
                    status=502, details={"reason": "RemoteDisconnected"},
                )
            return {"refund": dict(rec), "payment": self._view(p), "replayed": False}


class RefundRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ice-refund-test-")
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = Database(self.db_path)
        self.ledger = LedgerService(str(self.db_path), db=self.db)
        self.gates = GateLedgerService(self.db)
        self.pay = FakePaymentClient()
        self.refunds = RefundService(self.db, self.pay)
        self._seq = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def rid(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    # ------------------------------------------------------------- fixtures

    def open_gated_session(self, sid: str = "S1", max_occupancy: int = 20) -> None:
        self.ledger.create_cycle(
            "req-cycle",
            {"id": "CY", "name": "退费测试周期",
             "cells": [{"id": "C1", "initial_mm": 100,
                        "open_min_mm": 90, "open_max_mm": 110}]},
        )
        self.ledger.register_pass(
            "CY", "req-pass",
            {"id": "P1", "route": ["C1"], "delta_mm": 25,
             "possible_lengths": [0, 1]},
        )
        self.ledger.submit_reading(
            "CY", "req-r0",
            {"id": "R0", "cell_id": "C1", "value_mm": 100,
             "anchor_type": "pass", "anchor_pass_id": "P1"},
        )
        result = self.ledger.open_session(
            "CY", "req-open",
            {"id": sid, "cell_ids": ["C1"],
             "gate_ledger": {"max_occupancy": max_occupancy}},
        )
        assert result.status == 201, result.body

    def stop_by_measurement(self, sid: str = "S1") -> None:
        result = self.ledger.submit_reading(
            "CY", "req-r1",
            {"id": "R1", "cell_id": "C1", "value_mm": 125,
             "anchor_type": "pass", "anchor_pass_id": "P1",
             "replaces_reading_id": "R0"},
        )
        assert sid in result.body["affected_session_ids"], result.body

    def grant(self, gate: str, amount: int, tickets: list[str],
              sid: str = "S1") -> None:
        self.gates.grant_quota(
            sid, self.rid("grant"),
            {"gate_id": gate, "amount": amount, "tickets": tickets},
        )

    def upload_entry(self, gate: str, ticket: str, record_id: str,
                     sid: str = "S1") -> None:
        self.gates.upload_records(
            sid, self.rid("up"),
            {"gate_id": gate,
             "entries": [{"record_id": record_id, "session_id": sid,
                          "gate_id": gate, "ticket_no": ticket,
                          "receipt_id": record_id,
                          "ts": "2026-12-06T10:00:00+00:00"}],
             "exits": [], "seal": None},
        )

    def seal_zero(self, gate: str, sid: str = "S1") -> None:
        empty_hash = hashlib.sha256("".encode()).hexdigest()
        self.gates.upload_records(
            sid, self.rid("seal"),
            {"gate_id": gate, "entries": [], "exits": [],
             "seal": {"seal_id": f"SEAL-{gate}-0", "session_id": sid,
                      "gate_id": gate, "entry_count": 0,
                      "ids_hash": empty_hash}},
        )

    def register_group(self, order_id: str, tickets: list[dict],
                        sid: str = "S1", rid: str | None = None) -> dict:
        return self.refunds.register_order(
            rid or self.rid("reg"),
            {"id": order_id, "session_id": sid, "tickets": tickets},
        ).body

    def ticket_view(self, order_id: str, ticket: str) -> dict:
        return self.refunds.get_ticket(ticket, order_id=order_id).body["ticket"]

    # ------------------------------------------------------------- registration

    def test_registration_happy_path_and_idempotent_replay(self) -> None:
        self.open_gated_session()
        self.pay.add_payment("PA", 5200)
        self.pay.add_payment("PB", 3800)
        payload = {"id": "G1", "session_id": "S1", "tickets": [
            {"ticket_no": "TU", "allocations": [{"payment_id": "PA", "amount_cents": 3000}]},
            {"ticket_no": "TD", "allocations": [
                {"payment_id": "PA", "amount_cents": 1200},
                {"payment_id": "PB", "amount_cents": 1800}]},
            {"ticket_no": "TR", "allocations": [
                {"payment_id": "PA", "amount_cents": 1000},
                {"payment_id": "PB", "amount_cents": 2000}]},
        ]}
        result = self.refunds.register_order("reg-1", payload)
        self.assertEqual(result.status, 201)
        order = result.body["order"]
        self.assertEqual([t["ticket_no"] for t in order["tickets"]],
                         ["TU", "TD", "TR"])
        bindings = {b["payment_id"]: b for b in order["payment_bindings"]}
        self.assertEqual(bindings["PA"]["allocated_cents"], 5200)
        self.assertEqual(bindings["PB"]["allocated_cents"], 3800)

        replay = self.refunds.register_order("reg-1", payload)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.body["order"]["id"], "G1")

    def test_registration_rejects_mismatch_unknown_dup_binding_dup_ticket(self) -> None:
        self.open_gated_session()
        self.pay.add_payment("PC", 500)
        # 分摊合计 400 != 实收 500
        with self.assertRaises(LedgerError) as ctx:
            self.register_group("GBAD1", [
                {"ticket_no": "TB", "allocations": [
                    {"payment_id": "PC", "amount_cents": 400}]}])
        self.assertEqual(ctx.exception.code, "ALLOCATION_SUM_MISMATCH")
        self.assertEqual(ctx.exception.status, 422)

        # 支付端没有该凭据
        with self.assertRaises(PaymentError) as ctx2:
            self.register_group("GBAD2", [
                {"ticket_no": "TB2", "allocations": [
                    {"payment_id": "PX", "amount_cents": 100}]}])
        self.assertEqual(ctx2.exception.code, "PAYMENT_NOT_FOUND")

        self.pay.add_payment("PA", 5200)
        self.pay.add_payment("PB", 3800)
        self.register_group("G1", [
            {"ticket_no": "TR", "allocations": [
                {"payment_id": "PA", "amount_cents": 5200}]}])
        # 一笔原付款只能绑一张订单
        with self.assertRaises(LedgerError) as ctx3:
            self.register_group("GDUP", [
                {"ticket_no": "TDUP", "allocations": [
                    {"payment_id": "PA", "amount_cents": 5200}]}])
        self.assertEqual(ctx3.exception.code, "PAYMENT_ALREADY_BOUND")
        # 一场次同一票号只可售一次
        with self.assertRaises(LedgerError) as ctx4:
            self.register_group("GDUPT", [
                {"ticket_no": "TR", "allocations": [
                    {"payment_id": "PB", "amount_cents": 3800}]}])
        self.assertEqual(ctx4.exception.code, "TICKET_ALREADY_SOLD")

        # 待清场后不再接受新登记（必须在开放期间登记）
        self.stop_by_measurement()
        self.pay.add_payment("PLATE", 100)
        with self.assertRaises(LedgerError) as ctx5:
            self.register_group("GLATE", [
                {"ticket_no": "TLATE", "allocations": [
                    {"payment_id": "PLATE", "amount_cents": 100}]}])
        self.assertEqual(ctx5.exception.code, "REFUND_ORDER_REGISTRATION_CLOSED")

    def test_registration_requires_gate_ledger(self) -> None:
        # 不开门岗台账的场次不能登记已付款订单
        self.ledger.create_cycle(
            "req-cycle-ng",
            {"id": "CYNG", "cells": [
                {"id": "C1", "initial_mm": 100, "open_min_mm": 0, "open_max_mm": 200}]},
        )
        self.ledger.open_session("CYNG", "req-open-ng",
                                 {"id": "SNG", "cell_ids": ["C1"]})
        self.pay.add_payment("P", 100)
        with self.assertRaises(LedgerError) as ctx:
            self.refunds.register_order(
                self.rid("reg"),
                {"id": "GNG", "session_id": "SNG",
                 "tickets": [{"ticket_no": "T", "allocations": [
                     {"payment_id": "P", "amount_cents": 100}]}]})
        self.assertEqual(ctx.exception.code, "GATE_LEDGER_NOT_ENABLED")

    # ------------------------------------------------------------- eligibility

    def test_ticket_states_and_three_refundable_conditions(self) -> None:
        self.open_gated_session()
        for pid in ("PNEVER", "PUSED", "PPEND", "PQUOTA", "PHAND"):
            self.pay.add_payment(pid, 3000)
        self.register_group("G", [
            {"ticket_no": "T-NEVER", "allocations": [{"payment_id": "PNEVER", "amount_cents": 3000}]},
            {"ticket_no": "T-USED", "allocations": [{"payment_id": "PUSED", "amount_cents": 3000}]},
            {"ticket_no": "T-PEND", "allocations": [{"payment_id": "PPEND", "amount_cents": 3000}]},
            {"ticket_no": "T-QUOTA", "allocations": [{"payment_id": "PQUOTA", "amount_cents": 3000}]},
            {"ticket_no": "T-HAND", "allocations": [{"payment_id": "PHAND", "amount_cents": 3000}]},
        ])
        # T-USED：门岗核实进场并回传
        self.grant("A", 1, ["T-USED"])
        self.upload_entry("A", "T-USED", "E-USED-1")
        # T-PEND：分给 A 的另一笔额度还有留位、未交接（A 累计下发 1+2=3，已知 1）
        self.grant("A", 2, ["T-PEND", "T-OTHER-PEND"])
        # T-QUOTA：门岗 B 仅 1 额度，被另一张已核实票用完
        self.grant("B", 1, ["T-QUOTA", "T-QOTHER"])
        self.upload_entry("B", "T-QOTHER", "E-QOTHER-1")
        # T-HAND：门岗 C 零记录封存交接完成
        self.grant("C", 1, ["T-HAND"])
        self.seal_zero("C")

        # 场次尚未测厚停场：门岗结论已可查，但退费流程未开放
        pre = self.ticket_view("G", "T-NEVER")
        self.assertEqual(pre["state"], TICKET_REFUNDABLE)
        self.assertFalse(pre["refund_allowed"])
        self.assertEqual(pre["block_code"], "REFUND_FLOW_NOT_OPEN")

        self.stop_by_measurement()

        never = self.ticket_view("G", "T-NEVER")
        self.assertEqual(never["state"], TICKET_REFUNDABLE)
        self.assertTrue(never["refund_allowed"])
        self.assertEqual(never["gate_check"]["condition"], "never_assigned")

        used = self.ticket_view("G", "T-USED")
        self.assertEqual(used["state"], TICKET_USED)
        self.assertEqual(used["block_code"], "TICKET_ALREADY_USED")
        self.assertEqual(used["evidence"]["verified_entry"]["record_id"], "E-USED-1")

        pend = self.ticket_view("G", "T-PEND")
        self.assertEqual(pend["state"], TICKET_GATE_PENDING)
        self.assertEqual(pend["block_code"], "TICKET_GATE_CONFIRMATION_PENDING")
        self.assertGreaterEqual(pend["evidence"]["gate_view"]["outstanding"], 2)

        quota = self.ticket_view("G", "T-QUOTA")
        self.assertEqual(quota["state"], TICKET_REFUNDABLE)
        self.assertEqual(quota["gate_check"]["condition"], "quota_fully_consumed")

        hand = self.ticket_view("G", "T-HAND")
        self.assertEqual(hand["state"], TICKET_REFUNDABLE)
        self.assertEqual(hand["gate_check"]["condition"], "handover_settled")

        # 被阻断的票不能发起退款
        with self.assertRaises(LedgerError) as ctx:
            self.refunds.refund_ticket("G", "T-PEND", self.rid("rf"), {})
        self.assertEqual(ctx.exception.code, "TICKET_GATE_CONFIRMATION_PENDING")
        with self.assertRaises(LedgerError) as ctx2:
            self.refunds.refund_ticket("G", "T-USED", self.rid("rf"), {})
        self.assertEqual(ctx2.exception.code, "TICKET_ALREADY_USED")

        # 可退票正常退款一次成功
        result = self.refunds.refund_ticket("G", "T-NEVER", "rf-never", {})
        self.assertEqual(result.status, 200)
        view = self.ticket_view("G", "T-NEVER")
        self.assertEqual(view["state"], "refund_applied")
        self.assertTrue(view["refund"]["all_confirmed"])
        self.assertEqual(self.pay.payments["PNEVER"]["refunded_cents"], 3000)

    def test_late_gate_report_changes_pending_to_used(self) -> None:
        self.open_gated_session()
        self.pay.add_payment("P", 3000)
        self.register_group("G", [
            {"ticket_no": "T-LATE", "allocations": [{"payment_id": "P", "amount_cents": 3000}]}])
        self.grant("A", 1, ["T-LATE"])
        self.stop_by_measurement()
        pend = self.ticket_view("G", "T-LATE")
        self.assertEqual(pend["state"], TICKET_GATE_PENDING)
        # 断网门岗补报进场
        self.upload_entry("A", "T-LATE", "E-LATE-1")
        used = self.ticket_view("G", "T-LATE")
        self.assertEqual(used["state"], TICKET_USED)
        with self.assertRaises(LedgerError) as ctx:
            self.refunds.refund_ticket("G", "T-LATE", self.rid("rf"), {})
        self.assertEqual(ctx.exception.code, "TICKET_ALREADY_USED")

    # ------------------------------------------------------------- refund lifecycle

    def test_lost_reply_reconcile_and_failed_retry(self) -> None:
        self.open_gated_session()
        self.pay.add_payment("PA", 1000)
        self.pay.add_payment("PB", 2000)
        self.register_group("G", [
            {"ticket_no": "TR", "allocations": [
                {"payment_id": "PA", "amount_cents": 1000},
                {"payment_id": "PB", "amount_cents": 2000}]}])
        self.stop_by_measurement()

        self.pay.set_fault("PA", "drop_reply", 1)
        self.pay.set_fault("PB", "reject", 1)

        first = self.refunds.refund_ticket("G", "TR", "rf-1", {})
        self.assertEqual(first.status, 200)
        ticket = first.body["ticket"]
        self.assertEqual(ticket["state"], "refund_applied")
        lines = {l["payment_id"]: l for l in ticket["refund"]["lines"]}
        self.assertEqual(lines["PA"]["status"], "unknown")
        self.assertEqual(lines["PA"]["last_error_code"], "PAYMENT_UNREACHABLE")
        self.assertEqual(lines["PB"]["status"], "failed")
        self.assertEqual(lines["PB"]["last_error_code"], "REFUND_DECLINED")
        self.assertEqual(ticket["refund"]["totals"]["confirmed_cents"], 0)

        # 支付端事实：PA 的钱已退（回复丢失），PB 明确拒绝未动钱
        self.assertEqual(self.pay.get_payment("PA")["refunded_cents"], 1000)
        pa_refs = self.pay.get_payment("PA")["refunds"]
        self.assertEqual(len(pa_refs), 1)
        self.assertEqual(pa_refs[0]["refund_id"], "RF-G-TR-PA")
        self.assertEqual(self.pay.get_payment("PB")["refunded_cents"], 0)
        self.assertEqual(self.pay.get_payment("PB")["refunds"], [])

        # 恢复后对账：PA 按支付记录确认；PB 无成功记录仍失败
        rc = self.refunds.reconcile("rc-1", {})
        self.assertEqual([l["payment_id"] for l in rc.body["reconciled"]], ["PA"])
        self.assertEqual(rc.body["still_open"][0]["payment_id"], "PB")
        view = self.ticket_view("G", "TR")
        lines = {l["payment_id"]: l for l in view["refund"]["lines"]}
        self.assertEqual(lines["PA"]["status"], "succeeded")
        self.assertEqual(lines["PA"]["confirmed_cents"], 1000)
        self.assertEqual(lines["PB"]["status"], "failed")

        # 故障解除后重复催办：PB 重试成功；PA 已确认不再发起
        self.pay.set_fault("PB", "none")
        second = self.refunds.refund_ticket("G", "TR", "rf-2", {})
        self.assertTrue(second.body["ticket"]["refund"]["all_confirmed"])
        lines = {l["payment_id"]: l
                 for l in second.body["ticket"]["refund"]["lines"]}
        self.assertEqual(lines["PB"]["status"], "succeeded")
        self.assertEqual(lines["PB"]["confirmed_cents"], 2000)
        self.assertEqual(lines["PB"]["attempts"], 2)  # 拒绝一次 + 成功一次
        self.assertEqual(lines["PA"]["attempts"], 1)

        # 支付端每笔应退只有一条成功指令、累计不超实收
        self.assertEqual(self.pay.get_payment("PA")["refunded_cents"], 1000)
        self.assertEqual(self.pay.get_payment("PB")["refunded_cents"], 2000)
        self.assertEqual(len(self.pay.get_payment("PA")["refunds"]), 1)
        self.assertEqual(len(self.pay.get_payment("PB")["refunds"]), 1)
        pa_calls = [c for c in self.pay.refund_calls if c[0] == "PA"]
        pb_calls = [c for c in self.pay.refund_calls if c[0] == "PB"]
        self.assertEqual(len(pa_calls), 1)  # 丢回复那一次；对账走 GET，催办跳过已成功行
        self.assertEqual(len(pb_calls), 2)  # 被拒 + 重试

        # 再次对账无变化；新催办不产生新支付调用
        rc2 = self.refunds.reconcile("rc-2", {})
        self.assertEqual(rc2.body["reconciled"], [])
        self.assertEqual(rc2.body["still_open"], [])
        self.refunds.refund_ticket("G", "TR", "rf-3", {})
        self.assertEqual(len(self.pay.refund_calls), 3)

        # 原请求号重送沿用幂等规则：取回首次办理的原响应（带 replayed）
        replay = self.refunds.refund_ticket("G", "TR", "rf-1", {})
        self.assertTrue(replay.replayed)
        self.assertEqual(
            [l["status"] for l in replay.body["ticket"]["refund"]["lines"]],
            ["unknown", "failed"],
        )

        # 分摊金额不可变
        order = self.refunds.get_order("G").body["order"]
        tr = next(t for t in order["tickets"] if t["ticket_no"] == "TR")
        self.assertEqual(tr["allocations"], [
            {"payment_id": "PA", "amount_cents": 1000},
            {"payment_id": "PB", "amount_cents": 2000}])

    def test_transport_timeout_marks_unknown_then_reconciles(self) -> None:
        self.open_gated_session()
        self.pay.add_payment("PT", 500)
        self.register_group("G", [
            {"ticket_no": "TT", "allocations": [{"payment_id": "PT", "amount_cents": 500}]}])
        self.stop_by_measurement()
        self.pay.transport_fail_next = 1  # 调用超时/断网，请求结果不明
        result = self.refunds.refund_ticket("G", "TT", "rf-t", {})
        line = result.body["ticket"]["refund"]["lines"][0]
        self.assertEqual(line["status"], "unknown")
        # 支付端没有落账；恢复后催办用同一稳定号成功
        self.assertEqual(self.pay.get_payment("PT")["refunded_cents"], 0)
        self.refunds.refund_ticket("G", "TT", "rf-t2", {})
        view = self.ticket_view("G", "TT")
        self.assertTrue(view["refund"]["all_confirmed"])
        self.assertEqual(self.pay.get_payment("PT")["refunded_cents"], 500)

    # ------------------------------------------------------------- concurrency/restart

    def test_concurrent_urges_one_refund_each(self) -> None:
        self.open_gated_session()
        self.pay.add_payment("PC", 3000)
        self.register_group("G2", [
            {"ticket_no": "TC", "allocations": [{"payment_id": "PC", "amount_cents": 3000}]}])
        # 同一请求号并发重送用的第二张票/第二笔款，也必须在开放期间登记
        self.pay.add_payment("PD", 1000)
        self.register_group("G3", [
            {"ticket_no": "TD", "allocations": [{"payment_id": "PD", "amount_cents": 1000}]}])
        self.stop_by_measurement()

        errors: list[Exception] = []
        results: list[Result] = []

        def worker(i: int) -> None:
            try:
                results.append(self.refunds.refund_ticket(
                    "G2", "TC", f"conc-{i}", {}))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertFalse(errors, errors)
        self.assertEqual(len(results), 8)
        # 稳定退款号在支付端只有一条成功指令、一笔 3000
        pay = self.pay.get_payment("PC")
        self.assertEqual(pay["refunded_cents"], 3000)
        self.assertEqual(len(pay["refunds"]), 1)
        self.assertEqual(pay["refunds"][0]["refund_id"], "RF-G2-TC-PC")
        dispatch_calls = [c for c in self.pay.refund_calls
                          if c[1] == "RF-G2-TC-PC"]
        self.assertEqual(len(dispatch_calls), 1)

        # 同一请求号并发重送：只有一次实际办理，其余取回幂等原结果
        same_results: list[Result] = []

        def same_worker() -> None:
            same_results.append(self.refunds.refund_ticket("G3", "TD", "same-rid", {}))

        threads = [threading.Thread(target=same_worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(same_results), 8)
        self.assertEqual(sum(1 for r in same_results if not r.replayed), 1)
        self.assertEqual(self.pay.get_payment("PD")["refunded_cents"], 1000)
        self.assertEqual(len(self.pay.get_payment("PD")["refunds"]), 1)

    def test_center_restart_keeps_progress_and_allocations(self) -> None:
        self.open_gated_session()
        self.pay.add_payment("PA", 1000)
        self.pay.add_payment("PB", 2000)
        self.register_group("G", [
            {"ticket_no": "TR", "allocations": [
                {"payment_id": "PA", "amount_cents": 1000},
                {"payment_id": "PB", "amount_cents": 2000}]}])
        self.stop_by_measurement()
        self.pay.set_fault("PA", "drop_reply", 1)
        self.pay.set_fault("PB", "reject", 1)
        self.refunds.refund_ticket("G", "TR", "rf-1", {})

        # 模拟中心进程重启：重新打开同一 SQLite、重建服务（支付端进程仍在）
        self.db = Database(self.db_path)
        self.refunds = RefundService(self.db, self.pay)
        view = self.ticket_view("G", "TR")
        self.assertEqual(view["state"], "refund_applied")
        lines = {l["payment_id"]: l for l in view["refund"]["lines"]}
        self.assertEqual(lines["PA"]["status"], "unknown")
        self.assertEqual(lines["PB"]["status"], "failed")
        # 重启后对账 + 催办完成，分摊与稳定退款号不变
        self.refunds.reconcile("rc-after-restart", {})
        self.pay.set_fault("PB", "none")
        self.refunds.refund_ticket("G", "TR", "rf-after-restart", {})
        view = self.ticket_view("G", "TR")
        self.assertTrue(view["refund"]["all_confirmed"])
        self.assertEqual(
            [l["payment_refund_id"] for l in view["refund"]["lines"]],
            ["RF-G-TR-PA", "RF-G-TR-PB"],
        )
        ledger = self.refunds.ledger().body
        self.assertEqual(ledger["summary"]["confirmed_refunded_cents"], 3000)


class RealPaymentProcessTests(unittest.TestCase):
    """启动真实 payment.py 子进程，验证独立持久库与故障复现。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="ice-pay-test-")
        self.port = free_port()
        self.db_path = Path(self.tmp.name) / "payment.db"
        self.log = open(Path(self.tmp.name) / "payment.log", "wb")
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(PROJECT_ROOT / "payment.py"),
             "--host", "127.0.0.1", "--port", str(self.port),
             "--db", str(self.db_path)],
            stdout=self.log, stderr=subprocess.STDOUT,
        )
        self.base = f"http://127.0.0.1:{self.port}"
        for _ in range(150):
            if self.proc.poll() is not None:
                self.fail(f"payment process exited: {self.log}")
            try:
                status, _ = http_json("GET", f"{self.base}/healthz")
                if status == 200:
                    break
            except OSError:
                pass
            time.sleep(0.1)
        else:
            self.fail("payment process did not become ready")
        self.client = PaymentHttpClient(self.base, timeout=5)

    def tearDown(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.log.close()
        self.tmp.cleanup()

    def admin(self, path: str, payload: dict) -> dict:
        status, body = http_json("POST", f"{self.base}{path}", payload)
        self.assertIn(status, (200, 201), body)
        return body

    def test_real_process_idempotency_reject_lost_reply_cap_and_restart(self) -> None:
        self.admin("/admin/payments", {"credential": "P-REAL", "received_cents": 5000})
        self.admin("/admin/payments", {"credential": "P-DROP", "received_cents": 4000})

        # 成功退款 + 同号重送取原结果
        r1 = self.client.refund("P-REAL", "RF-REAL-1", 1000)
        self.assertFalse(r1["replayed"])
        r1b = self.client.refund("P-REAL", "RF-REAL-1", 1000)
        self.assertTrue(r1b["replayed"])
        pay = self.client.get_payment("P-REAL")
        self.assertEqual(pay["refunded_cents"], 1000)
        self.assertEqual(len(pay["refunds"]), 1)

        # 明确拒绝：409 且不动账、不占退款号
        self.admin("/admin/faults", {"credential": "P-REAL", "mode": "reject", "times": 1})
        with self.assertRaises(PaymentError) as ctx:
            self.client.refund("P-REAL", "RF-REAL-2", 2000)
        self.assertEqual(ctx.exception.code, "REFUND_DECLINED")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(self.client.get_payment("P-REAL")["refunded_cents"], 1000)
        # 故障解除后同一稳定号重试成功
        self.admin("/admin/faults", {"credential": "P-REAL", "mode": "none"})
        self.client.refund("P-REAL", "RF-REAL-2", 2000)
        self.assertEqual(self.client.get_payment("P-REAL")["refunded_cents"], 3000)

        # 已退款但回复丢失：客户端得到传输错误，支付端记录已落账
        self.admin("/admin/faults", {"credential": "P-DROP", "mode": "drop_reply", "times": 1})
        with self.assertRaises(PaymentError) as ctx2:
            self.client.refund("P-DROP", "RF-DROP-1", 1500)
        self.assertEqual(ctx2.exception.code, "PAYMENT_UNREACHABLE")
        drop = self.client.get_payment("P-DROP")
        self.assertEqual(drop["refunded_cents"], 1500)
        self.assertEqual(drop["refunds"][0]["refund_id"], "RF-DROP-1")

        # 累计实退不得超过实收
        with self.assertRaises(PaymentError) as ctx3:
            self.client.refund("P-REAL", "RF-CAP", 3000)  # 3000 + 3000 > 5000
        self.assertEqual(ctx3.exception.code, "REFUND_EXCEEDS_RECEIVED")

        # 重启支付进程（同一持久库）：实际退款与指令仍在，重送取原结果
        self.proc.terminate()
        self.proc.wait(timeout=5)
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(PROJECT_ROOT / "payment.py"),
             "--host", "127.0.0.1", "--port", str(self.port),
             "--db", str(self.db_path)],
            stdout=self.log, stderr=subprocess.STDOUT,
        )
        for _ in range(150):
            try:
                status, _ = http_json("GET", f"{self.base}/healthz")
                if status == 200:
                    break
            except OSError:
                pass
            time.sleep(0.1)
        restarted = self.client.get_payment("P-REAL")
        self.assertEqual(restarted["refunded_cents"], 3000)
        replay = self.client.refund("P-REAL", "RF-REAL-1", 1000)
        self.assertTrue(replay["replayed"])
        self.assertEqual(self.client.get_payment("P-DROP")["refunded_cents"], 1500)


if __name__ == "__main__":
    unittest.main(verbosity=2)
