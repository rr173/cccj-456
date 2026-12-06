# 社区冰场台账后端（分区养护 + 租鞋预约）

一个只模拟台账的本地 Python HTTP 后端（仅标准库），包含两套共享同一 SQLite 数据库、同一请求号幂等表与同一写事务串行化机制的台账：

1. **分区养护台账**：用整数毫米登记格厚与开放闭区间，枚举刮冰机趟长的所有可能情况，约束迟到/订正读数，计算每格当前可能厚度区间，并管理“开放场次 → 待清场 → 实际清场”的状态（见下文第 1–6 节）。
2. **租鞋预约台账**：每双鞋有唯一编号、尺码、款式与可用/停用状态；团体预约给出整数时刻的半开时段 `[start, end)` 与每位成员可接受的“尺码+款式”组合；值班员单向推进整数台账时钟（初始 0），系统按原受理顺序贪心保留整组订单（承诺 / 待调剂），支持整组逐人实际领鞋、逐双归还与修理、逾期鞋冻结、取消/失效、重算恢复，以及为新单重排尚未领鞋订单的拟分配（见下文第 7–13 节）。

- 语言：Python 3.11（仅标准库；无需 pip 安装依赖）
- 存储：SQLite（WAL，文件持久化，重启后继续办理实际占用和待调剂订单）
- 并发：多线程 HTTP 服务 + SQLite `BEGIN IMMEDIATE` + 进程内写锁（两套台账共享同一把锁）+ 请求号幂等表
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

### 租鞋预约台账的可复现示例（第二部分）

```bash
cd /workspace/ice_rink_ledger

# 自动启动临时服务、跑完整租鞋剧情（三个规定展示点 + 幂等/重启/并发）
python3 -I examples/rental_demo.py

# 或对已运行的服务执行（带随机后缀 ID 与时钟偏移，可重复运行）
python3 -I examples/rental_demo.py --base-url http://127.0.0.1:8080

# 纯 curl 租鞋剧本（自建临时库/端口，输出精简摘要，原始 JSON 留在临时目录）
bash examples/rental_curl_walkthrough.sh

# 租鞋规则离线测试（10 个用例，含三个剧情的精确断言与并发/重启）
python3 -I tests/test_rental.py

# 养护台账离线规则测试（6 个用例）
python3 -I tests/test_ledger.py
```

本次验证保存的完整输出：

- `examples/rental_demo_transcript.txt`：Python 租鞋端到端演示（130 项检查全部通过，含重启与 8 线程并发）
- `examples/rental_curl_walkthrough.txt`：Shell + curl 租鞋剧本的完整摘要输出

