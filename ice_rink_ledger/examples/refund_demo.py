#!/usr/bin/env python3
"""预付票原路退费台账的可复跑端到端示例（全部本机进程模拟）。

拓扑：
    中心台账服务 server.py（养护+租鞋+门岗+退费四套台账，同一 SQLite）
      ├── 支付模拟进程 payment.py（独立持久库；故障脚本：明确拒绝/丢回复）
      │     └─ 链路经 proxy.py（可 /down /up，真实暂时断开）
      └── 门岗进程 gate.py（独立持久库）
            └─ 链路经 proxy.py（断网期间离线放行，恢复后补报）

规定展示剧情（与题目最后一段一一对应）：
  * 同一团体单 GRP-G1 有 4 张票、3 笔原付款（PAY-G1-1=5200、
    PAY-G1-2=3800、PAY-G1-3=3000 分），分摊合计恰好等于实收；
  * T-G1-D 已由门岗核实进场并回传 → 已使用，不可退；
  * T-G1-U 分给断网门岗 A，门岗离线放行后未回传 → 中心仍判
    “仍待门岗确认”，退款被 409 拒绝；恢复后补报进场，状态变已使用；
  * T-G1-R 从未分给任何门岗 → 可退，其分摊由两笔原付款承担
    （PAY-G1-1 退 1000、PAY-G1-2 退 2000）：
      - PAY-G1-1 命中 drop_reply：支付端已落账但回复丢失 → 中心行“待确认”；
      - PAY-G1-2 命中 reject：支付端明确拒绝 → 中心行“明确失败”；
  * 支付链路代理断开时对账得到 PAYMENT_UNREACHABLE；恢复后对账从支付端
    持久记录确认 PAY-G1-1 已退；清除拒绝故障后重复催办，PAY-G1-2 重试成功；
  * 门岗 A 随后补报 T-G1-U、离场结清、封存回收、原入口确认清场；
    T-G1-X（分给 A 但从未放行）经“门岗交接结清”条件可退；
  * 8 线程并发催办 T-G1-X，支付端每笔应退仍只退一次；
  * 中心与支付端分别重启同一持久库后，进度、实际退款与原分摊全部不变；
  * 原请求号重送取回首次响应（含当时的 unknown/failed 状态）。

默认临时目录/端口自起全部进程，跑完即清理：
    python3 -I examples/refund_demo.py
保留进程与数据供手工查看：
    python3 -I examples/refund_demo.py --keep
"""

from __future__ import annotations

import argparse
import atexit
import concurrent.futures
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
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
        timeout: float = 15.0,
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
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
                return response.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}
        except Exception as exc:  # 连接被代理挂断/超时等
            return -1, {"error": {"code": "CLIENT_TRANSPORT_ERROR",
                                  "message": f"{type(exc).__name__}: {exc}"}}

    def get(self, path: str) -> tuple[int, dict[str, Any]]:
        return self.call("GET", path)

    def post(self, path: str, payload: dict[str, Any] | None = None,
             request_id: str | None = None) -> tuple[int, dict[str, Any]]:
        return self.call("POST", path, payload, request_id)


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


class Topology:
    def __init__(self, workdir: Path) -> None:
        self.workdir = workdir
        (workdir / "logs").mkdir(parents=True, exist_ok=True)
        self.roles: dict[str, tuple[list[str], Path]] = {}
        self.procs: dict[str, subprocess.Popen[bytes]] = {}
        self.logs: dict[str, Any] = {}
        atexit.register(self.stop_all)

    def start(self, name: str, argv: list[str]) -> None:
        self.roles[name] = (argv, self.workdir / "logs" / f"{name}.log")
        self._spawn(name)

    def _spawn(self, name: str) -> None:
        argv, log_path = self.roles[name]
        log_handle = log_path.open("ab")
        self.logs[name] = log_handle
        self.procs[name] = subprocess.Popen(
            argv, stdout=log_handle, stderr=subprocess.STDOUT
        )

    def restart(self, name: str) -> None:
        proc = self.procs[name]
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=8)
        try:
            self.logs[name].close()
        except Exception:
            pass
        self._spawn(name)

    def stop_all(self) -> None:
        for proc in self.procs.values():
            if proc.poll() is None:
                proc.terminate()
        for proc in self.procs.values():
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        for handle in self.logs.values():
            try:
                handle.close()
            except Exception:
                pass


def wait_http(client: HttpClient, path: str, name: str,
              topology: Topology, proc_name: str) -> None:
    last_error: Exception | None = None
    for _ in range(200):
        proc = topology.procs.get(proc_name)
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(
                f"{name} exited early with code {proc.returncode}; "
                f"see log {topology.roles[proc_name][1]}"
            )
        try:
            status, _ = client.get(path)
            if status == 200:
                return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        time.sleep(0.1)
    raise RuntimeError(f"{name} did not become ready: {last_error}")


