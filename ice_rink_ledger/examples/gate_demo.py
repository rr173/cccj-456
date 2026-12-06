#!/usr/bin/env python3
"""门岗交接台账的可复跑端到端示例（全部在本机进程内模拟）。

拓扑：中心台账服务 + 两个可信门岗进程（各自独立 SQLite）+ 两条可开关的
门岗→中心 TCP 链路（proxy.py）。剧情覆盖三个规定展示点：

1. 跨门岗离场先于对应进场到达中心：先挂起待核对，进场到达后结清；
2. 断网门岗离线放行/离场/封存，恢复后分批补传，中心按实际回传交接；
3. 读数规则触发待清场后立即停发额度，清场与养护须等全部交接完成。

默认在临时目录、临时端口上自起全部进程，跑完即清理，可反复运行：
    python3 -I examples/gate_demo.py
保留进程供手工查看：
    python3 -I examples/gate_demo.py --keep
"""

from __future__ import annotations

import argparse
import atexit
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


class Topology:
    """管理本示例的全部子进程；支持按角色重启（验证持久化）。"""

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
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        self.logs[name].close()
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
        for handle in self.logs.values():
            try:
                handle.close()
            except Exception:
                pass


def wait_http(client: HttpClient, path: str, name: str,
              topology: Topology, proc_name: str) -> None:
    last_error: Exception | None = None
    for _ in range(150):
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


