# 社区冰场分区养护台账后端

一个只模拟台账的本地 Python HTTP 后端：用整数毫米登记格厚与开放闭区间，枚举刮冰机趟长的所有可能情况，约束迟到/订正读数，计算每格当前可能厚度区间，并管理“开放场次 → 待清场 → 实际清场”的状态。

- 语言：Python 3.11（仅标准库；无需 pip 安装依赖）
- 存储：SQLite（WAL，文件持久化，重启后继续办理）
- 并发：多线程 HTTP 服务 + SQLite `BEGIN IMMEDIATE` + 进程内写锁 + 请求号幂等表
- 默认监听：`http://127.0.0.1:8080`

## 1. 运行方式

```bash
cd /workspace/ice_rink_ledger

# 方式一：使用启动脚本（默认数据库 data/ledger.db）
./run.sh

# 方式二：直接运行
python3 -I server.py \
  --host 127.0.0.1 \
  --port 8080 \
  --db data/ledger.db
```

健康检查：

```bash
curl -sS http://127.0.0.1:8080/healthz
# {"ok": true, "service": "ice-rink-ledger"}
```

停止服务按 `Ctrl+C`。所有已成功提交的操作和请求号结果都在 SQLite 文件中；停止后再次启动同一数据库即可继续。

如需换端口或数据库：

```bash
PORT=18080 ICE_LEDGER_DB=/tmp/ice.db ./run.sh
```

## 2. 可复现 HTTP 示例

### 自动端到端演示（推荐）

```bash
cd /workspace/ice_rink_ledger

# 自动启动临时服务、跑完整剧情、重启同一数据库、跑并发检查
python3 -I examples/demo.py

# 或对已经运行的服务执行（会使用带随机后缀的周期 ID，可重复运行）
python3 -I examples/demo.py --base-url http://127.0.0.1:8080
```

该脚本会打印等价 `curl` 命令、关键响应和断言；本次验证的完整输出保存在：

- `examples/demo_transcript.txt`：Python 端到端演示与并发/重启检查
- `examples/curl_walkthrough.txt`：Shell + curl 剧本的完整输出

纯 curl 剧本也可以直接运行（它会自建临时数据库和临时端口，结束时杀掉服务）：

```bash
bash examples/curl_walkthrough.sh
```

离线规则测试：

```bash
python3 -I tests/test_ledger.py
```

### 示例剧情如何对应题目三个展示点

演示周期 `DEMO` 有 4 格，拓扑为 `C1-C2-C3-C4`，所有阈值均由请求输入：

| 格 | 初始厚度 | 可开放闭区间 |
|---|---:|---:|
| C1 | 100 | `[102, 118]` |
| C2 | 100 | `[90, 110]` |
| C3 | 100 | `[90, 110]` |
| C4 | 100 | `[60, 80]` |

养护趟：

1. `P1`：路线 `[C1,C2,C3]`，每经过一格 `+10 mm`，可能长度 `[0,1,2,3]`。
2. `P2`：路线 `[C3,C4]`，每经过一格 `+10 mm`，可能长度 `[0,1]`。`P1` 与 `P2` 共用测点/格 `C3`。
3. `P3`：路线 `[C4]`，变化 `-30 mm`，精确长度 `1`，展示厚度可减少。
4. 迟报读数 `R-LATE`：`C3=110`，锚点为 `P1` 结束后（提交时 `P2/P3` 已登记）。该读数迫使 `P1` 走到长度 3，于是 `C1` 从原来的可能区间 `[100,110]` 收窄为 `[110,110]`，进入开放区间 `[102,118]`。这就是“迟报读数改变另一格 C1 的开放资格”。
5. 值班员据此开 `S1-C1=["C1"]`，响应和场次详情保存当时依据 `C1=[110,110]`、区间 `[102,118]`。
6. 共用测点的第二个读数 `R-SHARED`：`C3=110`，锚点为 `P2` 结束后。结合 `R-LATE`，可解释为“`P1` 到达 C3 加 10，而 `P2` 为空”，最终只剩一个完整情况。
7. 订正 `R-CORR-1` 替换 `R-LATE`，把同一 `P1` 锚点的 `C3` 读数从 `110` 改为 `100`。新约束允许 `P1` 长度为 `0/1/2`，并与 `R-SHARED` 一起迫使 `P2` 长度为 1；`C1` 的当前可能范围变回 `[100,110]`，最小值 `100 < 102`。同一次提交把 `S1-C1` 改为 `pending_clearance`，并写入原因和事件。原 `R-LATE` 保留为 `superseded`，新读数成为 `active`。
8. 此时尝试登记可能经过 C1 的新趟 `P4-BLOCKED`，返回 `409 OCCUPIED_CELL`；尝试另开 C1 场次返回 `409 SESSION_OVERLAP`。这说明“订正后到清场前为何仍不能养护”：即使厚度数字后来恢复，未确认实际清场的场次仍占格，人员/清场状态是独立硬门禁。同一时刻，与 `S1-C1` 不重叠且厚度仍为 70 mm 的 C4 可正常开出 `S3-C4-DISJOINT`，证明没有冲突的区域照常办理。
9. 第二次订正把读数改回 `110`，C1 重新满足开放区间，但 `S1-C1` 仍为 `pending_clearance`，并追加 `qualification_restored` 事件；新开场次和新趟仍被拒绝。
10. `POST /api/sessions/S1-C1/clear` 确认实际清场后，状态变为 `cleared`。随后登记 `P4=[C1,C2] +5` 精确全长，C1 变为 `115`，再另开 `S2-C1-REOPEN` 成功。