# 团体单的固定分摊（分）；运行中所有断言都对照这份不可变快照。
EXPECTED_ALLOCATIONS: dict[str, list[dict[str, int | str]]] = {
    "T-G1-U": [{"payment_id": "PAY-G1-1", "amount_cents": 3000}],
    "T-G1-D": [
        {"payment_id": "PAY-G1-1", "amount_cents": 1200},
        {"payment_id": "PAY-G1-2", "amount_cents": 1800},
    ],
    "T-G1-R": [
        {"payment_id": "PAY-G1-1", "amount_cents": 1000},
        {"payment_id": "PAY-G1-2", "amount_cents": 2000},
    ],
    "T-G1-X": [{"payment_id": "PAY-G1-3", "amount_cents": 3000}],
}
PAYMENT_RECEIVED = {"PAY-G1-1": 5200, "PAY-G1-2": 3800, "PAY-G1-3": 3000}
# 演示结束时各原付款的实际累计已退（只有 T-G1-R 与 T-G1-X 两张票退款）。
EXPECTED_REFUNDED = {"PAY-G1-1": 1000, "PAY-G1-2": 2000, "PAY-G1-3": 3000}
TR_FIRST_BODY = {"note": "团体票 T-G1-R 首次按票退款（演示：一笔丢回复、一笔被拒）"}