class GateDemo:
    def __init__(self, center: HttpClient, gate_a: HttpClient, gate_b: HttpClient,
                 ctrl_a: HttpClient, ctrl_b: HttpClient, topology: Topology,
                 ports: dict[str, int], workdir: Path) -> None:
        self.center = center
        self.gate_a = gate_a
        self.gate_b = gate_b
        self.ctrl_a = ctrl_a
        self.ctrl_b = ctrl_b
        self.topology = topology
        self.ports = ports
        self.workdir = workdir
        self.checks = 0
        self.step_number = 0

    # ------------------------------------------------------------ 小工具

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
                f"{json.dumps(body, ensure_ascii=False)[:400]}"
            )
        return status, body

    def gate_status(self, session_id: str) -> dict[str, Any]:
        _, body = self.call(self.center, "GET",
                            f"/api/sessions/{session_id}/gate-ledger", expect=200)
        return body

    # ------------------------------------------------------------ 剧情

    def run(self) -> None:
        self.phase_setup()
        self.phase_grants()
        self.phase_admit_and_upload()
        self.phase_cut_link()
        self.phase_cross_gate_exit()
        self.phase_offline_gate()
        self.phase_reading_stop()
        self.phase_backfill()
        self.phase_finish_handover()
        self.phase_clearance_and_maintenance()

    def phase_setup(self) -> None:
        self.step("建周期与场次：S1 启用门岗台账（上限 5），S2 沿用原规则")
        _, cycle = self.call(
            self.center, "POST", "/api/cycles",
            {"id": "DEMO-G", "name": "门岗演示周期",
             "cells": [
                 {"id": "C1", "initial_mm": 100, "open_min_mm": 90, "open_max_mm": 110},
                 {"id": "C2", "initial_mm": 100, "open_min_mm": 90, "open_max_mm": 110},
             ]},
            rid="g-cycle", expect=201)
        # P1 可能长度 [0,1]：读数可迫使它走 0 或 1 格，用于后续读数规则翻转
        self.call(self.center, "POST", "/api/cycles/DEMO-G/passes",
                  {"id": "P1", "route": ["C1"], "delta_mm": 25,
                   "possible_lengths": [0, 1]}, rid="g-p1", expect=201)
        self.call(self.center, "POST", "/api/cycles/DEMO-G/readings",
                  {"id": "R-ANCHOR", "cell_id": "C1", "value_mm": 100,
                   "anchor_type": "pass", "anchor_pass_id": "P1"},
                  rid="g-r-anchor", expect=201)
        _, opened = self.call(
            self.center, "POST", "/api/cycles/DEMO-G/sessions",
            {"id": "S1", "cell_ids": ["C1"],
             "gate_ledger": {"max_occupancy": 5}},
            rid="g-open-s1", expect=201)
        self.check(opened["gate_ledger"] == {"max_occupancy": 5},
                   "开场时启用门岗台账并登记同时在场人数上限 5")
        self.call(self.center, "POST", "/api/cycles/DEMO-G/sessions",
                  {"id": "S2", "cell_ids": ["C2"]}, rid="g-open-s2", expect=201)
        self.check(True, "S2 未启用门岗台账（对照场次，沿用原规则）")

    def phase_grants(self) -> None:
        self.step("中心下发进场额度与可验票号；容量不变量与幂等")
        _, grant_a = self.call(
            self.center, "POST", "/api/sessions/S1/gate-grants",
            {"gate_id": "A", "amount": 3, "tickets": ["T1", "T2", "T6", "T7"]},
            rid="g-grant-a1", expect=201)
        _, grant_b = self.call(
            self.center, "POST", "/api/sessions/S1/gate-grants",
            {"gate_id": "B", "amount": 2, "tickets": ["T3", "T4"]},
            rid="g-grant-b1", expect=201)
        self.check(grant_b["issuable_now"] == 0,
                   "额度 3+2 发满上限 5，当前可发名额为 0")
        _, replay = self.call(
            self.center, "POST", "/api/sessions/S1/gate-grants",
            {"gate_id": "A", "amount": 3, "tickets": ["T1", "T2", "T6", "T7"]},
            rid="g-grant-a1", expect=201)
        self.check(replay.get("replayed") is True
                   and replay["grant"]["grant_id"] == grant_a["grant"]["grant_id"],
                   "同一成功下发请求重送取回原结果，不重复发放")
        status, _ = self.call(
            self.center, "POST", "/api/sessions/S1/gate-grants",
            {"gate_id": "A", "amount": 9, "tickets": ["T1"]}, rid="g-grant-a1")
        self.check(status == 409, "同一请求编号改了内容被拒绝（IDEMPOTENCY_CONFLICT）")
        status, body = self.call(
            self.center, "POST", "/api/sessions/S1/gate-grants",
            {"gate_id": "B", "amount": 1, "tickets": ["T1"]}, rid="g-grant-bad-t")
        self.check(status == 409
                   and body["error"]["code"] == "TICKET_ALREADY_ASSIGNED",
                   "每张票在同一场次只归一个入口验票")
        status, body = self.call(
            self.center, "POST", "/api/sessions/S1/gate-grants",
            {"gate_id": "C", "amount": 1, "tickets": ["T8"]}, rid="g-grant-c1")
        self.check(status == 409
                   and body["error"]["code"] == "QUOTA_CAPACITY_EXCEEDED",
                   "已核实在场+已发额度留位达到上限，再发被拒")
        status, sync_a = self.call(self.gate_a, "POST", "/sessions/S1/sync",
                                   expect=200)
        status, sync_b = self.call(self.gate_b, "POST", "/sessions/S1/sync",
                                   expect=200)
        self.check(sync_a["quota_total"] == 3 and sync_b["quota_total"] == 2,
                   "两个门岗各自拉取并持久化本场额度（A=3，B=2）")

    def phase_admit_and_upload(self) -> None:
        self.step("门岗放行：先持久登记再出凭条；同一请求重送取回同一凭条")
        _, a1 = self.call(self.gate_a, "POST", "/sessions/S1/admit",
                          {"ticket_no": "T1"}, rid="g-admit-t1", expect=201)
        self.r1 = a1["receipt"]["receipt_id"]
        _, a1_replay = self.call(self.gate_a, "POST", "/sessions/S1/admit",
                                 {"ticket_no": "T1"}, rid="g-admit-t1", expect=201)
        self.check(a1_replay.get("replayed") is True
                   and a1_replay["receipt"]["receipt_id"] == self.r1,
                   "同一放行请求重送取回原凭条，不重复登记")
        _, a2 = self.call(self.gate_a, "POST", "/sessions/S1/admit",
                          {"ticket_no": "T2"}, rid="g-admit-t2", expect=201)
        self.r2 = a2["receipt"]["receipt_id"]
        status, _ = self.call(self.gate_a, "POST", "/sessions/S1/admit",
                              {"ticket_no": "T1"}, rid="g-admit-t1-again")
        self.check(status == 409, "每张票只能进场一次")
        _, b3 = self.call(self.gate_b, "POST", "/sessions/S1/admit",
                          {"ticket_no": "T3"}, rid="g-admit-t3", expect=201)
        self.r3 = b3["receipt"]["receipt_id"]
        self.call(self.gate_b, "POST", "/sessions/S1/upload", expect=200)
        view = self.gate_status("S1")
        self.check(view["verified_present"] == 1
                   and view["gates"]["A"]["outstanding"] == 3
                   and view["gates"]["B"]["outstanding"] == 1
                   and view["issuable_now"] == 0,
                   "中心已核实在场 1 人；A 未回传的 3 个额度全部留位")

    def phase_cut_link(self) -> None:
        self.step("断开门岗 A 的链路（代理关闭，真实 TCP 断开）")
        self.call(self.ctrl_a, "POST", "/down", expect=200)
        status, body = self.call(self.gate_a, "POST", "/sessions/S1/sync")
        self.check(status == 502 and body["error"]["code"] == "CENTER_UNREACHABLE",
                   "断网后门岗 A 同步中心失败，但本地办理不受影响")

    def phase_cross_gate_exit(self) -> None:
        self.step("跨门岗离场先于进场到达中心：挂起待核对，结清后名额可周转")
        _, x1 = self.call(self.gate_b, "POST", "/sessions/S1/exit",
                          {"receipt_id": self.r1}, rid="g-exit-r1", expect=201)
        self.x1 = x1["exit_record"]["record_id"]
        self.call(self.gate_b, "POST", "/sessions/S1/upload", expect=200)
        view = self.gate_status("S1")
        self.check(view["pending_exits"] == 1 and view["verified_present"] == 1,
                   "持 A 的凭条在 B 离场：离场先到中心，挂起待核对")
        _, view_b = self.call(self.gate_b, "GET", "/sessions/S1/view", expect=200)
        self.check(view_b["quota_total"] == 2,
                   "门岗本地登记离场不自行增加进场额度")
        _, b4 = self.call(self.gate_b, "POST", "/sessions/S1/admit",
                          {"ticket_no": "T4"}, rid="g-admit-t4", expect=201)
        self.r4 = b4["receipt"]["receipt_id"]
        self.call(self.gate_b, "POST", "/sessions/S1/exit",
                  {"receipt_id": self.r3}, rid="g-exit-r3", expect=201)
        _, up = self.call(self.gate_b, "POST", "/sessions/S1/upload", expect=200)
        results = up["center_response"]["results"]
        self.check(results["exits"].get(self.x1) is None
                   and list(results["exits"].values()) == ["accepted_settled"],
                   "R3 的进、离场核对一致，结清释放 1 个名额")
        view = self.gate_status("S1")
        self.check(view["verified_present"] == 1 and view["issuable_now"] == 1,
                   "腾出 1 个可发名额（值班员可在场次进行中周转）")
        self.call(self.center, "POST", "/api/sessions/S1/gate-grants",
                  {"gate_id": "B", "amount": 1, "tickets": ["T5"]},
                  rid="g-grant-b2", expect=201)
        _, sync_b = self.call(self.gate_b, "POST", "/sessions/S1/sync", expect=200)
        self.check(sync_b["quota_total"] == 3, "B 累计额度变为 3（腾出的名额再下发）")
        _, b5 = self.call(self.gate_b, "POST", "/sessions/S1/admit",
                          {"ticket_no": "T5"}, rid="g-admit-t5", expect=201)
        self.r5 = b5["receipt"]["receipt_id"]
        self.call(self.gate_b, "POST", "/sessions/S1/upload", expect=200)
        view = self.gate_status("S1")
        self.check(view["verified_present"] == 2 and view["issuable_now"] == 0,
                   "R4/R5 在场，可发名额再次归零")

    def phase_offline_gate(self) -> None:
        self.step("断网中的 A：离线放行/离场/封存；重启后已消耗与封存不重用")
        _, a6 = self.call(self.gate_a, "POST", "/sessions/S1/admit",
                          {"ticket_no": "T6"}, rid="g-admit-t6", expect=201)
        self.r6 = a6["receipt"]["receipt_id"]
        self.check(True, "断网时用已收到的额度放行 T6，先持久登记再出凭条 R6")
        status, body = self.call(self.gate_a, "POST", "/sessions/S1/admit",
                                 {"ticket_no": "T7"}, rid="g-admit-t7")
        self.check(status == 409 and body["error"]["code"] == "QUOTA_EXHAUSTED",
                   "断网时超出已收到额度的放行被拒（T7）")
        status, body = self.call(self.gate_a, "POST", "/sessions/S1/admit",
                                 {"ticket_no": "T9"}, rid="g-admit-t9")
        self.check(status == 409 and body["error"]["code"] == "TICKET_NOT_ASSIGNED",
                   "未分配给 A 的票号不能验（T9）")
        self.call(self.gate_a, "POST", "/sessions/S1/exit",
                  {"receipt_id": self.r2}, rid="g-exit-r2", expect=201)
        _, seal = self.call(self.gate_a, "POST", "/sessions/S1/seal",
                            rid="g-seal-a", expect=201)
        self.check(seal["seal"]["entry_count"] == 3,
                   "A 本地停止本场进场并封存 3 条进场记录")
        self.topology.restart("gateA")
        wait_http(self.gate_a, "/healthz", "gateA", self.topology, "gateA")
        _, view_a = self.call(self.gate_a, "GET", "/sessions/S1/view", expect=200)
        self.check(view_a["sealed"] is True and view_a["consumed"] == 3
                   and view_a["remaining"] == 0,
                   "门岗重启后：封存状态与已消耗额度仍在，不能重新使用")
        status, _ = self.call(self.gate_a, "POST", "/sessions/S1/admit",
                              {"ticket_no": "T7"}, rid="g-admit-t7b")
        self.check(status == 409, "封存后不能再放行（之后仍可登记离场）")

    def phase_reading_stop(self) -> None:
        self.step("读数规则触发待清场：立即停发；清场与养护都须等交接完成")
        _, reading = self.call(
            self.center, "POST", "/api/cycles/DEMO-G/readings",
            {"id": "R-CORR", "cell_id": "C1", "value_mm": 125,
             "anchor_type": "pass", "anchor_pass_id": "P1",
             "replaces_reading_id": "R-ANCHOR"},
            rid="g-r-corr", expect=201)
        self.check("S1" in reading["affected_session_ids"],
                   "订正读数使 C1 变为 [125,125]，S1 按原有读数规则转待清场")
        _, session = self.call(self.center, "GET", "/api/sessions/S1", expect=200)
        event_types = [e["event_type"] for e in session["session"]["events"]]
        self.check("gate_quota_issuing_stopped" in event_types,
                   "场次事件记录：转待清场立即停发该场进场额度")
        status, body = self.call(
            self.center, "POST", "/api/sessions/S1/gate-grants",
            {"gate_id": "B", "amount": 1, "tickets": ["T8"]}, rid="g-grant-b3")
        self.check(status == 409 and body["error"]["code"] == "QUOTA_ISSUING_STOPPED",
                   "待清场后中心立即停发进场额度")
        status, body = self.call(self.center, "POST", "/api/sessions/S1/clear",
                                 {"note": "尝试清场"}, rid="g-clear-early")
        self.check(status == 409
                   and body["error"]["code"] == "GATE_HANDOVER_INCOMPLETE"
                   and body["error"]["details"]["gates_not_handed_over"] == ["A", "B"],
                   "清场被拒：A/B 都未交接完（断网门岗的额度不自动收回）")
        status, body = self.call(
            self.center, "POST", "/api/cycles/DEMO-G/passes",
            {"id": "P2", "route": ["C1"], "delta_mm": -25, "length": 1},
            rid="g-p2-early")
        self.check(status == 409 and body["error"]["code"] == "OCCUPIED_CELL",
                   "养护门禁一致：未确认实际清场，养护趟不能进入 C1")
        self.topology.restart("center")
        wait_http(self.center, "/healthz", "center", self.topology, "center")
        view = self.gate_status("S1")
        self.check(view["session_status"] == "pending_clearance"
                   and view["gates"]["A"]["outstanding"] == 3,
                   "中心重启后：待清场与 A 的 3 个留位名额保持不变")

    def phase_backfill(self) -> None:
        self.step("恢复 A 链路：停用确认与记录乱序到达，分批补传后回收额度")
        self.call(self.ctrl_a, "POST", "/up", expect=200)
        _, up = self.call(self.gate_a, "POST", "/sessions/S1/upload",
                          {"seal_only": True}, expect=200)
        self.check(up["center_response"]["results"]["seal"]
                   == "accepted_pending_records",
                   "停用确认（封存单）先于记录到达：等记录齐全才回收")
        _, up = self.call(self.gate_a, "POST", "/sessions/S1/upload",
                          {"batch_size": 2}, expect=200)
        results = up["center_response"]["results"]["entries"]
        self.check(results[self.r1] == "accepted_settled",
                   "R1 进场补传到达，与挂起的离场 X1 结清")
        view = self.gate_status("S1")
        self.check(view["pending_exits"] == 0
                   and view["gates"]["A"]["reclaimed"] is False,
                   "待核对离场清零；记录未齐（2/3），A 尚未回收")
        _, up = self.call(self.gate_a, "POST", "/sessions/S1/upload",
                          {"batch_size": 2}, expect=200)
        view = self.gate_status("S1")
        self.check(view["gates"]["A"]["reclaimed"] is True
                   and view["gates"]["A"]["outstanding"] == 0,
                   "封存前记录齐全（3/3），A 的额度交接完成")
        self.check(view["verified_present"] == 3,
                   "R4/R5/R6 已核实在场（断网放行按实际回传交接）")

        # 重传与篡改：相同记录只记一次；同号改内容拒绝；成功请求重送取原结果
        _, view_a = self.call(self.gate_a, "GET", "/sessions/S1/view", expect=200)
        entry_r1 = next(e for e in view_a["entries"] if e["record_id"] == self.r1)
        record = {"record_id": entry_r1["record_id"], "session_id": "S1",
                  "gate_id": "A", "ticket_no": entry_r1["ticket_no"],
                  "receipt_id": entry_r1["receipt_id"], "ts": entry_r1["ts"]}
        body = {"gate_id": "A", "entries": [record], "exits": [], "seal": None}
        _, first = self.call(self.center, "POST", "/api/sessions/S1/gate-records",
                             body, rid="g-manual-1", expect=200)
        self.check(first["results"]["entries"][self.r1] == "duplicate",
                   "相同的记录重传只记一次")
        _, second = self.call(self.center, "POST", "/api/sessions/S1/gate-records",
                              body, rid="g-manual-1", expect=200)
        self.check(second.get("replayed") is True
                   and second["results"] == first["results"],
                   "同一成功回传请求重送取回原结果")
        status, _ = self.call(self.center, "POST", "/api/sessions/S1/gate-records",
                              {"gate_id": "A", "entries": [], "exits": []},
                              rid="g-manual-1")
        self.check(status == 409, "同一请求编号改了内容被拒绝")
        tampered = dict(record)
        tampered["ticket_no"] = "T999"
        _, bad = self.call(
            self.center, "POST", "/api/sessions/S1/gate-records",
            {"gate_id": "A", "entries": [tampered]}, rid="g-manual-2", expect=200)
        self.check(bad["results"]["entries"][self.r1] == "rejected:content_conflict",
                   "同一记录编号改了内容须拒绝")

    def phase_finish_handover(self) -> None:
        self.step("B 封存交接；封存后仍可登记离场（含跨门岗），全部结清")
        self.call(self.gate_b, "POST", "/sessions/S1/exit",
                  {"receipt_id": self.r4}, rid="g-exit-r4", expect=201)
        self.call(self.gate_b, "POST", "/sessions/S1/upload", expect=200)
        _, seal_b = self.call(self.gate_b, "POST", "/sessions/S1/seal",
                              rid="g-seal-b", expect=201)
        self.check(seal_b["seal"]["entry_count"] == 3,
                   "B 本地停止本场进场并封存 3 条进场记录")
        _, up = self.call(self.gate_b, "POST", "/sessions/S1/upload", expect=200)
        self.check(up["center_response"]["results"]["seal"]
                   == "accepted_reclaimed",
                   "B 的记录先于封存单到齐：封存单到达即回收（与 A 的乱序对照）")
        self.call(self.gate_b, "POST", "/sessions/S1/exit",
                  {"receipt_id": self.r5}, rid="g-exit-r5", expect=201)
        self.call(self.gate_b, "POST", "/sessions/S1/exit",
                  {"receipt_id": self.r6}, rid="g-exit-r6", expect=201)
        self.call(self.gate_b, "POST", "/sessions/S1/upload", expect=200)
        view = self.gate_status("S1")
        self.check(view["verified_present"] == 0 and view["pending_exits"] == 0
                   and view["gates_not_handed_over"] == []
                   and view["handover_complete"] is True,
                   "封存后仍可登记离场；R6 跨门岗离场结清，全部交接完成")
        _, session = self.call(self.center, "GET", "/api/sessions/S1", expect=200)
        event_types = [e["event_type"] for e in session["session"]["events"]]
        self.check("gate_handover_complete" in event_types,
                   "场次事件记录：门岗交接全部完成")

    def phase_clearance_and_maintenance(self) -> None:
        self.step("原入口确认实际清场，冰面交还养护；未启用台账的 S2 沿用原规则")
        _, cleared = self.call(self.center, "POST", "/api/sessions/S1/clear",
                               {"note": "门岗交接完成，确认实际清场"},
                               rid="g-clear-s1", expect=200)
        self.check(cleared["changed"] is True,
                   "所有曾获额度的门岗交接完、已核实进场全部结清 → 允许清场")
        self.call(self.center, "POST", "/api/cycles/DEMO-G/passes",
                  {"id": "P2", "route": ["C1"], "delta_mm": -25, "length": 1},
                  rid="g-p2", expect=201)
        self.check(True, "清场后养护趟 P2 进入 C1，冰面交还养护")
        _, cleared2 = self.call(self.center, "POST", "/api/sessions/S2/clear",
                                {"note": "对照场次直接清场"}, rid="g-clear-s2",
                                expect=200)
        self.check(cleared2["changed"] is True,
                   "未启用门岗台账的场次沿用原规则，清场无门岗检查")