关键状态码可在 `examples/curl_walkthrough.txt` 中核对：步骤 5 为 `422`，步骤 9/12/14 为 `409`，订正步骤 11 后场次进入待清场，清场步骤 15 为 `200`。

> 约束单调性说明：新增读数只会删除不满足读数的世界，因此通常只会收窄区间；替换读数会改变约束，可能允许之前被排除的世界，使区间重新变宽并导致在场场次失去资格。本后端两种操作都在一个事务内求解，若没有任何完整情况成立则整次提交回滚。

## 3. 核心判定规则

### 3.1 周期、格与趟

- 一个周期最多 8 个格。
- 每格登记整数 `initial_mm` 和闭区间 `open_min_mm <= open_max_mm`；阈值完全由值班员输入。
- 路线中的格必须已登记；同一趟路线内不得重复格。
- 若建周期时提供 `edges` 邻接表，路线相邻格必须在 `edges` 中；不提供 `edges` 时，服务端按请求声明的相邻路线接受并校验已知格/不重复。
- 每趟有一个整数 `delta_mm`，可正可负；路线前缀每经过一格就给该格加一次该趟变化。
- 趟按登记顺序赋 `seq=1,2,...`，即结束顺序。
- 每趟长度可用：
  - `"length": 3`：精确前缀长度；或
  - `"possible_lengths": [0,1,2,3]`：可能长度集合，自动去重排序。
- 长度必须在 `0..route.length`；`0` 表示空趟。
- 一个周期中，报多个可能长度的趟最多 5 趟。每条路线最多 8 格，因此分支数最多 `9^5=59049`，直接枚举所有完整情况。

### 3.2 读数与时间锚点

读数格式：

```json
{
  "id": "R-LATE",
  "cell_id": "C3",
  "value_mm": 110,
  "anchor_type": "pass",
  "anchor_pass_id": "P1"
}
```

周期初始锚点：

```json
{ "cell_id": "C1", "value_mm": 100, "anchor_type": "initial" }
```

也支持 `anchor: {"type":"pass","pass_id":"P1"}` 或 `anchor_seq`。锚点表示取样前最后结束的趟；读数按该趟结束后的厚度解释。迟到读数可以在更晚的趟已登记后提交，仍约束历史锚点状态。

替换读数：

```json
{
  "cell_id": "C3",
  "value_mm": 100,
  "anchor_type": "pass",
  "anchor_pass_id": "P1",
  "replaces_reading_id": "R-LATE"
}
```

被替换读数不会删除：原记录状态变为 `superseded`，新记录为 `active`，并记录 `superseded_by`。只有当前有效读数可被替换。

### 3.3 可行性与当前可能区间

对每个长度组合：

1. 从各格初始厚度开始。
2. 按趟顺序模拟实际前缀中的每一个经过步骤。
3. 每次厚度变化后检查 `thickness >= 0`；任何中间步骤为负，该完整情况无效。
4. 在周期初始和每个锚点趟结束后，检查所有有效读数是否等于当时厚度。
5. 所有检查通过的组合才是可行完整情况。

若可行情况数为 0，提交读数/替换/登记趟等操作返回：

```http
HTTP/1.1 422 Unprocessable Entity
{
  "error": {
    "code": "INFEASIBLE_SUBMISSION",
    "message": "the submitted data has no complete traversal scenario ...",
    "details": { "total_scenarios": 8, "first_conflict": { ... } }
  }
}
```

事务回滚，本次新增/替换/状态变更全部不生效。

查询：

```bash
curl -sS http://127.0.0.1:8080/api/cycles/DEMO/thickness
```

