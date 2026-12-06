# 社区冰场台账后端（分区养护 + 租鞋预约 + 门岗交接 + 预付票原路退费）

一个只模拟台账的本地 Python HTTP 后端（仅标准库），包含四套共享同一 SQLite 数据库、同一请求号幂等表与同一写事务串行化机制的台账，外加可独立断网运行的门岗进程与独立持久库的模拟支付端：

1. **分区养护台账**：用整数毫米登记格厚与开放闭区间，枚举刮冰机趟长的所有可能情况，约束迟到/订正读数，计算每格当前可能厚度区间，并管理“开放场次 → 待清场 → 实际清场”的状态（见下文第 1–6 节）。
2. **租鞋预约台账**：每双鞋有唯一编号、尺码、款式与可用/停用状态；团体预约给出整数时刻的半开时段 `[start, end)` 与每位成员可接受的“尺码+款式”组合；值班员单向推进整数台账时钟（初始 0），系统按原受理顺序贪心保留整组订单（承诺 / 待调剂），支持整组逐人实际领鞋、逐双归还与修理、逾期鞋冻结、取消/失效、重算恢复，以及为新单重排尚未领鞋订单的拟分配（见下文第 7–13 节）。
3. **门岗交接台账**：开场时可启用门岗台账并登记同时在场人数上限；中心给各门岗下发进场额度与可验票号；门岗是独立进程、各用各的持久存储，断网时凭已收到的额度放行/登记离场并出具纸面凭条，网络恢复后分批回传；中心核对同一凭条的进、离场记录后才周转名额，等所有曾获额度的门岗交接完、已核实进场全部结清，值班员才能通过原清场入口确认实际清场并把冰面交还养护（见下文第 14–20 节）。
4. **预付票原路退费台账**：冰场因测厚停场后，售票处按票为没进过场的预付票办理原路退费。开放期间可登记团体已付款订单（场次+票号+每张票由哪些原付款承担及各多少分），每笔原付款在独立支付进程有唯一凭据与实收、只能绑一张订单、分摊合计恰好等于实收、一场次同一票号只售一次；按门岗台账把票分为已使用/仍待门岗确认/可退/已申请退款并给出依据；退款按登记分摊向各原付款逐笔发起，支付端独立持久库、稳定退款号严格一次，可复现明确拒绝、暂时断开、已退款但回复丢失，中心区分待确认/明确失败/已退款并提供对账与催办（见下文第 21–27 节）。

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

### 预付票退费台账的可复现示例（第四部分）

```bash
cd /workspace/ice_rink_ledger

# 自动起中心 + 模拟支付端 + 两条可开关链路代理 + 一个门岗进程，
# 跑题目规定剧情（75 项检查，含 8 线程并发与中心/支付双重启）
python3 -I examples/refund_demo.py

# 保留全部进程与数据目录，便于手工 curl 查看
python3 -I examples/refund_demo.py --keep

# 纯 curl 剧本（自建临时中心/支付端/代理与临时库，结束自动清理；
# 末尾内嵌 Python 校验 11 项资金不变量）
bash examples/refund_curl_walkthrough.sh

# 退费规则离线测试（10 个用例：登记校验、四态/三条件、丢回复对账、
# 拒绝重试、并发严格一次、中心重启，以及真实 payment.py 子进程故障/重启）
python3 -I tests/test_refund.py
```

本次验证保存的完整输出：

- `examples/refund_demo_transcript.txt`：Python 端到端退费演示（75 项检查全过）
- `examples/refund_curl_walkthrough.txt`：Shell + curl 退费剧本完整输出（11 项校验）