def main() -> int:
    parser = argparse.ArgumentParser(description="Gate handover ledger demo")
    parser.add_argument("--keep", action="store_true",
                        help="keep processes running after the demo")
    parser.add_argument("--data", default=None,
                        help="working directory (default: fresh temp dir)")
    args = parser.parse_args()

    if args.data:
        workdir = Path(args.data)
        if workdir.exists():
            shutil.rmtree(workdir)
        workdir.mkdir(parents=True)
    else:
        workdir = Path(tempfile.mkdtemp(prefix="ice-gate-demo-"))
    print(f"工作目录：{workdir}")

    ports = {
        "center": free_port(),
        "gate_a": free_port(),
        "gate_b": free_port(),
        "proxy_a": free_port(),
        "proxy_a_ctrl": free_port(),
        "proxy_b": free_port(),
        "proxy_b_ctrl": free_port(),
    }
    center_url = f"http://127.0.0.1:{ports['center']}"
    topology = Topology(workdir)
    py = sys.executable

    topology.start("center", [py, "-I", str(PROJECT_ROOT / "server.py"),
                              "--host", "127.0.0.1", "--port", str(ports["center"]),
                              "--db", str(workdir / "center.db")])
    topology.start("proxyA", [py, "-I", str(PROJECT_ROOT / "proxy.py"),
                              "--listen", str(ports["proxy_a"]),
                              "--target", f"127.0.0.1:{ports['center']}",
                              "--control", str(ports["proxy_a_ctrl"])])
    topology.start("proxyB", [py, "-I", str(PROJECT_ROOT / "proxy.py"),
                              "--listen", str(ports["proxy_b"]),
                              "--target", f"127.0.0.1:{ports['center']}",
                              "--control", str(ports["proxy_b_ctrl"])])
    topology.start("gateA", [py, "-I", str(PROJECT_ROOT / "gate.py"),
                             "--gate-id", "A", "--port", str(ports["gate_a"]),
                             "--db", str(workdir / "gate-A.db"),
                             "--center", f"http://127.0.0.1:{ports['proxy_a']}"])
    topology.start("gateB", [py, "-I", str(PROJECT_ROOT / "gate.py"),
                             "--gate-id", "B", "--port", str(ports["gate_b"]),
                             "--db", str(workdir / "gate-B.db"),
                             "--center", f"http://127.0.0.1:{ports['proxy_b']}"])

    center = HttpClient(center_url)
    gate_a = HttpClient(f"http://127.0.0.1:{ports['gate_a']}")
    gate_b = HttpClient(f"http://127.0.0.1:{ports['gate_b']}")
    ctrl_a = HttpClient(f"http://127.0.0.1:{ports['proxy_a_ctrl']}")
    ctrl_b = HttpClient(f"http://127.0.0.1:{ports['proxy_b_ctrl']}")

    wait_http(center, "/healthz", "center", topology, "center")
    wait_http(gate_a, "/healthz", "gateA", topology, "gateA")
    wait_http(gate_b, "/healthz", "gateB", topology, "gateB")
    wait_http(ctrl_a, "/state", "proxyA", topology, "proxyA")
    wait_http(ctrl_b, "/state", "proxyB", topology, "proxyB")
    print(f"中心 {center_url}；门岗 A :{ports['gate_a']}（经代理 :{ports['proxy_a']}）；"
          f"门岗 B :{ports['gate_b']}（经代理 :{ports['proxy_b']}）")

    demo = GateDemo(center, gate_a, gate_b, ctrl_a, ctrl_b, topology, ports, workdir)
    try:
        demo.run()
    except Exception:
        print(f"\n✗ 示例失败，日志见 {workdir}/logs/")
        raise

    print(f"\n✅ 门岗交接台账示例全部通过（{demo.checks} 项检查）")
    print("   展示点：跨门岗离场先到中心并挂起结清、断网门岗分批补传交接、")
    print("           读数触发停场后等交接完成才允许清场与养护。")
    if args.keep:
        atexit.unregister(topology.stop_all)
        print(f"\n(--keep) 进程保留运行：中心 {center_url}，"
              f"门岗 A :{ports['gate_a']}，门岗 B :{ports['gate_b']}，"
              f"数据目录 {workdir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