返回每格在所有可行情况下的实际最小/最大厚度，以及总情况数和可行情况数。

### 3.4 开放场次

开一场时，请求中的每一格都必须满足：

```text
possible_min_mm >= open_min_mm
possible_max_mm <= open_max_mm
```

即所有可能情况下都在闭区间内。否则整次开场拒绝，返回 `422 SESSION_NOT_OPENABLE` 和每格失败原因。

开场成功后保存 `basis`：每格当时的 `possible_min/max`、`open_min/max`。以后可通过场次详情查询，不受后续读数/订正影响。

场次状态：

```text
active ──读数新增/订正导致任一组格失去资格──> pending_clearance
active 或 pending_clearance ──值班员确认实际清场──> cleared
```

- 与任何 `active` 或 `pending_clearance` 场次有格重叠的新开场请求返回 `409 SESSION_OVERLAP`。
- 读数提交/订正成功并重新求解后，服务端在同一事务内检查所有未清场场次；若 `active` 场次失去资格，立即改为 `pending_clearance`，写入：
  - 触发读数 ID/替换关系/请求号/时间；
  - 每格当时区间与开放区间；
  - `pending_clearance` 事件。
- 已 `pending_clearance` 的场次即使因后续订正恢复资格，也不会自动回到 `active`；会追加 `qualification_restored` 事件，但必须先确认清场，再用新请求另开一场。
- 新登记趟的“可能经过范围”是其报告长度集合的前缀并集（即路线前 `max(lengths)` 格）。若其中包含任何未清场场次的格，返回 `409 OCCUPIED_CELL`。这覆盖“场次暂时停场/已待清场但尚未确认清场”的情况。
- `cleared` 后，格不再被占用；可以登记养护趟，也可以在当前全部可能厚度满足区间后另开新场。

### 3.5 请求号幂等

所有 `POST` 操作都必须带 `request_id`（JSON 字段或 `X-Request-Id` 头）。

- 同一 `request_id` + 同一方法/路径/请求内容哈希：返回首次成功办理的状态码和响应体，并在响应中加 `"replayed": true`；不会重复创建周期/趟/读数/场次或重复状态流转。
- 同一 `request_id` 但内容不同：返回 `409 IDEMPOTENCY_CONFLICT`。
- 幂等记录持久化在 SQLite `idempotency_keys` 表，重启后仍可取回原结果。
- 校验失败的请求不写成功幂等记录；修正内容后可重新提交。

## 4. HTTP API

所有请求/响应均为 JSON。 mutation 示例均带 `X-Request-Id`，也可把 `request_id` 放在 JSON body 中。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/healthz` | 健康检查 |
| POST | `/api/cycles` | 登记周期、格、初始厚度、开放区间、邻接表 |
| GET | `/api/cycles` | 列出周期 |
| GET | `/api/cycles/{cycle_id}` | 周期完整台账（格、趟、读数、场次、事件） |
| GET | `/api/cycles/{cycle_id}/thickness` | 查询每格当前可能厚度 min/max |
| POST | `/api/cycles/{cycle_id}/passes` | 登记一趟养护及其可能长度 |
| POST | `/api/cycles/{cycle_id}/readings` | 提交迟到读数或替换指定读数 |
| GET | `/api/cycles/{cycle_id}/sessions` | 列出场次 |
| POST | `/api/cycles/{cycle_id}/sessions` | 指定格组开一场 |
| GET | `/api/sessions/{session_id}` | 查询场次依据、待清场原因、状态和事件 |
| POST | `/api/sessions/{session_id}/clear` | 值班员确认实际清场 |
| GET | `/api/requests/{request_id}` | 查询某请求号保存的原办理结果 |

### 创建周期

```bash
curl -sS -X POST http://127.0.0.1:8080/api/cycles \
  -H 'Content-Type: application/json' \
  -H 'X-Request-Id: req-cycle-001' \
  --data '{
    "id": "CYCLE-1",
    "name": "北冰场一区",
    "cells": [
      {"id": "A1", "initial_mm": 100, "open_min_mm": 90, "open_max_mm": 110},
      {"id": "A2", "initial_mm": 100, "open_min_mm": 90, "open_max_mm": 110}
    ],
    "edges": [["A1", "A2"]]
  }'
```

### 登记趟

```bash
curl -sS -X POST http://127.0.0.1:8080/api/cycles/CYCLE-1/passes \
  -H 'Content-Type: application/json' \
  -H 'X-Request-Id: req-pass-001' \
  --data '{
    "id": "P1",
    "route": ["A1", "A2"],
    "delta_mm": 5,
    "possible_lengths": [0, 1, 2]
  }'