租鞋剧情的三个规定展示点与精确数字见[第 8 节](#8-租鞋示例剧情三个规定展示点)。

### 养护台账示例剧情如何对应题目三个展示点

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
├── run.sh                         # 启动脚本（同时启用养护与租鞋两套台账）
├── server.py                      # stdlib HTTP 路由与 JSON 错误处理（两套 API）
├── service.py                     # 养护台账业务用例、幂等、事务、场次状态联动
├── solver.py                      # 养护：完整情况枚举、非负检查、区间与开放判定
├── rental.py                      # 租鞋：schema、预约取舍/重算、领还/修理/时钟、幂等
├── rental_solver.py               # 租鞋：带时间区间的整组鞋分配 CSP 精确求解（MRV 回溯）
├── storage.py                     # SQLite schema、连接、序列化和读取模型
├── data/                          # 运行时 SQLite 数据库（默认 ledger.db）
├── examples/
│   ├── demo.py                    # 养护自动端到端 HTTP 演示（含重启/并发）
│   ├── curl_walkthrough.sh        # 养护可复现 curl 剧本
│   ├── demo_transcript.txt        # 本次养护 demo 输出
│   ├── curl_walkthrough.txt       # 本次养护 curl 剧本输出
│   ├── rental_demo.py             # 租鞋自动端到端 HTTP 演示（三剧情+重启/并发）
│   ├── rental_curl_walkthrough.sh# 租鞋可复现 curl 剧本
│   ├── rental_demo_transcript.txt # 本次租鞋 demo 输出（130 项检查）
│   └── rental_curl_walkthrough.txt# 本次租鞋 curl 剧本输出
└── tests/
    ├── test_ledger.py             # 养护原子拒绝、替换链、限制、幂等、重启等测试
    └── test_rental.py             # 租鞋取舍贪心、三剧情、领还门禁、幂等、重启、并发
```

本服务面向本地值班台模拟，不包含登录鉴权；默认只绑定回环地址。若改为 `--host 0.0.0.0` 暴露到网络，应先置于可信内网或反向代理鉴权之后。

---

# 第二部分：租鞋预约台账

在同一 HTTP 服务、同一 SQLite 数据库中新增的租鞋台账，解决：团体预约能否兑现、实际领还登记、逾期后如何重新安排尚未领鞋的团体，以及按受理先后的整组保留/待调剂取舍。所有租鞋接口挂在 `/api/rental/...` 下，与第 1–6 节的养护接口互不影响，可同时使用。

## 7. 概念与状态机

### 7.1 整数时钟

- 租鞋台账有一个全局整数时钟 `clock`，初始为 `0`，只能由值班员调用 `POST /api/rental/clock/advance` 单向推进（`{"to": N}` 或 `{"delta": n}`；回退返回 `409 CLOCK_NOT_MONOTONIC`）。
- 领鞋、归还、停用、恢复等操作发生在“当前时钟时刻”，登记为整数 `at_clock`；**已领出的鞋不会因为时钟推进而自动入库**。
- 预约时段是半开整数区间 `[start, end)`：`start` 不得早于创建时的当前时钟，`end > start`。两个区间 `[s1,e1)` 与 `[s2,e2)` 在 `e1 <= s2` 时不重叠（时刻 `e1` 即可交接）。

### 7.2 鞋（shoe）

每双鞋有：

| 字段 | 说明 |
|---|---|
| `id` | 唯一编号，1–64 字符，字母/数字/`_ . : -` |
| `size` | 尺码，整数或数字字符串（`42` 与 `"42"` 视为同一尺码） |
| `style` | 款式，非空字符串，≤40 字符（如 `花样刀`、`球刀`、`速滑`） |
| `status` | `available`（可用）或 `disabled`（停用/送修） |
| `active_loan` | 当前未归还的借出明细（订单、成员、领出时刻），无则 `null` |
| `overdue` | 当前时钟已过该笔借出的 `end` 且鞋未还 |

- 值班员可批量或单双新增鞋，新鞋默认 `available`；重复编号返回 `409 SHOE_EXISTS`。
- 未借出的鞋可 `disable` 送修（可带原因），修好后 `restore` 恢复可用。
- 已在别人手中的鞋不能直接停用：返回 `409 SHOE_IN_USE`；应先办理归还，归还时可勾选 `needs_repair`，该鞋随即自动转为 `disabled`（原因记录为归还需修理），再由 `restore` 恢复。

### 7.3 预约单（order）与成员偏好

```json
{
  "id": "ORD-G1",
  "start": 80, "end": 90,
  "members": [
    {"id": "G1-M1", "options": [{"size": 38, "style": "速滑"}]},
    {"id": "G1-M2", "options": [{"size": 38, "style": "速滑"},
                                {"size": 40, "style": "速滑"}]}
  ]
}
```

- 每位成员给出若干**可接受的 `(尺码, 款式)` 组合**（显式组合，不是尺码×款式自动笛卡尔积）；成员 `id` 可省略（按位置生成 `M1..`），同一单内不得重复。
- 一个团体必须能同时领到**互不相同**的鞋：求解器把“同一区间内同一双鞋不能分给两人”作为区间冲突自然强制。
- 订单按创建顺序获得单调递增的 `accept_seq`（取消/失效也不回收序号），这是“原受理先后”的唯一依据。

### 7.4 订单状态

```text
committed 承诺 ──重算取舍被跳过/资源恶化──> pending_adjustment 待调剂
     │                                          │
     │ 时段内整组逐人确认领鞋                     │ 事件触发重算后恢复
     v                                          v
picked_up 已领出（含部分归还） <── 归还不改变订单状态，逐双登记
     │ 组内每双鞋都分别确认归还
     v
returned 实际归还

committed / pending_adjustment ──时钟到达 end 仍未领鞋──> expired 失效
committed / pending_adjustment ──领鞋前整单取消────────> canceled 取消
```

- `pending_adjustment`（待调剂）订单**不可办理领鞋**（`409 ORDER_PENDING_ADJUSTMENT`），但记录持久化、不占用任何具体鞋；任何重算都可能让它恢复 `committed`（写入 `commitment_restored` 事件）。
- 创建预约总是先落库并在同一事务内完成取舍：能进入保留集合则 `201` 且 `status=committed`（响应带当前可行安排 `plan`）；否则 `201` 且 `status=pending_adjustment` 并附 `pending_reason`。**待调剂不是丢弃的拒绝单**；只有字段/语义校验失败的请求才回滚、不占库存。

## 8. 租鞋示例剧情（三个规定展示点）

`examples/rental_demo.py` 用固定 ID 在全新临时库上跑出下面的确定性剧情（`examples/rental_demo_transcript.txt` 有 130 项断言全过的完整输出；`examples/rental_curl_walkthrough.sh` 是等价 curl 剧本）。

### 展示点 1：不同成员的可选鞋重叠

鞋：`A-41-HUA`(41 花样刀)、`A-42-HUA`(42)、`A-43-HUA`(43)。订单 `ORD-A1=[10,20)`：

| 成员 | 可接受组合 | 确定安排 |
|---|---|---|
| M1 | (41,花样刀),(42,花样刀) | `A-42-HUA` |
| M2 | (41,花样刀) | `A-41-HUA` |

M2 的唯一选择与 M1 的可选集重叠；求解器用 MRV 先固定受约束的 M2，再把 M1 安排到 42，避免了“两人抢 41”。时钟到 10 后按 `M1=A-42、M2=A-41` 整组领鞋；随后分别归还 A-41（正常）与 A-42（`needs_repair=true` → 停用），修好后恢复；A-43 演示未借出鞋停用/恢复。另演示了把 M2 错配到 43 的领鞋请求被 `422 ASSIGNMENT_NOT_ACCEPTABLE` 原子拒绝。

### 展示点 2：为新单重新安排尚未领鞋的鞋

鞋 `B-40..B-46-QIU`（尺码 40–46，款式球刀），三单同在 `[30,40)`：

| 订单 | 成员可选 | 新单加入前的 plan | 加入 `ORD-B3` 后的 plan |
|---|---|---|---|
| `ORD-B1` | B1-M1/B1-M2 各为 {40,41,44} | M1=`B-40`，M2=`B-41` | M1=`B-41`，M2=`B-44` |
| `ORD-B2` | B2-M1={41,42,45}；B2-M2={42,43,45} | M1=`B-42`，M2=`B-43` | M1=`B-45`，M2=`B-43` |
| `ORD-B3`（新） | B3-M1={40,41}；B3-M2={41,42} | — | M1=`B-40`，M2=`B-42` |

新单加入后，全局重新求解保留集合，旧的两个**尚未领鞋**订单的拟分配有 3 个鞋号发生变化（写入 `plan_rearranged` 事件），三单仍全部 `committed` 且存在完整可行分配。随后值班员按刷新后的 plan 依次领走 B1/B2/B3 共 6 双鞋，时钟到 40 后逐双归还。

### 展示点 3：实际逾期引发整组待调剂，部分归还后按受理顺序恢复

鞋 `C-38..C-43-SU`（速滑）加一双同属性新鞋 `C-41-X`（尺码 41、款式速滑，编号不同）。

1. 时钟 50：`ORD-EARLY=[50,60)`（E1={38,39}，E2={38}）按 plan 领走 `C-39`（E1）、`C-38`（E2）。
2. 时钟 50 创建两个更晚的单：`ORD-G1=[80,90)`（G1-M1 只接受 38；G1-M2 接受 {38,40}）→ plan `C-38/C-40`；`ORD-G2=[80,90)`（G2-M1 只接受 39；G2-M2 接受 {39,41}）→ plan `C-39/C-41`。EARLY 的占用块是 `[50,60)`，与 `[80,90)` 不重叠，所以到期以前系统可以按原定归还时刻把 C38/C39 计划给后续预约。
3. 时钟推进到 **65**（已过 EARLY 的归还时刻 60，两双都未还）：`C-38/C-39` 成为逾期鞋，在实际归还前以“无限块”从所有预约安排中剔除。贪心重算：G1 单独即不可行（唯一 38 被冻结）→ 跳过；G2 同样不可行 → 跳过。**G1、G2 整组变为待调剂**，查询可见，尝试领 G1 返回 `409 ORDER_PENDING_ADJUSTMENT`。
4. 时钟 66，**部分归还** `C-38`（C-39 仍逾期）：重算按受理顺序扫描，最旧的待调剂单 G1 立即恢复 `committed`（plan 仍为 C38/C40，带 `commitment_restored` 事件）；G2 仍因 C39 冻结而待调剂。
5. 时钟 66 新来更晚的 `ORD-NEW=[80,90)`（N1 只接受 41）：贪心跳过 G2 后把 NEW 保留在 C-41 上（`committed`）——算法允许跳过的旧单之后继续检查后面的单。
6. 时钟 67 归还最后一双逾期鞋 `C-39`（EARLY 整单 `returned`）：重算时 G2（受理早于 NEW）先被恢复并取得 `C-39/C-41`；NEW 再加入时唯一可接受的 C-41 已被 G2 占用，于是 **NEW 变为待调剂**——后来的新预约不能抢占能兑现的待调剂旧单。
7. 新增同属性的 `C-41-X` 后重算：NEW 恢复承诺，plan 为 `N1=C-41-X`。
8. 时钟 80 依次领取 G1/G2/NEW（共 5 双：C38、C40、C39、C-41-SU、C-41-X）；时钟 90 逐双归还（C-40 登记需修理后恢复）。
9. 另有 `ORD-EXPIRE=[100,110)` 推进到 110 未领 → `expired`（领鞋 409）；`ORD-CANCEL=[120,130)` 领前取消 → `canceled`。

并发剧情（demo 末尾）：同一双鞋、8 个并发同区间单恰好 1 个（受理序号最早）承诺、7 个待调剂；8 个并发领鞋恰好 1 次状态流转；8 个并发归还同一双恰好 1 次成功；8 个并发停用/恢复各恰好 1 次 `changed=true`；4 个并发 `delta=1` 时钟依次落到 201–204。重启同一 SQLite 后时钟、10 个剧情订单状态、借出/归还明细与请求号原结果全部可查、可重放。

## 9. 核心判定规则

### 9.1 按受理先后的整组贪心保留（承诺/待调剂）

每次写操作（推进时钟、新增鞋、停用/恢复鞋、归还、取消、新建预约、领鞋）在同一事务内调用 `recompute_retention`：

1. 先做失效清扫：所有 `committed/pending_adjustment` 且 `end <= clock` 的未领单置为 `expired` 并写事件。
2. 装载全部 `available` 鞋；为每双鞋构造**固定占用块**：
   - 有未归还借出行且 `clock < 该单 end`：块为 `[order.start, order.end)`（按原定归还时刻占用，之后可计划他人）；
   - 有未归还借出行且 `clock >= end`：该鞋逾期，块为 `[order.start, +∞)`（实际归还前不能参与任何安排）；
   - 已归还（含归还时送修而转为 disabled）的鞋不再产生块。
3. 取所有未领单（`committed + pending_adjustment`），按 `accept_seq` 升序，维护保留集合 `R`：
   - 对下一单 O，调用精确求解器判断 `R ∪ {O}` 是否存在完整分配；
   - 可行则保留 O（`committed`），否则跳过 O（`pending_adjustment`，记录原因与当时保留集合），继续下一单；
   - 不回溯、不拆单、不允许把已保留单踢掉来给新单腾位——因此旧单天然优先。
4. 对最终 `R` 再求一次完整分配，把 `{member_id: shoe_id}` 写入每个承诺单的 `plan_json`（同等可行的具体鞋号由确定性求解顺序任选，重启/重算结果稳定）。
5. 对比新旧状态与 plan：`pending→committed` 写 `commitment_restored`；`committed→pending` 清空 plan 并写 `moved_to_adjustment`；承诺单 plan 鞋号变化写 `plan_rearranged`（含 previous/new）。

这正对应题目要求：“若加入下一单后整个保留集合仍可兑现，则保留该单，否则跳过该单继续检查后面的订单”，且每次事件后**全量重跑**该贪心，所以之前无法兑现的订单（包括被新单挤到待调剂的较新单、逾期级联中的旧单）都可能恢复承诺；而新单永远排在受理序列末尾，不能抢占可兑现的旧待调剂单。

### 9.2 精确分配求解器（`rental_solver.py`）

把问题建模为带区间冲突的 CSP：每个“订单成员”是一个槽位，候选鞋须满足 `(size,style)` 偏好且与该鞋已占用区间（固定块 + 已分配订单区间）在半开语义下不重叠。搜索采用：

- **MRV**：每次选当前可行候选鞋最少的槽位分支（候选为 0 立即剪枝）；
- 候选鞋按 `(尺码数值键, 款式, 编号)` 确定性排序，保证首个解可复现；
- 同一区间内同鞋冲突由区间重叠检查强制，因此组内每人必拿不同鞋；
- 节点预算 1,000,000，超出返回 `422 PLAN_SEARCH_LIMIT`（本地值班台规模远小于此）。

同一双鞋服务多个不重叠预约、跨时段复用逾期前的计划鞋，都由区间块统一表达。

### 9.3 实际领鞋的额外门禁

`POST /api/rental/orders/{id}/pickup` 一次性确认整组，请求体 `assignments` 必须逐人覆盖全部成员：

1. 订单存在且状态为 `committed`（待调剂/已领/已还/失效/取消分别 409）；
2. 当前时钟落在 `[start, end)`（未开始 `409 PICKUP_NOT_STARTED`，过点由失效清扫处理）；
3. 每个选择符合该成员 `options`，鞋存在、组内不重复，否则 `422 ASSIGNMENT_NOT_ACCEPTABLE` 并附逐人失败原因；
4. 每双鞋当前 `status=available` 且无未归还借出行，否则 `409 PICKUP_SHOE_UNAVAILABLE`；数据库部分唯一索引 `idx_rental_active_shoe` 还在存储层保证一双鞋不可能同时有两条有效借出；
5. 把本次选择作为新的固定块 `[start,end)` 加入，对**其余所有承诺单**再求一次完整分配；无解则 `409 PICKUP_WOULD_BREAK_PLAN`，整个事务回滚（不写任何借出）。

通过后逐人写入 `rental_loan_lines`，订单转 `picked_up`，并在同一事务内重算其余订单的承诺集合与 plan。**实际领出后不提供换配接口**；如需调整只能先逐双归还再由后续流程重新安排。

### 9.4 归还与修理

- 每双鞋单独调用 `POST /api/rental/shoes/{shoe_id}/return`（可带 `order_id` 校验、`needs_repair`、`note`）；找到该鞋唯一未归还借出行，登记 `returned_at_clock=clock` 与修理标志。
- 当该订单的全部借出行都已归还，订单转 `returned` 并写 `order_returned` 事件；部分归还时订单保持 `picked_up`，查询中可见每双鞋的归还明细（演示点 3 的“部分归还”即如此）。
- `needs_repair=true` 时鞋转 `disabled`；之后用 `restore` 恢复。归还/停用/恢复后都会触发 9.1 的全量重算，释放的鞋可能让待调剂订单按受理顺序恢复。
- 对未借出鞋的直接 `disable` 同样触发重算——停用库存可能使某些承诺单失去可行安排而整体转待调剂（贪心保证取舍后仍有完整分配）。

## 10. 租鞋 HTTP API

所有请求/响应均为 JSON。mutation 必须带 `request_id`（JSON 字段或 `X-Request-Id` 头），沿用养护台账的幂等机制：同号同方法同路径同内容返回首次成功结果并加 `"replayed": true`；同号不同内容返回 `409 IDEMPOTENCY_CONFLICT`；成功幂等记录持久化在共享 `idempotency_keys` 表，`GET /api/requests/{request_id}` 也可查询租鞋请求的原结果。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/rental/ledger` | 完整台账：时钟、状态计数、保留/待调剂 ID、全部鞋与订单（含 plan、实际借出/归还明细、事件） |
| GET | `/api/rental/shoes` | 列出全部鞋（含当前借出/逾期标记） |
| GET | `/api/rental/orders` | 列出全部订单与当前 retention |
| GET | `/api/rental/orders/{order_id}` | 单个订单详情（成员偏好、plan、原因、归还明细、事件） |
| POST | `/api/rental/shoes` | 新增鞋：单双 `{id,size,style}` 或批量 `{"shoes":[...]}`（1–100） |
| POST | `/api/rental/shoes/{shoe_id}/disable` | 未借出鞋停用送修，body 可带 `reason` |
| POST | `/api/rental/shoes/{shoe_id}/restore` | 修理完成恢复可用 |
| POST | `/api/rental/shoes/{shoe_id}/return` | 确认该鞋归还；`{"needs_repair":false,"note":"...","order_id":可选}` |
| POST | `/api/rental/clock/advance` | 推进时钟：`{"to":120}` 或 `{"delta":5}` |
| POST | `/api/rental/orders` | 登记团体预约（字段见 7.3；`id` 可省略自动生成） |
| POST | `/api/rental/orders/{order_id}/cancel` | 领鞋前整单取消 `{"note":...}` |
| POST | `/api/rental/orders/{order_id}/pickup` | 整组实际领鞋确认 `{"assignments":[{"member_id","shoe_id"}]}` |

所有租鞋 mutation 的成功响应都包含完整 `ledger` 快照字段（`clock/counts/retention/shoes/orders`）以及该操作的资源字段（如 `order`、`shoe`、`changed`、`retention_recheck`、`expired_order_ids`、`overdue_shoe_ids`），方便值班台一次请求拿到重算后的全局状态。

### 10.1 最小 curl 示例

```bash
BASE=http://127.0.0.1:8080

# 新增两双鞋（也可一次 {"shoes":[...]} 批量）
curl -sS -X POST "$BASE/api/rental/shoes" \
  -H 'Content-Type: application/json' -H 'X-Request-Id: rent-shoes-1' \
  --data '{"shoes":[
    {"id":"S41-F","size":41,"style":"花样刀"},
    {"id":"S42-F","size":42,"style":"花样刀"}]}'

# 团体预约：M2 只接受 41，M1 接受 41/42
curl -sS -X POST "$BASE/api/rental/orders" \
  -H 'Content-Type: application/json' -H 'X-Request-Id: rent-order-1' \
  --data '{"id":"G1","start":10,"end":20,"members":[
    {"id":"M1","options":[{"size":41,"style":"花样刀"},{"size":42,"style":"花样刀"}]},
    {"id":"M2","options":[{"size":41,"style":"花样刀"}]}]}'
# -> 201 {"order":{"status":"committed","plan":{"M1":"S42-F","M2":"S41-F"}}, ...}

# 推进时钟到 10 并按 plan 整组领鞋
curl -sS -X POST "$BASE/api/rental/clock/advance" \
  -H 'Content-Type: application/json' -H 'X-Request-Id: rent-clk-10' \
  --data '{"to":10}'
curl -sS -X POST "$BASE/api/rental/orders/G1/pickup" \
  -H 'Content-Type: application/json' -H 'X-Request-Id: rent-pick-1' \
  --data '{"assignments":[{"member_id":"M1","shoe_id":"S42-F"},
                          {"member_id":"M2","shoe_id":"S41-F"}]}'

# 逐双归还；S42-F 归还后需修理（自动停用），修好再恢复
curl -sS -X POST "$BASE/api/rental/shoes/S41-F/return" \
  -H 'Content-Type: application/json' -H 'X-Request-Id: rent-ret-41' --data '{}'
curl -sS -X POST "$BASE/api/rental/shoes/S42-F/return" \
  -H 'Content-Type: application/json' -H 'X-Request-Id: rent-ret-42' \
  --data '{"needs_repair":true}'
curl -sS -X POST "$BASE/api/rental/shoes/S42-F/restore" \
  -H 'Content-Type: application/json' -H 'X-Request-Id: rent-rest-42' --data '{}'

# 查询全局台账（承诺/待调剂/已领出/归还/失效/取消、当前安排、借出明细、事件）
curl -sS "$BASE/api/rental/ledger"
```

### 10.2 租鞋错误码

| HTTP | code | 触发条件 |
|---:|---|---|
| 400 | `VALIDATION_ERROR` / `INVALID_JSON` / `REQUEST_ID_REQUIRED` / `PAYLOAD_TOO_LARGE` | 字段、JSON、请求号、体大小问题 |
| 400 | `START_BEFORE_CLOCK` / `INVALID_INTERVAL` | `start < clock`，或 `end <= start` |
| 404 | `RENTAL_ORDER_NOT_FOUND` / `SHOE_NOT_FOUND` / `NOT_FOUND` | 资源或路径不存在 |
| 409 | `IDEMPOTENCY_CONFLICT` | 同一请求号用于不同方法/路径/内容 |
| 409 | `SHOE_EXISTS` / `ORDER_EXISTS` | 编号重复 |
| 409 | `CLOCK_NOT_MONOTONIC` | 时钟回退或负 delta |
| 409 | `ORDER_PENDING_ADJUSTMENT` | 待调剂单办理领鞋 |
| 409 | `ORDER_NOT_COMMITTED` | 非承诺单领鞋（已领/已还/失效/取消等） |
| 409 | `PICKUP_NOT_STARTED` / `ORDER_EXPIRED` | 不在 `[start,end)` 领鞋 |
| 422 | `ASSIGNMENT_NOT_ACCEPTABLE` | 领鞋选择不符合成员偏好、鞋不存在或组内重复 |
| 409 | `PICKUP_SHOE_UNAVAILABLE` | 所选鞋停用或已在他人手中 |
| 409 | `PICKUP_WOULD_BREAK_PLAN` | 该实际选择会破坏其余承诺单的可兑现性 |
| 409 | `SHOE_IN_USE` | 对未归还的借出鞋直接停用 |
| 409 | `SHOE_NOT_ON_LOAN` / `RETURN_ORDER_MISMATCH` | 归还一双当前未借出的鞋 / order_id 不符 |
| 409 | `ORDER_NOT_CANCELLABLE` | 已领鞋或终态单取消 |
| 422 | `PLAN_SEARCH_LIMIT` | 问题规模超过精确求解节点预算 |

## 11. 并发、事务与重启

- HTTP 层仍是 `ThreadingHTTPServer`；`server.py` 在启动时创建**一个** `Database` 实例并传给 `LedgerService` 与 `RentalService`，因此两套台账共享同一进程内 `RLock` 与同一 SQLite 文件。
- 每个租鞋写操作在一个 `BEGIN IMMEDIATE` 事务内完成“幂等检查 → 校验 → 写入 → 失效/贪心重算/状态联动/事件 → 保存幂等结果”；异常整体回滚。SQLite `busy_timeout=15000` + WAL 处理多线程/多进程竞争；`rental_loan_lines` 上的部分唯一索引保证一双鞋至多一条有效借出。
- 因此领还、时钟推进、预约、修理的任意并发交错都等价于某个串行顺序；`examples/rental_demo.py` 的并发检查与 `tests/test_rental.py::test_concurrent_*` 验证了“恰好一次流转”和时钟增量不丢。
- 所有租鞋表（`rental_meta/rental_shoes/rental_orders/rental_loan_lines/rental_events`）与幂等表都在 `data/ledger.db`；停止服务后用同一 `--db` 重启（或直接 `./run.sh`）即可继续：时钟、承诺/待调剂取舍、实际占用与归还明细、事件和请求号原结果均保留。demo 的重启检查会终止进程、换端口、打开同一数据库并验证全部剧情状态与请求重放。

## 12. 规模与边界

- 单次新增鞋 ≤100 双；每单成员 1–50 人；请求体 ≤1 MB；ID 规则与养护接口一致。
- 求解器为精确回溯（MRV + 区间剪枝 + 确定性候选序），适合值班台模拟规模（数十到数百双鞋/订单）。贪心在每次重算中对前缀反复求解，数据量更大时可在 `rental_solver.py` 调整节点预算或改用更强的匹配/调度算法，接口与表结构无需变化。
- 租鞋时钟是独立的整数逻辑时钟，与养护台账的 ISO 时间戳互不影响；租鞋不读取养护的格/场次数据，两套业务可独立演示或同时办理。