退费剧情的规定展示点（同一团体一张票因断网门岗可能补报而暂不能退、另一张票两笔原付款先后退回且一笔丢回复、恢复后按支付记录核对、分摊不变）见[第 22 节](#22-概念状态机与规定展示点)。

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
├── run.sh                         # 启动中心后端（养护+租鞋+门岗+退费四套台账；PAYMENT_URL 指向支付端）
├── run_payment.sh                 # 启动独立模拟支付端 payment.py（默认 127.0.0.1:8090，data/payment.db）
├── server.py                      # stdlib HTTP 路由与 JSON 错误处理（四套 API）
├── service.py                     # 养护台账业务用例、幂等、事务、场次状态联动
├── solver.py                      # 养护：完整情况枚举、非负检查、区间与开放判定
├── rental.py                      # 租鞋：schema、预约取舍/重算、领还/修理/时钟、幂等
├── rental_solver.py               # 租鞋：带时间区间的整组鞋分配 CSP 精确求解（MRV 回溯）
├── gate_ledger.py                 # 门岗（中心侧）：schema、额度下发、回传核对、交接与清场联动
├── gate.py                        # 门岗进程：独立持久存储，断网放行/离场/封存，恢复后分批回传
├── payment.py                     # 模拟支付端进程：独立持久库、原付款/退款指令幂等、拒绝/丢回复故障脚本
├── refund.py                      # 退费（中心侧）：订单登记与分摊校验、票态判定、退款编排、对账、HTTP 支付客户端
├── proxy.py                       # 可开关 TCP 代理：真实断开/恢复门岗或支付端到中心的链路
├── storage.py                     # SQLite schema、连接、序列化和读取模型
├── data/                          # 运行时 SQLite 数据库（默认 ledger.db / payment.db，均 gitignore）
├── examples/
│   ├── demo.py                    # 养护自动端到端 HTTP 演示（含重启/并发）
│   ├── curl_walkthrough.sh        # 养护可复现 curl 剧本
│   ├── demo_transcript.txt        # 本次养护 demo 输出
│   ├── curl_walkthrough.txt       # 本次养护 curl 剧本输出
│   ├── rental_demo.py             # 租鞋自动端到端 HTTP 演示（三剧情+重启/并发）
│   ├── rental_curl_walkthrough.sh# 租鞋可复现 curl 剧本
│   ├── rental_demo_transcript.txt # 本次租鞋 demo 输出（130 项检查）
│   ├── rental_curl_walkthrough.txt# 本次租鞋 curl 剧本输出
│   ├── gate_demo.py               # 门岗交接自动端到端演示（三展示点+断网/重启/幂等）
│   ├── gate_demo_transcript.txt   # 本次门岗 demo 输出（46 项检查）
│   ├── refund_demo.py             # 退费自动端到端演示（规定剧情+故障+并发+双重启，75 项检查）
│   ├── refund_curl_walkthrough.sh # 退费纯 curl 剧本（自建栈+11 项资金校验）
│   ├── refund_demo_transcript.txt # 本次退费 demo 输出（75 项检查）
│   └── refund_curl_walkthrough.txt # 本次退费 curl 剧本输出
└── tests/
    ├── test_ledger.py             # 养护原子拒绝、替换链、限制、幂等、重启等测试
    ├── test_rental.py            # 租鞋取舍贪心、三剧情、领还门禁、幂等、重启、并发
    ├── test_gate_ledger.py      # 门岗容量不变量、挂起/结清、去重/拒收、封存回收、清场联动
    └── test_refund.py            # 退费登记校验、四态三条件、丢回复对账、拒绝重试、并发一次、真实支付进程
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

---

# 第三部分：门岗交接台账

冰场有两个入口，网络不稳时门岗仍要给持票人办进出场。门岗交接台账在既有养护台账之上按场次增加门岗交接：中心下发进场额度与可验票号，门岗（独立进程、各自持久存储）断网时凭已收到的额度放行/登记离场并出具纸面凭条，网络恢复后分批回传；中心核对到同一凭条的进、离场记录后才周转名额；所有曾获额度的门岗交接完、已核实进场全部结清后，值班员才能通过原清场入口确认实际清场，把冰面交还养护。

中心侧实现于 `gate_ledger.py`（与养护/租鞋共享同一 SQLite、同一写锁、同一 `idempotency_keys` 表）；门岗进程为 `gate.py`（自有 SQLite 文件）；`proxy.py` 是可开关的 TCP 代理，用来真实断开/恢复门岗到中心的链路。

## 14. 拓扑与运行方式

```text
                 ┌──────────────┐
  值班员/票务实务 │   中心台账服务   │  server.py（养护+租鞋+门岗+退费四套台账，同一数据库）
                 └──────▲───────┘
            可开关链路   │（proxy.py，断开后门岗得到真实连接错误）
        ┌───────────────┴───────────────┐
        │                               │
  ┌─────┴─────┐                   ┌─────┴─────┐
  │ 门岗 A 进程 │                   │ 门岗 B 进程 │  gate.py，各自独立 SQLite
  └───────────┘                   └───────────┘
```

```bash
cd /workspace/ice_rink_ledger

# 1) 中心（四套台账同库同服务；退费还需另起 payment.py，见第四部分）
python3 -I server.py --host 127.0.0.1 --port 8080 --db data/ledger.db

# 2) 两条可开关链路（门岗的 --center 指向代理而非中心直连）
python3 -I proxy.py --listen 9001 --target 127.0.0.1:8080 --control 9101
python3 -I proxy.py --listen 9002 --target 127.0.0.1:8080 --control 9102

# 3) 两个门岗（各自独立持久存储）
python3 -I gate.py --gate-id A --port 8101 --db data/gate-A.db --center http://127.0.0.1:9001
python3 -I gate.py --gate-id B --port 8102 --db data/gate-B.db --center http://127.0.0.1:9002

# 断开/恢复门岗 A 的链路（模拟断网）
curl -sS -X POST http://127.0.0.1:9101/down
curl -sS -X POST http://127.0.0.1:9101/up
```

门岗只在 `sync`（拉取额度）与 `upload`（回传记录）时访问中心；放行、离场登记、停用封存全部本地完成，断网时照常办理。中心与门岗各自重启后继续办理；门岗重启不能重新使用已经消耗或封存的额度。

## 15. 核心规则

### 15.1 启用、额度与票号

- 开场（`POST /api/cycles/{cid}/sessions`）时可选带 `"gate_ledger": {"max_occupancy": N}` 启用门岗台账并登记**同时在场人数上限**；未启用的场次沿用原规则（清场无门岗检查）。
- `POST /api/sessions/{sid}/gate-grants` 给门岗下发进场额度及该门岗可验的票号。**每张票在同一场次只归一个入口验票**（重复分配 `409 TICKET_ALREADY_ASSIGNED`），**只能进场一次**（门岗本地先拦，中心回传时复查 `rejected:ticket_already_entered`）。
- **容量不变量**：`已核实在场人数 + 仍可能凭已发额度进场的人数 ≤ 上限`。“仍可能进场”按每个门岗 `已下发 − 已回传消耗` 计算；门岗未交接完前保守保留——只要门岗还有额度，中心未收到进场回传也要为可能已经放行的人留位。超发返回 `409 QUOTA_CAPACITY_EXCEEDED`。
- 值班员在场次进行中周转已腾出的名额：同一凭条的进、离场记录都核对到后名额结清，`issuable_now` 回升，可再下发。**门岗本地收到离场记录时不能自行增加进场额度**（门岗额度只能来自中心下发后 `sync`）。

### 15.2 门岗本地办理（断网可办）

- **放行**：门岗只能用已经收到并持久化的额度放行本门岗的票；**先持久登记进场记录才算放行成功**，然后出具指向该次进场的凭条（`receipt_id` = 进场记录编号，模拟纸面凭条）。
- **离场**：持凭条可从任意门岗离场（含非进场门岗），断网时同样先持久登记离场记录。
- **停用封存**：门岗可本地停止本场进场并封存进场记录（数量 + 哈希），之后仍可登记离场；封存单随回传送达中心作为停用确认。

### 15.3 回传核对（中心）

- 网络恢复后**分批回传**（`POST /api/sessions/{sid}/gate-records`，门岗侧 `batch_size` 控制）。
- **离场可能先于对应进场到达中心**：先保留记录挂起（`pending`），等对应进场核上后结清；**一次进场只释放一个名额**（同一凭条只接受一条离场记录，第二条 `rejected:duplicate_exit`）。
- **相同的记录重传只记一次**（按 `record_id` 去重，响应 `duplicate`）；**同一记录编号改了内容须拒绝**（内容哈希比对，`rejected:content_conflict`）；**同一成功请求重送取回原结果**（共享 `idempotency_keys`，响应带 `"replayed": true`；同号不同内容 `409 IDEMPOTENCY_CONFLICT`）。
- 中心要等到**门岗确认停用本场进场额度**（封存单到达）**且封存前的进场记录齐全**（数量与哈希一致），**才能回收该门岗没用的额度**；停用确认和记录可能乱序到达，两条路径都会触发回收检查。
- 场次因原有读数规则转为待清场时，中心**立即停发**该场进场额度（`409 QUOTA_ISSUING_STOPPED`，并写 `gate_quota_issuing_stopped` 场次事件）；断网门岗此前收到的额度**不自动收回**，仍按实际回传交接。

### 15.4 清场与养护联动

- 中心查询 `GET /api/sessions/{sid}/gate-ledger` 可区分：**已核实在场**（`verified_present`/`present`）、**尚待核对的离场**（`pending_exits`/`pending_exit_records`）、**尚未交接完的门岗**（`gates_not_handed_over`/`gates`）和**当前可发名额**（`issuable_now`）。
- **所有曾获进场额度的门岗交接完、已核实的进场全部结清后**，值班员才能通过原入口 `POST /api/sessions/{sid}/clear` 确认实际清场，否则 `409 GATE_HANDOVER_INCOMPLETE`（明细列出未交接门岗、在场凭条、待核对离场）。
- 该检查与回传、停发和养护门禁在同一事务、同一数据库内保持一致：清场不放行，养护趟登记就仍是 `409 OCCUPIED_CELL`；清场确认后格才释放，冰面交还养护。

## 16. 中心 HTTP API（门岗部分）

所有 mutation 必须带 `request_id`（JSON 字段或 `X-Request-Id` 头），幂等语义与第 3.5 节一致。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/sessions/{sid}/gate-ledger` | 中心查询：已核实在场 / 尚待核对离场 / 未交接完门岗 / 当前可发名额 |
| POST | `/api/sessions/{sid}/gate-grants` | 下发进场额度与可验票号 `{"gate_id":"A","amount":3,"tickets":["T1","T2"]}` |
| GET | `/api/sessions/{sid}/gates/{gate_id}/allocation` | 门岗拉取本场下发给自己的额度与票号 |
| POST | `/api/sessions/{sid}/gate-records` | 门岗分批回传 `{"gate_id","entries":[],"exits":[],"seal":{...}\|null}` |

开场启用门岗台账：

```bash
curl -sS -X POST http://127.0.0.1:8080/api/cycles/DEMO-G/sessions \
  -H 'Content-Type: application/json' -H 'X-Request-Id: req-open-s1' \
  --data '{"id":"S1","cell_ids":["C1"],"gate_ledger":{"max_occupancy":5}}'
```

回传记录格式：

```json
{
  "gate_id": "A",
  "entries": [{"record_id":"...","session_id":"S1","gate_id":"A","ticket_no":"T1","receipt_id":"...","ts":"..."}],
  "exits":   [{"record_id":"...","session_id":"S1","gate_id":"A","receipt_id":"...","ts":"..."}],
  "seal":    {"seal_id":"...","session_id":"S1","gate_id":"A","entry_count":3,"ids_hash":"sha256..."}
}
```

响应中 `results` 逐条给出核对结论：`accepted` / `accepted_settled` / `accepted_pending` / `duplicate` / `rejected:content_conflict` / `rejected:ticket_already_entered` / `rejected:duplicate_exit` / `rejected:seal_conflict` / `rejected:wrong_session` / `rejected:invalid_record`；封存单为 `accepted_reclaimed` 或 `accepted_pending_records`。

## 17. 门岗进程 HTTP API

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/healthz` | 健康检查 |
| POST | `/sessions/{sid}/sync` | 从中心拉取本场额度与票号并持久化（断网前须已拉到本地） |
| POST | `/sessions/{sid}/admit` | 验票放行 `{"request_id","ticket_no"}` → 凭条；先持久登记再出条 |
| POST | `/sessions/{sid}/exit` | 凭条离场 `{"request_id","receipt_id"}`（可在非进场门岗、断网时办理） |
| POST | `/sessions/{sid}/seal` | 本地停止本场进场并封存进场记录（之后仍可登记离场） |
| POST | `/sessions/{sid}/upload` | 分批回传 `{"batch_size":N}` 或 `{"seal_only":true}` |
| GET | `/sessions/{sid}/view` | 门岗本地视图（额度、已消耗、封存、待回传记录） |

门岗侧 `admit/exit/seal` 同样要求 `request_id`：同一成功请求重送取回原结果（重放响应带 `"replayed": true`），同号不同内容 `409 IDEMPOTENCY_CONFLICT`。门岗错误码：`NO_ALLOCATION` / `SEALED` / `TICKET_NOT_ASSIGNED` / `TICKET_ALREADY_ENTERED` / `QUOTA_EXHAUSTED` / `ALREADY_EXITED` / `CENTER_UNREACHABLE`(502)。

## 18. 中心门岗错误码

| HTTP | code | 触发条件 |
|---:|---|---|
| 409 | `GATE_LEDGER_NOT_ENABLED` | 场次未启用门岗台账却办理门岗业务 |
| 409 | `QUOTA_ISSUING_STOPPED` | 场次已转待清场/已清场，进场额度立即停发 |
| 409 | `QUOTA_CAPACITY_EXCEEDED` | 已核实在场 + 已发额度留位 + 本次新发超过上限 |
| 409 | `TICKET_ALREADY_ASSIGNED` | 票号在本场次已分给其他入口 |
| 409 | `GATE_HANDOVER_INCOMPLETE` | 清场时仍有门岗未交接完或有进场未结清 |
| 409 | `IDEMPOTENCY_CONFLICT` | 同一请求号用于不同内容（沿用既有语义） |

## 19. 可复跑示例

```bash
cd /workspace/ice_rink_ledger
python3 -I examples/gate_demo.py          # 自起全部进程（临时目录/端口），跑完即清理
python3 -I examples/gate_demo.py --keep   # 保留进程与数据目录供手工查看
python3 -I tests/test_gate_ledger.py      # 门岗规则离线测试（9 个用例）
```

`examples/gate_demo.py` 用两个门岗进程 + 两条可开关链路跑出确定性剧情（46 项检查），覆盖三个规定展示点：

1. **跨门岗离场先传到中心**：持 A 的凭条在 B 离场，B 在线回传时 A 的进场记录尚未到达（A 断网），中心挂起待核对；A 补传进场后结清，一次进场只释放一个名额。
2. **断网门岗补传**：A 断网期间离线放行 T6、登记 R2 离场、本地封存（重启后封存与已消耗额度不重用）；恢复链路后先送停用确认（封存单先于记录到达，中心等记录齐全才回收），再分批补传进场/离场记录，中心按实际回传交接。
3. **读数触发停场等交接**：订正读数使 C1 超出开放区间，S1 按原有读数规则转待清场，中心立即停发额度；清场（`GATE_HANDOVER_INCOMPLETE`）与养护趟（`OCCUPIED_CELL`）都被拒，直到 A/B 全部交接完、已核实进场全部结清，值班员才通过原入口确认实际清场，养护趟随即放行。

剧情还演示：额度发满后超发被拒、票号归属唯一、放行/下发/回传的请求号幂等与篡改拒收、离场结清后名额周转再下发、门岗本地登记离场不自行增加额度、中心与门岗各自重启后继续办理、未启用门岗台账的对照场次沿用原规则。

## 20. 并发、事务与重启

- 中心侧门岗台账与养护/租鞋共用同一 `Database`：每个写操作在一个 `BEGIN IMMEDIATE` 事务内完成“幂等检查 → 校验 → 写入 → 联动（停发事件/回收/交接完成事件）→ 保存幂等结果”，进程内 `RLock` 串行化。
- 门岗进程使用自有 SQLite（WAL）与进程内锁；放行/离场/封存都是“先持久登记，再返回结果”，重启后已消耗/已封存额度不可重用。
- 清场联动检查（`assert_clearable_tx`）在 `clear_session` 的同一事务内执行，因此与回传核对、停发硬门禁、养护趟 `OCCUPIED_CELL` 检查天然一致；未启用门岗台账的场次不经过该检查，沿用原规则。

---

# 第四部分：预付票原路退费台账

冰场因测厚停场后，售票处要为“没进过场的预付票”按票办理原路退费。一张团体单可能用两笔原付款合付，有的票已经用过、有的门岗记录还未回传。第四套台账（中心侧 `refund.py`）与独立模拟支付端（`payment.py`，自有 SQLite）把“售票登记 → 按票核门岗使用情况 → 按分摊向各原付款退款 → 对账/催办”完整落到现有 HTTP 后端与同一数据库、同一请求号幂等机制中；门岗仍按第三部分原方式验票，**不需要为旧场次或未预付的票补录订单**。

## 21. 拓扑与启动方式

```text
                 ┌──────────────┐
  售票处 curl/演示 │   中心台账服务   │  server.py（养护+租鞋+门岗+退费，同一 SQLite）
                 └──────▲───────┘
            HTTP（可经 proxy.py 断链）
                        │
                 ┌──────┴───────┐
                 │ 模拟支付端进程  │  payment.py，独立 SQLite（原付款/退款指令/故障脚本）
                 └──────────────┘
```

手工启动（两个进程，默认回环端口）：

```bash
cd /workspace/ice_rink_ledger

# 终端 1：独立支付端（持久库 data/payment.db，默认 127.0.0.1:8090）
./run_payment.sh
# 等价：python3 -I payment.py --host 127.0.0.1 --port 8090 --db data/payment.db

# 终端 2：中心后端（run.sh 默认 PAYMENT_URL=http://127.0.0.1:8090）
./run.sh
# 等价：python3 -I server.py --port 8080 --db data/ledger.db \
#         --payment-url http://127.0.0.1:8090
```

要真实复现“暂时断开”中心→支付端链路，在中间加一条可开关代理，并让中心指向代理：

```bash
python3 -I proxy.py --listen 9010 --target 127.0.0.1:8090 --control 9110
PAYMENT_URL=http://127.0.0.1:9010 ./run.sh
curl -sS -X POST http://127.0.0.1:9110/down   # 断链：中心得到真实连接错误
curl -sS -X POST http://127.0.0.1:9110/up      # 恢复
```

一键可复跑示例会自动拉起“中心 + 支付端 + 支付链路代理 + 门岗 A + 门岗链路代理”全部进程（临时目录/端口，跑完清理）：

```bash
python3 -I examples/refund_demo.py            # 75 项检查
bash examples/refund_curl_walkthrough.sh      # 纯 curl 剧本 + 11 项资金校验
python3 -I tests/test_refund.py               # 10 个离线/子进程用例
```

## 22. 概念、状态机与规定展示点

### 22.1 登记对象

- **已付款团体订单 `refund_orders`**：在**启用门岗台账且场次仍 `active`（开放期间）**登记；指定 `session_id` 与一组票号。场次一旦因读数规则转 `pending_clearance`，登记入口关闭（`409 REFUND_ORDER_REGISTRATION_CLOSED`）。
- **票 `refund_order_tickets`**：`(session_id, ticket_no)` 唯一 —— 一个场次的同一票号只可售一次；记录票额（票内分摊之和，正整数分）。
- **分摊 `refund_order_allocations`**：每张票由哪些 `payment_id`（原付款凭据）承担、各多少 `amount_cents`（正整数分）；登记后只读，退款/对账/重启都不修改。
- **原付款绑定 `refund_payment_bindings`**：每笔原付款在支付端有唯一凭据与实收 `received_cents`；登记时中心实时查询支付端核对，且一个 `payment_id` 只能绑定一张订单（`409 PAYMENT_ALREADY_BOUND`）。订单内把该付款在所有票上的分摊相加，必须**恰好等于**支付端实收，否则整单 `422 ALLOCATION_SUM_MISMATCH` 回滚。

### 22.2 票的四种查询状态（`GET /api/refund/...`）

| 状态 | 含义 | 判定依据 |
|---|---|---|
| `used` 已使用 | 中心已有该票的**核实进场记录** `gate_entries`（任何 status：`present`/`settled`） | 门岗回传的进场记录；后来登记离场不改变结论 |
| `gate_pending` 仍待门岗确认 | 尚未核实进场，且不满足下列任一可退条件 | 票已分给某门岗，而该门岗仍有未被核实记录匹配的已发额度留位、未交接完；断网门岗可能已离线放行并补报 |
| `refundable` 可退 | 尚未核实进场，且满足三条件之一（见 24） | `gate_check.condition` 标明 `never_assigned` / `handover_settled` / `quota_fully_consumed` |
| `refund_applied` 已申请退款 | 已生成退款申请 `ticket_refund_apps` 与分摊行 | 票对象内嵌 `refund` 进度 |

票视图同时给出 `refund_allowed`、`block_code`（`REFUND_FLOW_NOT_OPEN` / `TICKET_ALREADY_USED` / `TICKET_GATE_CONFIRMATION_PENDING`）、`gate_check`（原因码+中文原因）、`evidence`（核实进场凭条、门岗归属与 `issued/consumed_known/outstanding/reclaimed` 视图、测厚停场事件触发信息）与退费事件流，即“查看依据”。

### 22.3 退款行状态（每笔原付款的实际退回进度）

一张票的每条分摊对应一条 `refund_lines` 行，带稳定支付退款号 `payment_refund_id = RF-<order_id>-<ticket_no>-<payment_id>`：

```text
pending 未发起
   │ 发起/催办调用支付端
   ├── 同步 2xx（或同号重放成功）──────────────► succeeded（confirmed_cents=应退）
   ├── 支付端明确 4xx 拒绝（REFUND_DECLINED…）──► failed（明确失败；故障解除后可同号重试）
   └── 断网/超时/连接被挂断/回复丢失 ───────────► unknown（待确认；钱可能已退）

unknown ──对账在支付端找到该 refund_id 的成功记录──► succeeded
unknown/failed ──重复催办（同一稳定号）──────────► 支付端幂等：已成功则回放原结果
```

- 只有 `succeeded` 行的 `confirmed_cents` 计入中心“已退”（`ledger.summary.confirmed_refunded_cents` 与订单 `payment_bindings.confirmed_refunded_cents`）。
- 每次调用/对账都写 `refund_line_attempts`（序号、中心 request_id、阶段 `initiate/urge/reconcile`、结果 `succeeded/replayed/rejected/transport_error/confirmed_by_payment_record/instruction_not_found/...`、HTTP 状态、错误码与明细），票视图的 `refund.lines[].attempt_history` 可查全过程。
- 一张票全部行 `succeeded` 后申请 `state=completed` 并写 `ticket_refund_completed` 事件；不同票可在不同时间办理，无须等全场清完。

### 22.4 规定展示点（`examples/refund_demo.py`，75 项检查）

固定剧情 `GRP-G1`（3 笔原付款、4 张票，单位分）：

| 原付款 | 支付端实收 | 承担的票与分摊 |
|---|---:|---|
| `PAY-G1-1` | 5200 | T-G1-U 3000；T-G1-D 1200；T-G1-R 1000 |
| `PAY-G1-2` | 3800 | T-G1-D 1800；T-G1-R 2000 |
| `PAY-G1-3` | 3000 | T-G1-X 3000 |

1. **T-G1-U 暂不能退**：先把门岗 A 的 3 额度/票号 `[T-G1-D,T-G1-U,T-G1-X]` 下发并同步；T-G1-D 在线放行并回传（→ 已使用）；断开 A 的链路后离线放行 T-G1-U（凭条已持久在门岗本地）。中心只见 A `issued=3, consumed_known=1, outstanding=2`、未回收 → T-G1-U = `gate_pending`，退款返回 `409 TICKET_GATE_CONFIRMATION_PENDING`。
2. **测厚停场**：订正读数 `R-CORR` 把 C1 约束到 125mm（开放区间 [90,110]），S1 经原读数规则转 `pending_clearance`（`pending_clearance` 事件即退费资格依据）；此后 T-G1-R（从未分给门岗）可退。
3. **两笔原付款先后退回且一笔丢回复**：对 T-G1-R 发起退款，PAY-G1-1 的 1000 分命中支付端 `drop_reply`（已落账后挂断）→ 中心行 `unknown`；PAY-G1-2 的 2000 分命中 `reject` → 行 `failed`。直接查支付端可见 PAY-G1-1 `refunded_cents=1000` 且有一条 `succeeded` 退款指令 `RF-GRP-G1-T-G1-R-PAY-G1-1`，PAY-G1-2 未动账。
4. **断链与恢复对账**：把中心→支付端的代理 `down`，代查返回 `502 PAYMENT_UNREACHABLE`，对账响应逐笔报 `payment_errors` 且不改状态；代理 `up` 后对账从支付端持久记录确认 PAY-G1-1；清除拒绝故障后重复催办，PAY-G1-2 重试成功（`attempts=2`），T-G1-R 全部确认。
5. **门岗补报与清场后仍可退**：恢复门岗链路，T-G1-U 进场补报 → 状态变 `used`（退款再被 `TICKET_ALREADY_USED` 拒绝）；两张凭条离场结清、A 封存（2 条记录，哈希齐全）回收；原清场入口确认 S1 `cleared`；T-G1-X（分给 A 但从未放行）凭“门岗交接结清”变 `refundable` 并完成退款。
6. **并发/重启/不变量**：8 线程并发催办 T-G1-X，支付端稳定号只有一条成功指令、实退恰 3000；重启中心与支付端（同一库）后票态分布 `used=2 / refund_applied=2`、中心确认已退 6000 分、三张票分摊快照逐字不变、支付端实际退回 1000/2000/3000 持久；用首次 request_id `rf-r-tr-1` 重送仍取回含 `unknown/failed` 的首次响应（`replayed:true`）。

等价纯 curl 剧本见 `examples/refund_curl_walkthrough.sh`（紧凑两票版本，末尾 11 项 HTTP 校验），完整输出见 `examples/refund_demo_transcript.txt` 与 `examples/refund_curl_walkthrough.txt`。

## 23. 订单登记规则与 HTTP 示例

`POST /api/refund/orders`（必须带 `request_id`，幂等语义同第 3.5 节）：

```bash
curl -sS -X POST http://127.0.0.1:8080/api/refund/orders \
  -H 'Content-Type: application/json' \
  -H 'X-Request-Id: rf-reg-grp1' \
  --data '{
    "id": "GRP-G1",
    "session_id": "S1",
    "name": "同一团体的两笔合付",
    "tickets": [
      {"ticket_no": "T-G1-U", "allocations": [
        {"payment_id": "PAY-G1-1", "amount_cents": 3000}]},
      {"ticket_no": "T-G1-D", "allocations": [
        {"payment_id": "PAY-G1-1", "amount_cents": 1200},
        {"payment_id": "PAY-G1-2", "amount_cents": 1800}]},
      {"ticket_no": "T-G1-R", "allocations": [
        {"payment_id": "PAY-G1-1", "amount_cents": 1000},
        {"payment_id": "PAY-G1-2", "amount_cents": 2000}]}
    ]
  }'
# -> 201 {"order": {...每张票状态/分摊/退款进度...},
#         "payment_verification":[{"payment_id":"PAY-G1-1","received_cents":5200,...}, ...]}
```

校验顺序与拒绝码：JSON/字段/正整数分校验（`400 VALIDATION_ERROR`）→ 场次存在（`404 SESSION_NOT_FOUND`）→ 场次启用门岗台账（`409 GATE_LEDGER_NOT_ENABLED`）→ 场次 `active`（`409 REFUND_ORDER_REGISTRATION_CLOSED`）→ 订单 ID 唯一（`409 REFUND_ORDER_EXISTS`）→ 票号/分摊格式与单内重复 → 逐笔支付端核对（凭据不存在 `404 PAYMENT_NOT_FOUND`；合计不等 `422 ALLOCATION_SUM_MISMATCH`；已绑订单 `409 PAYMENT_ALREADY_BOUND`）→ 场次票号唯一（`409 TICKET_ALREADY_SOLD`）。所有校验失败整事务回滚，不写订单/绑定/幂等成功记录；修正后可用新请求号重新提交。

## 24. 按票资格判定（三条可退条件）

发起退款与票查询都在同一判定函数 `evaluate_ticket_gate` 中读取第三部分门岗表（`gate_entries / gate_tickets / gate_grants / gate_marks`），与回传核对、额度回收共用同一套视图：

1. **已核实进场 → `used`**：`gate_entries` 中存在 `(session_id, ticket_no)` 记录即不可退，无论其状态是 `present` 还是 `settled`（已离场）。
2. **从未分给任何门岗 → 可退**（`condition=never_assigned`）：`gate_tickets` 无该票记录；门岗只能验已下发给自己的票，故不存在补报进场的可能。
3. **所属门岗已结清入场交接 → 可退**（`condition=handover_settled`）：该票所属门岗 `gate_marks.reclaimed=1`（封存单到达且封存数量/哈希与中心收到的进场记录齐全一致）；封存集合即该门岗全部本地进场，其中没有此票即未放行。
4. **该门岗全部已发额度都已由核实进场记录用完 → 可退**（`condition=quota_fully_consumed`）：门岗视图 `consumed_known >= issued`（中心 `gate_entries` 计数 ≥ 累计下发额度）；所有额度槽位都对应核实的其他票，此票不在其中，门岗本地也不可能再为它放行。
5. **其余 → `gate_pending`**：典型是票属于一个仍有 `outstanding = issued - consumed_known` 留位且未回收的门岗（断网门岗可能已离线放行、记录未回传）。

流程级门禁：只有场次存在 `pending_clearance` 事件（该事件仅由读数失格导致的状态翻转写入，清场后仍保留）才允许发起退款；`active` 场次返回 `409 REFUND_FLOW_NOT_OPEN`；`pending_clearance` 与 `cleared` 均可办理（演示在确认清场后才退 T-G1-X）。门岗台账未启用的场次不能登记退费订单，也不进入本流程；旧场次、未预付票照常由门岗原方式验票，无需补录。

## 25. 退款执行、支付端幂等与故障复现

### 25.1 中心退款/催办/对账

- `POST /api/refund/orders/{order_id}/tickets/{ticket_no}/refund`：首次调用在一个写事务内完成“幂等检查 → 场次/资格复核 → 建申请与固定行 → 逐行调用支付端 → 逐行落状态/尝试 → 保存幂等结果”；申请已存在时同一入口即**重复催办/继续办理**：只处理未 `succeeded` 的行（`failed` 重新发起、`unknown` 重新调用由支付端幂等回放/结算、`pending` 发起），已成功行跳过。同一票另有进程内票级 `RLock` 串行化并发办理；资金严格一次最终由支付端稳定号保证。
- `POST /api/refund/reconcile`（可带 `{"order_id":...,"ticket_no":...,"payment_id":...}` 过滤）：对所有未结清行按原付款查询支付端 `GET /payments/{credential}`，用 `refund_id` 精确匹配成功指令并把行确认为 `succeeded`（`confirmed_by_payment_record`）；支付端不可达时逐笔记入 `payment_errors` 与对账尝试，不臆造结果；金额不符记 `RECONCILE_AMOUNT_MISMATCH`。连接恢复后“对账”或再次调用退款入口“继续办理”均可结清。
- `GET /api/refund/payments/{payment_id}`：中心代查支付端，直接返回该凭据的实收/累计实退/全部退款指令；支付端不可达时 `502 PAYMENT_UNREACHABLE`。

### 25.2 支付端进程（`payment.py`）

独立 HTTP 服务 + 独立 SQLite（WAL），与中心库互不相干，重启后原付款、退款指令与故障脚本都在：

| 方法/路径 | 用途 |
|---|---|
| `GET /healthz` | 健康检查 |
| `POST /admin/payments` | 登记原付款 `{"credential":"PAY-G1-1","received_cents":5200,"note":"..."}`；凭据唯一（重复 `409 PAYMENT_EXISTS`），实收为正整数分 |
| `GET /payments` / `GET /payments/{credential}` | 列出/查询原付款：`received_cents`、`refunded_cents`、`remaining_refundable_cents`、`refunds[]`（每条成功指令的 `refund_id/amount_cents/settled_at`） |
| `POST /payments/{credential}/refunds` | 退款指令 `{"refund_id":"RF-...","amount_cents":1000}`；按 `refund_id` 幂等 |
| `POST /admin/faults` | 故障脚本 `{"credential":...,"mode":"reject"|"drop_reply"|"none","times":1..100}`（持久化剩余次数） |
| `GET /admin/faults` | 查看故障脚本 |

三类情形的复现方式与语义：

- **明确拒绝**：对某凭据设置 `mode=reject,times=1` 后下一笔退款返回 `409 REFUND_DECLINED`；支付端**不写退款指令、不增加 `refunded_cents`**（仅写 `refund_attempts` 审计），因此中心把行置 `failed`，故障解除后用**同一稳定 `refund_id`** 重试即可成功——“明确失败的部分可重试”。
- **已退款但回复丢失**：`mode=drop_reply` 时支付端在同一把进程锁内完成“插入 `refund_instructions`（主键 refund_id）+ 累加 `payments.refunded_cents`”并提交，随后不发送任何 HTTP 响应直接 `shutdown/close` TCP；中心客户端得到 `RemoteDisconnected/连接重置`，行置 `unknown`。此时查支付端能看到钱已退；对账（或同号催办的幂等回放）即可确认。
- **暂时断开**：用 `proxy.py` 串在中心与支付端之间，`POST <control>/down` 后代理立即挂断新连接，中心得到真实连接错误（`PAYMENT_UNREACHABLE`/502）；该调用通常到不了支付端，`/up` 后对账/催办继续。演示 `refund_demo.py` 与 curl 剧本都实际操作该代理。

资金不变量在支付端强制：`refund_id` 主键唯一（同号同凭据同金额重放返回原结果并标 `replayed:true`；同号不同内容 `409 IDEMPOTENCY_CONFLICT`）；锁内检查 `refunded_cents + amount <= received_cents`，超限 `409 REFUND_EXCEEDS_RECEIVED`；明确拒绝不占用退款号。中心侧登记时的“分摊合计=实收 + 一付款一订单 + 稳定号按分摊行生成”进一步保证每笔应退金额在并发、超时、两端重启后只退一次。

## 26. 退费 HTTP API 一览

所有 mutation 均需 `request_id`（JSON 字段或 `X-Request-Id` 头，≤128 字符），沿用共享 `idempotency_keys`：同号同方法同路径同内容返回首次状态码与响应体并加 `"replayed": true`；同号不同内容 `409 IDEMPOTENCY_CONFLICT`；成功结果持久化，`GET /api/requests/{request_id}` 同样可查。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/refund/ledger` | 完整退费台账：订单、票四态、依据、分摊、退款行/尝试、绑定与汇总 |
| GET | `/api/refund/orders/{order_id}` | 单个团体订单详情（含全部票视图） |
| GET | `/api/refund/tickets/{ticket_no}[?session_id=...]` | 按票号查票（跨场次同号且未给 session 时 `409 TICKET_NUMBER_AMBIGUOUS`） |
| GET | `/api/refund/sessions/{session_id}/tickets/{ticket_no}` | 场次+票号精确查票 |
| GET | `/api/refund/orders/{order_id}/tickets/{ticket_no}` | 订单内查票 |
| GET | `/api/refund/payments/{payment_id}` | 中心代查支付端原付款实际退款 |
| POST | `/api/refund/orders` | 开放期间登记已付款团体订单 |
| POST | `/api/refund/orders/{order_id}/tickets/{ticket_no}/refund` | 按票发起退款/重复催办（body 可带 `note`） |
| POST | `/api/refund/reconcile` | 从支付端记录对账并确认待核行（可带过滤） |

常见错误码：

| HTTP | code | 触发条件 |
|---:|---|---|
| 400 | `VALIDATION_ERROR` / `INVALID_JSON` / `REQUEST_ID_REQUIRED` / `PAYLOAD_TOO_LARGE` | 字段、正整数分、JSON、请求号、体大小 |
| 404 | `SESSION_NOT_FOUND` / `REFUND_ORDER_NOT_FOUND` / `REFUND_TICKET_NOT_FOUND` / `PAYMENT_NOT_FOUND` | 资源或支付凭据不存在 |
| 409 | `IDEMPOTENCY_CONFLICT` | 请求号用于不同内容 |
| 409 | `GATE_LEDGER_NOT_ENABLED` | 场次未启用门岗台账却登记退费订单 |
| 409 | `REFUND_ORDER_REGISTRATION_CLOSED` | 场次非 active（已待清场/清场）才登记 |
| 409 | `REFUND_ORDER_EXISTS` / `PAYMENT_ALREADY_BOUND` / `TICKET_ALREADY_SOLD` | 订单/原付款/票号唯一约束冲突 |
| 409 | `TICKET_NUMBER_AMBIGUOUS` | 票号跨多场次且未指定 session |
| 409 | `REFUND_FLOW_NOT_OPEN` | 场次从未因测厚进入待清场 |
| 409 | `TICKET_ALREADY_USED` | 票已有核实进场记录（含已离场） |
| 409 | `TICKET_GATE_CONFIRMATION_PENDING` | 门岗使用情况未明（响应 details 附门岗依据） |
| 422 | `ALLOCATION_SUM_MISMATCH` | 某原付款分摊合计不等于支付端实收 |
| 502 | `PAYMENT_UNREACHABLE` | 中心到支付端断网/超时/回复丢失 |
| 409（支付端） | `REFUND_DECLINED` / `REFUND_EXCEEDS_RECEIVED` / `PAYMENT_EXISTS` | 模拟明确拒绝 / 累计退款超实收 / 凭据重复 |

查询示例（购票后售票处日常）：

```bash
BASE=http://127.0.0.1:8080
curl -sS "$BASE/api/refund/ledger" | python3 -m json.tool      # 全部票态与退款进度
curl -sS "$BASE/api/refund/sessions/S1/tickets/T-G1-U"        # 单票依据
curl -sS "$BASE/api/refund/payments/PAY-G1-1"                 # 支付端实际退回
# 发起/催办（可换不同 request_id 反复调用；同一票的资金号不变）
curl -sS -X POST "$BASE/api/refund/orders/GRP-G1/tickets/T-G1-R/refund" \
  -H 'Content-Type: application/json' -H 'X-Request-Id: rf-r-tr-2' --data '{"note":"催办"}'
# 恢复后对账
curl -sS -X POST "$BASE/api/refund/reconcile" \
  -H 'Content-Type: application/json' -H 'X-Request-Id: rf-rec-up' --data '{}'
```

## 27. 并发、事务、重启与测试

- 中心退费表与既有四套表同在 `data/ledger.db`（WAL），写操作走共享 `Database.write_tx`（进程内 `RLock` + `BEGIN IMMEDIATE` + `busy_timeout`）与共享 `idempotency_keys`；退款编排把支付调用放在事务内按行执行，单行支付失败被捕获并落为行状态/尝试，不影响其他行，整次办理的票视图与幂等结果在同一事务提交。
- 票级 `RLock` 让同一票的并发 HTTP 办理串行化；不同票仍由数据库写锁串行化提交，等价于某个串行顺序。`examples/refund_demo.py` 步骤 8 的 8 线程并发与 `tests/test_refund.py::test_concurrent_urges_one_refund_each`（含 8 线程同请求号）验证“恰好一条支付指令、一笔金额”。
- 崩溃/重启语义：若中心在支付调用后、事务提交前崩溃，中心状态整体回滚而支付端可能已结算；重试时确定性 `payment_refund_id` 在支付端命中成功指令回放或由对账确认，不会重复动钱。演示步骤 9 与 `test_center_restart_keeps_progress_and_allocations` 重建服务/重开同一库验证进度与分摊；`RealPaymentProcessTests` 真实启停 `payment.py` 同一持久库验证退款指令、余额、故障脚本与重放持久。
- 测试：`python3 -I tests/test_refund.py`（10 用例，全部通过）；既有 `tests/test_ledger.py`（6）、`tests/test_gate_ledger.py`（9）、`tests/test_rental.py`（10）与三个 `examples/*_demo.py` / curl 剧本均保持通过。
- 规模边界沿用本地值班台模拟定位：单次订单 ≤100 张票、每张票分摊 ≤20 笔、请求体 ≤1 MB、ID 规则与既有接口一致；支付客户端超时 6 秒（`server.py --payment-url` 由 `RefundService` 使用），故障与断网在本地进程/代理下即时复现。