```

精确趟长可改用 `"length": 2`。

### 提交迟到/订正读数

```bash
curl -sS -X POST http://127.0.0.1:8080/api/cycles/CYCLE-1/readings \
  -H 'Content-Type: application/json' \
  -H 'X-Request-Id: req-reading-late-001' \
  --data '{
    "id": "R1",
    "cell_id": "A2",
    "value_mm": 105,
    "anchor_type": "pass",
    "anchor_pass_id": "P1"
  }'
```

订正时增加 `"replaces_reading_id": "R1"`。响应中包含更新后的 `evaluation.ranges`、全部场次和 `affected_session_ids`；若某活动场次因此失格，其状态已在同一事务中变为 `pending_clearance`。

### 开场与清场

```bash
curl -sS -X POST http://127.0.0.1:8080/api/cycles/CYCLE-1/sessions \
  -H 'Content-Type: application/json' \
  -H 'X-Request-Id: req-session-001' \
  --data '{"id":"S1","cell_ids":["A1","A2"]}'

curl -sS http://127.0.0.1:8080/api/sessions/S1

curl -sS -X POST http://127.0.0.1:8080/api/sessions/S1/clear \
  -H 'Content-Type: application/json' \
  -H 'X-Request-Id: req-clear-001' \
  --data '{"note":"值班员确认人员撤离、实际清场完成"}'
```

### 错误码

| HTTP | code | 含义 |
|---:|---|---|
| 400 | `VALIDATION_ERROR` / `INVALID_JSON` / `REQUEST_ID_REQUIRED` | 请求字段或 JSON 不合法 |
| 404 | `CYCLE_NOT_FOUND` / `SESSION_NOT_FOUND` / `ANCHOR_PASS_NOT_FOUND` | 资源不存在 |
| 409 | `IDEMPOTENCY_CONFLICT` | 请求号已用于不同内容 |
| 409 | `SESSION_OVERLAP` | 与未清场场次重叠 |
| 409 | `OCCUPIED_CELL` | 新趟可能进入未清场场次的格 |
| 409 | `READING_NOT_ACTIVE` / `SESSION_EXISTS` / `CYCLE_EXISTS` | 状态或唯一资源冲突 |
| 422 | `INFEASIBLE_SUBMISSION` | 没有任何完整情况满足读数和非负厚度 |
| 422 | `SESSION_NOT_OPENABLE` | 组内至少一格不能在所有情况下落入开放区间 |
| 422 | `AMBIGUOUS_PASS_LIMIT` | 多可能长度趟超过 5 趟 |

## 5. 并发、事务与重启

- HTTP 层使用 `ThreadingHTTPServer`，每个请求独立线程。
- 所有写操作在一个 SQLite `BEGIN IMMEDIATE` 事务中完成“幂等检查 → 校验 → 写入 → 求解 → 场次状态联动 → 保存幂等结果”。
- 进程内 `RLock` 进一步串行化本进程的写事务；SQLite busy timeout/WAL 处理多连接或多进程竞争。
- 端到端演示中的并发检查验证：8 个相同格开场恰好 1 个成功、7 个 `SESSION_OVERLAP`；8 个并发清场确认恰好 1 次 `changed=true`；8 个并发趟全部提交且 `seq` 为 `1..8`；8 个并发读数全部提交；对同一条有效读数的 8 个并发订正恰好 1 个成功、7 个收到 `READING_NOT_ACTIVE`。
- 演示还会终止服务进程并用同一 SQLite 文件重启，确认周期、趟、读数、场次状态和事件仍可查询。

## 6. 项目文件

```text
ice_rink_ledger/
├── run.sh                         # 启动脚本
├── server.py                      # stdlib HTTP 路由与 JSON 错误处理
├── service.py                     # 业务用例、幂等、事务、场次状态联动
├── solver.py                      # 完整情况枚举、非负检查、区间与开放判定
├── storage.py                     # SQLite schema、连接、序列化和读取模型
├── data/                          # 运行时 SQLite 数据库（默认 ledger.db）
├── examples/
│   ├── demo.py                    # 自动端到端 HTTP 演示（含重启/并发）
│   ├── curl_walkthrough.sh        # 可复现 curl 剧本
│   ├── demo_transcript.txt        # 本次 demo 输出
│   └── curl_walkthrough.txt       # 本次 curl 剧本输出
└── tests/
    └── test_ledger.py             # 原子拒绝、替换链、限制、幂等、重启等测试
```

本服务面向本地值班台模拟，不包含登录鉴权；默认只绑定回环地址。若改为 `--host 0.0.0.0` 暴露到网络，应先置于可信内网或反向代理鉴权之后。