class RefundDemo:
    def __init__(self, center: HttpClient, payment: HttpClient, gate_a: HttpClient,
                 ctrl_pay: HttpClient, ctrl_gate: HttpClient,
                 topology: Topology, workdir: Path) -> None:
        self.center = center
        self.payment = payment
        self.gate_a = gate_a
        self.ctrl_pay = ctrl_pay
        self.ctrl_gate = ctrl_gate
        self.topology = topology
        self.workdir = workdir
        self.checks = 0
        self.step_number = 0
        self.r_d: str | None = None
        self.r_u: str | None = None

    def step(self, title: str) -> None:
        self.step_number += 1
        print(f"\n── 步骤 {self.step_number}：{title} " + "─" * 8)

    def check(self, condition: bool, message: str) -> None:
        self.checks += 1
        if not condition:
            raise AssertionError(f"检查失败：{message}")
        print(f"    ✓ {message}")

    def call(self, client: HttpClient, method: str, path: str,
             payload: dict[str, Any] | None = None, rid: str | None = None,
             expect: int | None = None) -> tuple[int, dict[str, Any]]:
        status, body = client.call(method, path, payload, rid)
        if expect is not None and status != expect:
            raise AssertionError(
                f"{method} {path} -> {status}（期望 {expect}）："
                f"{json.dumps(body, ensure_ascii=False)[:600]}"
            )
        return status, body

    def ticket(self, ticket_no: str) -> dict[str, Any]:
        _, body = self.call(
            self.center, "GET",
            f"/api/refund/sessions/S1/tickets/{ticket_no}", expect=200,
        )
        return body["ticket"]

    def line_map(self, ticket: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {l["payment_id"]: l for l in ticket["refund"]["lines"]}

    def payment_actual(self, pid: str) -> dict[str, Any]:
        _, body = self.call(self.payment, "GET", f"/payments/{pid}", expect=200)
        return body

    def run(self) -> None:
        self.phase_setup()
        self.phase_register_order()
        self.phase_gate_usage()
        self.phase_measurement_stop()
        self.phase_refund_with_faults()
        self.phase_link_recovery_reconcile()
        self.phase_gate_backfill_and_clear()
        self.phase_concurrency()
        self.phase_restart_and_immutability()

    # ------------------------------------------------------------ 1 建场/建款

    def phase_setup(self) -> None:
        self.step("建测厚周期与启用门岗台账的开放场次 S1；在支付端登记两笔合付款")
        self.call(
            self.center, "POST", "/api/cycles",
            {"id": "REF-G", "name": "退费演示冰场",
             "cells": [{"id": "C1", "initial_mm": 100,
                        "open_min_mm": 90, "open_max_mm": 110}]},
            rid="rf-cycle", expect=201,
        )
        self.call(self.center, "POST", "/api/cycles/REF-G/passes",
                  {"id": "P1", "route": ["C1"], "delta_mm": 25,
                   "possible_lengths": [0, 1]},
                  rid="rf-pass", expect=201)
        self.call(self.center, "POST", "/api/cycles/REF-G/readings",
                  {"id": "R-ANCHOR", "cell_id": "C1", "value_mm": 100,
                   "anchor_type": "pass", "anchor_pass_id": "P1"},
                  rid="rf-r-anchor", expect=201)
        _, opened = self.call(
            self.center, "POST", "/api/cycles/REF-G/sessions",
            {"id": "S1", "cell_ids": ["C1"],
             "gate_ledger": {"max_occupancy": 10}},
            rid="rf-open-s1", expect=201,
        )
        self.check(opened["gate_ledger"] == {"max_occupancy": 10},
                   "S1 在开放期间启用门岗台账（上限 10）")

        for pid, received in PAYMENT_RECEIVED.items():
            self.call(self.payment, "POST", "/admin/payments",
                      {"credential": pid, "received_cents": received,
                       "note": "团体单 GRP-G1 原付款"},
                      rid=None, expect=201)
            actual = self.payment_actual(pid)
            self.check(actual["received_cents"] == received
                       and actual["refunded_cents"] == 0
                       and actual["refunds"] == [],
                       f"支付端原付款 {pid} 有唯一凭据与实收 {received} 分，初始实退 0")
        # 供负向用例使用的额外付款
        self.call(self.payment, "POST", "/admin/payments",
                  {"credential": "PAY-BAD-SUM", "received_cents": 500}, expect=201)
        self.call(self.payment, "POST", "/admin/payments",
                  {"credential": "PAY-DUPT", "received_cents": 3000}, expect=201)
        self.call(self.payment, "POST", "/admin/payments",
                  {"credential": "PAY-LATE", "received_cents": 100}, expect=201)

    # ------------------------------------------------------------ 2 登记团体单

    def phase_register_order(self) -> None:
        self.step("开放期间登记已付款团体单 GRP-G1：4 张票、按票记录原付款分摊")
        payload = {
            "id": "GRP-G1", "session_id": "S1", "name": "同一团体的两笔合付",
            "tickets": [
                {"ticket_no": "T-G1-U", "allocations": EXPECTED_ALLOCATIONS["T-G1-U"]},
                {"ticket_no": "T-G1-D", "allocations": EXPECTED_ALLOCATIONS["T-G1-D"]},
                {"ticket_no": "T-G1-R", "allocations": EXPECTED_ALLOCATIONS["T-G1-R"]},
                {"ticket_no": "T-G1-X", "allocations": EXPECTED_ALLOCATIONS["T-G1-X"]},
            ],
        }
        _, reg = self.call(self.center, "POST", "/api/refund/orders", payload,
                           rid="rf-reg-grp1", expect=201)
        order = reg["order"]
        self.check([t["ticket_no"] for t in order["tickets"]]
                   == ["T-G1-U", "T-G1-D", "T-G1-R", "T-G1-X"],
                   "团体单登记成功，含 4 张票")
        bindings = {b["payment_id"]: b for b in order["payment_bindings"]}
        self.check(bindings["PAY-G1-1"]["allocated_cents"] == 5200
                   and bindings["PAY-G1-2"]["allocated_cents"] == 3800
                   and bindings["PAY-G1-3"]["allocated_cents"] == 3000,
                   "每笔原付款分到各票的金额之和恰好等于支付端实收（5200/3800/3000）")
        self.check(all(t["ticket_amount_cents"] == 3000 for t in order["tickets"]),
                   "每张票面额均为 3000 分，票内分摊之和等于票额")
        _, replay = self.call(self.center, "POST", "/api/refund/orders", payload,
                              rid="rf-reg-grp1", expect=201)
        self.check(replay.get("replayed") is True
                   and replay["order"]["id"] == "GRP-G1",
                   "同一登记请求号重送取回原结果，不重复建单")

        status, body = self.call(
            self.center, "POST", "/api/refund/orders",
            {"id": "GRP-BAD-SUM", "session_id": "S1",
             "tickets": [{"ticket_no": "T-BAD-SUM",
                          "allocations": [{"payment_id": "PAY-BAD-SUM",
                                           "amount_cents": 400}]}]},
            rid="rf-bad-sum")
        self.check(status == 422 and body["error"]["code"] == "ALLOCATION_SUM_MISMATCH",
                   "分摊合计 400 != 实收 500：422 ALLOCATION_SUM_MISMATCH，整单不入库")

        status, body = self.call(
            self.center, "POST", "/api/refund/orders",
            {"id": "GRP-BAD-PAY", "session_id": "S1",
             "tickets": [{"ticket_no": "T-BAD-PAY",
                          "allocations": [{"payment_id": "PAY-NOPE",
                                           "amount_cents": 100}]}]},
            rid="rf-bad-pay")
        self.check(status == 404 and body["error"]["code"] == "PAYMENT_NOT_FOUND",
                   "原付款凭据在支付端不存在：404 PAYMENT_NOT_FOUND")

        status, body = self.call(
            self.center, "POST", "/api/refund/orders",
            {"id": "GRP-DUP-BIND", "session_id": "S1",
             "tickets": [{"ticket_no": "T-DUP-BIND",
                          "allocations": [{"payment_id": "PAY-G1-1",
                                           "amount_cents": 5200}]}]},
            rid="rf-dup-bind")
        self.check(status == 409 and body["error"]["code"] == "PAYMENT_ALREADY_BOUND",
                   "每笔原付款只能用于一张订单：重复绑定被拒")

        status, body = self.call(
            self.center, "POST", "/api/refund/orders",
            {"id": "GRP-DUP-T", "session_id": "S1",
             "tickets": [{"ticket_no": "T-G1-R",
                          "allocations": [{"payment_id": "PAY-DUPT",
                                           "amount_cents": 3000}]}]},
            rid="rf-dup-ticket")
        self.check(status == 409 and body["error"]["code"] == "TICKET_ALREADY_SOLD",
                   "一个场次的同一票号只可售一次：T-G1-R 重复登记被拒")

    # ------------------------------------------------------------ 3 门岗使用状态

    def phase_gate_usage(self) -> None:
        self.step("门岗台账：T-G1-D 已核实进场并回传；断开 A 链路后离线放行 T-G1-U")
        _, grant = self.call(
            self.center, "POST", "/api/sessions/S1/gate-grants",
            {"gate_id": "A", "amount": 3,
             "tickets": ["T-G1-D", "T-G1-U", "T-G1-X"]},
            rid="g-grant-a", expect=201)
        self.check(grant["gate"]["issued"] == 3,
                   "中心向门岗 A 下发 3 个进场额度与 3 个可验票号")
        _, sync_a = self.call(self.gate_a, "POST", "/sessions/S1/sync", expect=200)
        self.check(sync_a["quota_total"] == 3
                   and set(sync_a["tickets"]) == {"T-G1-D", "T-G1-U", "T-G1-X"},
                   "门岗 A 拉取并持久化额度与票号（断网前已收到）")

        _, admit_d = self.call(self.gate_a, "POST", "/sessions/S1/admit",
                               {"ticket_no": "T-G1-D"}, rid="g-admit-d", expect=201)
        self.r_d = admit_d["receipt"]["receipt_id"]
        self.call(self.gate_a, "POST", "/sessions/S1/upload", {}, expect=200)
        used_d = self.ticket("T-G1-D")
        self.check(used_d["state"] == "used"
                   and used_d["evidence"]["verified_entry"]["receipt_id"] == self.r_d,
                   "T-G1-D 进场记录已回传中心：状态=已使用，依据含核实进场凭条")

        self.call(self.ctrl_gate, "POST", "/down", expect=200)
        status, sync_fail = self.call(self.gate_a, "POST", "/sessions/S1/sync")
        self.check(status == 502 and sync_fail["error"]["code"] == "CENTER_UNREACHABLE",
                   "断开 A 的代理链路后，门岗访问中心得到真实连接错误")

        _, admit_u = self.call(self.gate_a, "POST", "/sessions/S1/admit",
                               {"ticket_no": "T-G1-U"}, rid="g-admit-u", expect=201)
        self.r_u = admit_u["receipt"]["receipt_id"]
        self.check(bool(self.r_u), "断网期间门岗 A 仍凭已收额度离线放行 T-G1-U 并出凭条")

        pending_u = self.ticket("T-G1-U")
        gv = pending_u["evidence"]["gate_view"]
        self.check(pending_u["state"] == "gate_pending"
                   and pending_u["gate_check"]["reason_code"] == "gate_usage_unclear"
                   and pending_u["evidence"]["gate_assignment"]["gate_id"] == "A"
                   and gv["issued"] == 3 and gv["consumed_known"] == 1
                   and gv["outstanding"] == 2 and gv["handed_over"] is False,
                   "中心未见 T-G1-U 回传：状态=仍待门岗确认（A 仍有 2 个留位、未交接）")

        refund_r = self.ticket("T-G1-R")
        self.check(refund_r["state"] == "refundable"
                   and refund_r["gate_check"]["condition"] == "never_assigned"
                   and refund_r["refund_allowed"] is False,
                   "T-G1-R 从未分给任何门岗=可退候选；但场次尚未测厚停场，退费入口未开放")
        status, body = self.call(
            self.center, "POST",
            "/api/refund/orders/GRP-G1/tickets/T-G1-R/refund",
            {}, rid="rf-early-before-stop")
        self.check(status == 409 and body["error"]["code"] == "REFUND_FLOW_NOT_OPEN",
                   "场次仍 active 时发起退款被拒（只有测厚进入过待清场的场次可退）")

    # ------------------------------------------------------------ 4 测厚停场

    def phase_measurement_stop(self) -> None:
        self.step("订正读数使 C1 超出开放区间：S1 按原有规则转待清场（测厚停场）")
        _, reading = self.call(
            self.center, "POST", "/api/cycles/REF-G/readings",
            {"id": "R-CORR", "cell_id": "C1", "value_mm": 125,
             "anchor_type": "pass", "anchor_pass_id": "P1",
             "replaces_reading_id": "R-ANCHOR"},
            rid="rf-r-corr", expect=201)
        self.check("S1" in reading["affected_session_ids"],
                   "C1 被约束为 125mm（开放区间 [90,110]），S1 进入待清场")
        _, session = self.call(self.center, "GET", "/api/sessions/S1", expect=200)
        events = [e["event_type"] for e in session["session"]["events"]]
        self.check(session["session"]["status"] == "pending_clearance"
                   and "pending_clearance" in events,
                   "场次状态 pending_clearance 且留有 pending_clearance 事件（退费资格依据）")

        ready_r = self.ticket("T-G1-R")
        self.check(ready_r["state"] == "refundable" and ready_r["refund_allowed"] is True,
                   "停场后 T-G1-R 满足“从未分给门岗”，退费入口开放")
        pending_u = self.ticket("T-G1-U")
        self.check(pending_u["state"] == "gate_pending",
                   "停场本身不澄清门岗使用：T-G1-U 仍须等门岗记录")

        status, body = self.call(
            self.center, "POST",
            "/api/refund/orders/GRP-G1/tickets/T-G1-U/refund",
            {}, rid="rf-try-u")
        self.check(status == 409
                   and body["error"]["code"] == "TICKET_GATE_CONFIRMATION_PENDING"
                   and body["error"]["details"]["gate_check"]["state"] == "gate_pending",
                   "对断网待确认票 T-G1-U 发起退款被拒，响应附门岗依据")
        status, body = self.call(
            self.center, "POST",
            "/api/refund/orders/GRP-G1/tickets/T-G1-D/refund",
            {}, rid="rf-try-d")
        self.check(status == 409 and body["error"]["code"] == "TICKET_ALREADY_USED",
                   "已核实进场的 T-G1-D 不可退（后来离场也一样）")

        status, body = self.call(
            self.center, "POST", "/api/refund/orders",
            {"id": "GRP-LATE", "session_id": "S1",
             "tickets": [{"ticket_no": "T-LATE",
                          "allocations": [{"payment_id": "PAY-LATE",
                                           "amount_cents": 100}]}]},
            rid="rf-reg-late")
        self.check(status == 409
                   and body["error"]["code"] == "REFUND_ORDER_REGISTRATION_CLOSED",
                   "待清场后不再登记新的已付款订单（登记只在开放期间）")

    # ------------------------------------------------------------ 5 退款+故障

    def phase_refund_with_faults(self) -> None:
        self.step("对 T-G1-R 按两笔分摊发起退款：PAY-G1-1 丢回复、PAY-G1-2 明确拒绝")
        self.call(self.payment, "POST", "/admin/faults",
                  {"credential": "PAY-G1-1", "mode": "drop_reply", "times": 1},
                  expect=200)
        self.call(self.payment, "POST", "/admin/faults",
                  {"credential": "PAY-G1-2", "mode": "reject", "times": 1},
                  expect=200)

        status, refund = self.call(
            self.center, "POST",
            "/api/refund/orders/GRP-G1/tickets/T-G1-R/refund",
            TR_FIRST_BODY, rid="rf-r-tr-1", expect=200)
        ticket = refund["ticket"]
        self.check(ticket["state"] == "refund_applied",
                   "T-G1-R 已申请退款，票状态=已申请退款")
        lines = self.line_map(ticket)
        l1 = lines["PAY-G1-1"]
        l2 = lines["PAY-G1-2"]
        self.check(l1["amount_cents"] == 1000 and l1["status"] == "unknown"
                   and l1["last_error_code"] == "PAYMENT_UNREACHABLE",
                   "分摊行 1：向 PAY-G1-1 退 1000 分，回复丢失/连接异常 → 待确认")
        self.check(l2["amount_cents"] == 2000 and l2["status"] == "failed"
                   and l2["last_error_code"] == "REFUND_DECLINED",
                   "分摊行 2：向 PAY-G1-2 退 2000 分，支付端明确拒绝 → 明确失败（可重试）")
        self.check(ticket["refund"]["totals"]["confirmed_cents"] == 0,
                   "只有已确认到账计入已退：当前中心确认已退 0 分")

        actual_1 = self.payment_actual("PAY-G1-1")
        self.check(actual_1["refunded_cents"] == 1000
                   and len(actual_1["refunds"]) == 1
                   and actual_1["refunds"][0]["refund_id"]
                   == "RF-GRP-G1-T-G1-R-PAY-G1-1"
                   and actual_1["refunds"][0]["status"] == "succeeded",
                   "支付端实际记录：PAY-G1-1 的 1000 分已退款落账（回复虽丢，钱已退）")
        actual_2 = self.payment_actual("PAY-G1-2")
        self.check(actual_2["refunded_cents"] == 0 and actual_2["refunds"] == [],
                   "支付端实际记录：PAY-G1-2 被明确拒绝，未动账、无成功退款指令")

        status, proxied = self.call(
            self.center, "GET", "/api/refund/payments/PAY-G1-1", expect=200)
        self.check(proxied["payment"]["refunded_cents"] == 1000,
                   "售票处可经中心代查入口读到支付端每笔原付款的实际退回进度")

    # ------------------------------------------------------------ 6 断链/对账/重试

    def phase_link_recovery_reconcile(self) -> None:
        self.step("暂时断开中心→支付端链路：对账入口明确报不可达；恢复后按支付记录核对")
        self.call(self.ctrl_pay, "POST", "/down", expect=200)
        status, err = self.call(self.center, "GET",
                                "/api/refund/payments/PAY-G1-1")
        self.check(status == 502 and err["error"]["code"] == "PAYMENT_UNREACHABLE",
                   "链路断开时代查支付端返回 502 PAYMENT_UNREACHABLE（不猜测退款结果）")
        _, rec_down = self.call(self.center, "POST", "/api/refund/reconcile",
                                 {}, rid="rf-rec-down", expect=200)
        self.check(len(rec_down["payment_errors"]) == 2
                   and {e["payment_id"] for e in rec_down["payment_errors"]}
                   == {"PAY-G1-1", "PAY-G1-2"}
                   and rec_down["reconciled"] == [],
                   "断链中对账逐笔报告支付端不可达，不把待确认行误判为已退")
        t = self.ticket("T-G1-R")
        lines = self.line_map(t)
        self.check(lines["PAY-G1-1"]["status"] == "unknown"
                   and lines["PAY-G1-2"]["status"] == "failed",
                   "断链对账后行状态保持：待确认/明确失败")

        self.call(self.ctrl_pay, "POST", "/up", expect=200)
        time.sleep(0.2)
        _, rec_up = self.call(self.center, "POST", "/api/refund/reconcile",
                               {}, rid="rf-rec-up", expect=200)
        reconciled_ids = {l["payment_id"]: l for l in rec_up["reconciled"]}
        self.check("PAY-G1-1" in reconciled_ids
                   and reconciled_ids["PAY-G1-1"]["status"] == "succeeded"
                   and reconciled_ids["PAY-G1-1"]["confirmed_cents"] == 1000,
                   "恢复后对账：从支付端持久退款记录核对 PAY-G1-1 确已退 1000 分")
        open_map = {x["payment_id"]: x for x in rec_up["still_open"]}
        self.check("PAY-G1-2" in open_map
                   and open_map["PAY-G1-2"]["reason"]
                   == "no_succeeded_refund_record_at_payment_end",
                   "PAY-G1-2 在支付端无成功记录，仍为明确失败，留待重试")
        self.check(rec_up["payment_errors"] == [], "恢复后对账无通信错误")

        self.call(self.payment, "POST", "/admin/faults",
                  {"credential": "PAY-G1-2", "mode": "none"}, expect=200)
        _, urge = self.call(
            self.center, "POST",
            "/api/refund/orders/GRP-G1/tickets/T-G1-R/refund",
            {"note": "恢复联系后重复催办，重试明确失败的 PAY-G1-2"},
            rid="rf-r-tr-2", expect=200)
        ticket = urge["ticket"]
        lines = self.line_map(ticket)
        self.check(ticket["refund"]["all_confirmed"] is True
                   and ticket["refund"]["state"] == "completed",
                   "继续办理（重复催办）后 T-G1-R 两笔原付款全部确认到账")
        self.check(lines["PAY-G1-2"]["status"] == "succeeded"
                   and lines["PAY-G1-2"]["confirmed_cents"] == 2000
                   and lines["PAY-G1-2"]["attempts"] == 2,
                   "PAY-G1-2 首次明确拒绝、重试成功（attempts=2），退款可分笔到账")
        self.check(lines["PAY-G1-1"]["status"] == "succeeded"
                   and lines["PAY-G1-1"]["attempts"] == 1,
                   "已确认的 PAY-G1-1 不重复发起（attempts=1）")

        _, rec_final = self.call(self.center, "POST", "/api/refund/reconcile",
                                 {}, rid="rf-rec-final", expect=200)
        self.check(rec_final["reconciled"] == [] and rec_final["still_open"] == [],
                   "再次对账：无未结清行")
        a1 = self.payment_actual("PAY-G1-1")
        a2 = self.payment_actual("PAY-G1-2")
        self.check(a1["refunded_cents"] == 1000 and len(a1["refunds"]) == 1
                   and a2["refunded_cents"] == 2000 and len(a2["refunds"]) == 1,
                   "支付端最终事实：两笔退款各只有一条成功指令，累计实退未超实收")

    # ------------------------------------------------------------ 7 门岗补报/清场

    def phase_gate_backfill_and_clear(self) -> None:
        self.step("恢复门岗 A 链路：T-G1-U 补报变已使用；离场结清、封存回收、确认清场")
        self.call(self.ctrl_gate, "POST", "/up", expect=200)
        time.sleep(0.2)
        _, up = self.call(self.gate_a, "POST", "/sessions/S1/upload", {}, expect=200)
        entries = up["center_response"]["results"]["entries"]
        self.check(entries.get(self.r_u) == "accepted",
                   f"断网期间离线放行的 T-G1-U 进场记录（凭条 {self.r_u[:12]}…）补报到达中心")

        self.call(self.gate_a, "POST", "/sessions/S1/exit",
                  {"receipt_id": self.r_d}, rid="g-exit-d", expect=201)
        self.call(self.gate_a, "POST", "/sessions/S1/exit",
                  {"receipt_id": self.r_u}, rid="g-exit-u", expect=201)
        _, up2 = self.call(self.gate_a, "POST", "/sessions/S1/upload", {}, expect=200)
        exits = up2["center_response"]["results"]["exits"]
        self.check(all(v == "accepted_settled" for v in exits.values()) and exits,
                   "T-G1-D/T-G1-U 的离场记录回传并与进场核对结清")

        used_u = self.ticket("T-G1-U")
        self.check(used_u["state"] == "used"
                   and used_u["evidence"]["verified_entry"]["receipt_id"] == self.r_u,
                   "补报核实后 T-G1-U 状态从“待门岗确认”变为已使用——断网补报正是该门禁要等的情况")
        status, body = self.call(
            self.center, "POST",
            "/api/refund/orders/GRP-G1/tickets/T-G1-U/refund",
            {}, rid="rf-try-u2")
        self.check(status == 409 and body["error"]["code"] == "TICKET_ALREADY_USED",
                   "使用情况明了为已进场后，T-G1-U 永久不可退")

        _, seal = self.call(self.gate_a, "POST", "/sessions/S1/seal",
                            rid="g-seal-a", expect=201)
        self.check(seal["seal"]["entry_count"] == 2,
                   "门岗 A 封存 2 条进场记录（T-G1-D、T-G1-U；未放行的 T-G1-X 不在其中）")
        _, up3 = self.call(self.gate_a, "POST", "/sessions/S1/upload",
                           {"seal_only": True}, expect=200)
        self.check(up3["center_response"]["results"]["seal"]
                   == "accepted_reclaimed",
                   "封存单到达且记录数量/哈希齐全：A 的未用额度回收、入场交接结清")

        _, gate_status = self.call(
            self.center, "GET", "/api/sessions/S1/gate-ledger", expect=200)
        self.check(gate_status["handover_complete"] is True
                   and gate_status["gates_not_handed_over"] == []
                   and gate_status["verified_present"] == 0
                   and gate_status["pending_exits"] == 0,
                   "所有获额度门岗交接完、已核实进场全部结清")
        _, cleared = self.call(self.center, "POST", "/api/sessions/S1/clear",
                               {"note": "门岗交接完成，确认实际清场；退费流程继续可用"},
                               rid="g-clear-s1", expect=200)
        self.check(cleared["changed"] is True,
                   "通过原清场入口确认实际清场（待清场 → cleared）")

        x_view = self.ticket("T-G1-X")
        self.check(x_view["state"] == "refundable"
                   and x_view["gate_check"]["condition"] == "handover_settled"
                   and x_view["refund_allowed"] is True
                   and x_view["session_status"] == "cleared",
                   "T-G1-X 虽分给 A 但从未放行：门岗交接结清后可退，且确认清场后仍可办理")

    # ------------------------------------------------------------ 8 并发

    def phase_concurrency(self) -> None:
        self.step("8 线程并发催办 T-G1-X（各用新请求号）：每笔应退仍只退一次")
        paths = "/api/refund/orders/GRP-G1/tickets/T-G1-X/refund"

        def one(i: int) -> tuple[int, dict[str, Any]]:
            return self.center.call("POST", paths, {}, request_id=f"rf-x-conc-{i}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(one, range(8)))
        self.check(all(status == 200 for status, _ in outcomes),
                   "8 个并发退款催办全部 HTTP 200")
        x_view = self.ticket("T-G1-X")
        self.check(x_view["state"] == "refund_applied"
                   and x_view["refund"]["all_confirmed"] is True
                   and len(x_view["refund"]["lines"]) == 1,
                   "并发后 T-G1-X 只有一条分摊行且已确认")
        actual_3 = self.payment_actual("PAY-G1-3")
        stable_id = "RF-GRP-G1-T-G1-X-PAY-G1-3"
        self.check(actual_3["refunded_cents"] == 3000
                   and len(actual_3["refunds"]) == 1
                   and actual_3["refunds"][0]["refund_id"] == stable_id,
                   "支付端 PAY-G1-3 累计实退恰为 3000 分，稳定退款号只有一条成功指令")

        # 全部完成后的新催办不得再产生任何退款调用
        before_calls = len(actual_3["refunds"])
        self.call(self.center, "POST", paths, {"note": "完成后的重复催办"},
                  rid="rf-x-urge-after", expect=200)
        after = self.payment_actual("PAY-G1-3")
        self.check(len(after["refunds"]) == before_calls
                   and after["refunded_cents"] == 3000,
                   "已结清票重复催办不重复退款")

    # ------------------------------------------------------------ 9 重启/不变量

    def phase_restart_and_immutability(self) -> None:
        self.step("中心与支付端分别重启（同一持久库）：进度、实际退款与分摊全部保持")
        expected_payment = EXPECTED_REFUNDED

        self.topology.restart("center")
        wait_http(self.center, "/healthz", "center", self.topology, "center")
        self.topology.restart("payment")
        wait_http(self.payment, "/healthz", "payment", self.topology, "payment")
        # 支付端经代理的链路在支付进程重启后也恢复（代理按连接新建上游）
        wait_http(self.center, "/healthz", "center", self.topology, "center")

        _, ledger_body = self.call(self.center, "GET", "/api/refund/ledger", expect=200)
        summary = ledger_body["summary"]
        self.check(summary["order_count"] == 1 and summary["ticket_count"] == 4,
                   "中心重启后团体单与 4 张票仍在（失败的登记均已回滚）")
        self.check(summary["ticket_states"] == {
            "used": 2, "gate_pending": 0, "refundable": 0, "refund_applied": 2},
            f"重启后票状态分布正确：{summary['ticket_states']}（T-D/T-U 已使用，T-R/T-X 已申请并退清）")
        self.check(summary["confirmed_refunded_cents"] == 6000,
                   "中心确认已退合计 6000 分（T-R 3000 + T-X 3000），只有确认到账计入")

        _, order_body = self.call(self.center, "GET", "/api/refund/orders/GRP-G1",
                                  expect=200)
        order = order_body["order"]
        for ticket in order["tickets"]:
            expected = EXPECTED_ALLOCATIONS[ticket["ticket_no"]]
            self.check(ticket["allocations"] == expected,
                       f"{ticket['ticket_no']} 重启后原票分摊金额不变："
                       f"{json.dumps(expected, ensure_ascii=False)}")
        binding_confirmed = {b["payment_id"]: b["confirmed_refunded_cents"]
                             for b in order["payment_bindings"]}
        self.check(binding_confirmed == {"PAY-G1-1": 1000, "PAY-G1-2": 2000,
                                         "PAY-G1-3": 3000},
                   f"每张原付款的中心确认退回进度：{binding_confirmed}")

        for pid, refunded in expected_payment.items():
            actual = self.payment_actual(pid)
            self.check(actual["refunded_cents"] == refunded
                       and all(r["status"] == "succeeded" for r in actual["refunds"]),
                       f"支付端重启后 {pid} 实际累计退回 {refunded} 分且退款记录持久")
            self.check(actual["refunded_cents"] <= actual["received_cents"],
                       f"{pid} 累计实退不超过实收 {actual['received_cents']} 分")

        _, rec = self.call(self.center, "POST", "/api/refund/reconcile",
                           {}, rid="rf-rec-restart", expect=200)
        self.check(rec["reconciled"] == [] and rec["still_open"] == [],
                   "两端重启后对账：所有分摊行均已确认，无待核对/失败行")

        # 重启后用最初的请求号重送：幂等表持久化，仍取回首次响应
        status, replay = self.call(
            self.center, "POST",
            "/api/refund/orders/GRP-G1/tickets/T-G1-R/refund",
            TR_FIRST_BODY, rid="rf-r-tr-1")
        self.check(status == 200 and replay.get("replayed") is True
                   and [l["status"] for l in replay["ticket"]["refund"]["lines"]]
                   == ["unknown", "failed"],
                   "中心重启后原成功请求号重送仍取回首次办理结果（当时待确认/明确失败）")

        # 重启后的新催办仍然不重复动钱
        self.call(self.center, "POST",
                  "/api/refund/orders/GRP-G1/tickets/T-G1-R/refund",
                  {"note": "重启后催办"}, rid="rf-r-tr-after-restart", expect=200)
        self.check(self.payment_actual("PAY-G1-1")["refunded_cents"] == 1000
                   and self.payment_actual("PAY-G1-2")["refunded_cents"] == 2000,
                   "重启后催办未造成任何重复退款")


def main() -> int:
    parser = argparse.ArgumentParser(description="Ticket-refund ledger end-to-end demo")
    parser.add_argument("--keep", action="store_true",
                        help="keep processes running after the demo")
    parser.add_argument("--data", default=None, help="working directory (default: fresh temp)")
    args = parser.parse_args()

    if args.data:
        workdir = Path(args.data)
        if workdir.exists():
            shutil.rmtree(workdir)
        workdir.mkdir(parents=True)
    else:
        workdir = Path(tempfile.mkdtemp(prefix="ice-refund-demo-"))
    print(f"工作目录：{workdir}")

    ports = {name: free_port() for name in (
        "center", "payment", "proxy_pay", "ctrl_pay",
        "gate_a", "proxy_gate", "ctrl_gate",
    )}
    center_url = f"http://127.0.0.1:{ports['center']}"
    payment_url = f"http://127.0.0.1:{ports['payment']}"
    gate_url = f"http://127.0.0.1:{ports['gate_a']}"
    pay_proxy_url = f"http://127.0.0.1:{ports['proxy_pay']}"
    gate_proxy_url = f"http://127.0.0.1:{ports['proxy_gate']}"
    ctrl_pay_url = f"http://127.0.0.1:{ports['ctrl_pay']}"
    ctrl_gate_url = f"http://127.0.0.1:{ports['ctrl_gate']}"

    topology = Topology(workdir)
    py = sys.executable
    topology.start("center", [
        py, "-I", str(PROJECT_ROOT / "server.py"),
        "--host", "127.0.0.1", "--port", str(ports["center"]),
        "--db", str(workdir / "center.db"),
        "--payment-url", pay_proxy_url,
    ])
    topology.start("payment", [
        py, "-I", str(PROJECT_ROOT / "payment.py"),
        "--host", "127.0.0.1", "--port", str(ports["payment"]),
        "--db", str(workdir / "payment.db"),
    ])
    topology.start("proxyPay", [
        py, "-I", str(PROJECT_ROOT / "proxy.py"),
        "--listen", str(ports["proxy_pay"]),
        "--target", f"127.0.0.1:{ports['payment']}",
        "--control", str(ports["ctrl_pay"]),
    ])
    topology.start("proxyGate", [
        py, "-I", str(PROJECT_ROOT / "proxy.py"),
        "--listen", str(ports["proxy_gate"]),
        "--target", f"127.0.0.1:{ports['center']}",
        "--control", str(ports["ctrl_gate"]),
    ])
    topology.start("gateA", [
        py, "-I", str(PROJECT_ROOT / "gate.py"),
        "--gate-id", "A", "--port", str(ports["gate_a"]),
        "--db", str(workdir / "gate-A.db"),
        "--center", gate_proxy_url,
    ])

    center = HttpClient(center_url)
    payment = HttpClient(payment_url)
    gate_a = HttpClient(gate_url)
    ctrl_pay = HttpClient(ctrl_pay_url)
    ctrl_gate = HttpClient(ctrl_gate_url)

    wait_http(center, "/healthz", "center", topology, "center")
    wait_http(payment, "/healthz", "payment", topology, "payment")
    wait_http(gate_a, "/healthz", "gateA", topology, "gateA")
    wait_http(ctrl_pay, "/state", "proxyPay", topology, "proxyPay")
    wait_http(ctrl_gate, "/state", "proxyGate", topology, "proxyGate")
    print(f"中心 {center_url}（退费 API 前缀 /api/refund）")
    print(f"支付端 {payment_url}（中心经代理 {pay_proxy_url}）")
    print(f"门岗 A {gate_url}（经代理 {gate_proxy_url}）")

    demo = RefundDemo(center, payment, gate_a, ctrl_pay, ctrl_gate, topology, workdir)
    try:
        demo.run()
    except Exception:
        print(f"\n✗ 示例失败，日志见 {workdir}/logs/")
        raise

    print(f"\n✅ 退费台账示例全部通过（{demo.checks} 项检查）")
    print("   展示点：断网门岗票暂不可退→补报后已使用；同团体可退票两笔原付款")
    print("           先后退回（一笔丢回复、一笔明确拒绝后重试）；断链恢复后")
    print("           按支付端持久记录对账；并发与两端重启后每笔应退只退一次、")
    print("           原票分摊金额不变；门岗交接结清并清场后 T-G1-X 照常可退。")
    if args.keep:
        atexit.unregister(topology.stop_all)
        print(f"\n(--keep) 进程保留：中心 {center_url}；支付端 {payment_url}；"
              f"门岗 A {gate_url}；数据目录 {workdir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
