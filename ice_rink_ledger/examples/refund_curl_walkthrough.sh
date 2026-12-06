#!/usr/bin/env bash
# Reproducible curl walkthrough for the ticket-refund ledger (Part 4).
#
# Starts, on ephemeral ports with fresh SQLite files:
#   - the center HTTP backend (server.py) with the refund API enabled,
#     pointing at a togglable TCP proxy in front of
#   - the independent payment simulator (payment.py, own persistent DB).
#
# The story (same group order, two original payments):
#   1. gate-ledger session S-RC opened while active; group GRC registers
#      two tickets with exact per-payment allocations (PAY-C1=2500,
#      PAY-C2=2500 cents);
#   2. T-CP is assigned to gate A whose quota has not been reported back
#      -> stays "gate_pending" and its refund is refused;
#   3. a thickness reading correction puts S-RC into pending_clearance;
#   4. T-CR (never assigned to any gate) is refunded across its two
#      payments: PAY-C1 hits "reply lost after commit", PAY-C2 is
#      explicitly rejected;
#   5. the payment link is cut (proxy /down) and reconcile reports
#      unreachable; after /up, reconcile confirms PAY-C1 from the
#      payment's persistent records; the failed PAY-C2 is retried and
#      succeeds;
#   6. the original request number replay returns the first response;
#      a final embedded Python verifier checks every money invariant.
#
# Every business request below is a real curl call; raw JSON and logs
# stay in the temporary work directory printed at the start.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d /tmp/ice-refund-curl-XXXXXX)"
echo "Temporary work directory: $WORK"

freeport() {
  python3 -I -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()'
}
PORT_CENTER="$(freeport)"; PORT_PAY="$(freeport)"
PORT_PROXY="$(freeport)"; PORT_CTRL="$(freeport)"
BASE="http://127.0.0.1:$PORT_CENTER"
PAYBASE="http://127.0.0.1:$PORT_PAY"
CTRL="http://127.0.0.1:$PORT_CTRL"

python3 -I "$ROOT/payment.py" --host 127.0.0.1 --port "$PORT_PAY" \
  --db "$WORK/payment.db" >"$WORK/payment.log" 2>&1 &
PAY_PID=$!
python3 -I "$ROOT/proxy.py" --listen "$PORT_PROXY" --target "127.0.0.1:$PORT_PAY" \
  --control "$PORT_CTRL" >"$WORK/proxy.log" 2>&1 &
PROXY_PID=$!
python3 -I "$ROOT/server.py" --host 127.0.0.1 --port "$PORT_CENTER" \
  --db "$WORK/center.db" --payment-url "http://127.0.0.1:$PORT_PROXY" \
  >"$WORK/server.log" 2>&1 &
CENTER_PID=$!
trap 'kill "$CENTER_PID" "$PROXY_PID" "$PAY_PID" 2>/dev/null || true' EXIT

wait_ready() {
  local url="$1" name="$2" pid="$3" log="$4"
  for _ in $(seq 1 150); do
    if curl -fsS "$url" >/dev/null 2>&1; then return 0; fi
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "$name failed to start; log: $log" >&2; cat "$log" >&2; exit 1
    fi
    sleep 0.1
  done
  echo "$name did not become ready" >&2; exit 1
}
wait_ready "$BASE/healthz" center "$CENTER_PID" "$WORK/server.log"
wait_ready "$PAYBASE/healthz" payment "$PAY_PID" "$WORK/payment.log"
for _ in $(seq 1 50); do curl -fsS "$CTRL/state" >/dev/null 2>&1 && break; sleep 0.1; done

cpost() {
  local title="$1" path="$2" request_id="$3" data="$4"
  printf '\n======================================================================\n'
  printf '# %s\n' "$title"
  printf '$ curl -sS -X POST "%s%s" -H "X-Request-Id: %s" --data %s\n' \
    "$BASE" "$path" "$request_id" "'$data'"
  curl -sS -X POST "$BASE$path" -H 'Content-Type: application/json' \
    -H "X-Request-Id: $request_id" --data "$data" -w '\n[HTTP %{http_code}]\n'
}

cget() {
  local title="$1" path="$2"
  printf '\n======================================================================\n'
  printf '# %s\n' "$title"
  printf '$ curl -sS "%s%s"\n' "$BASE" "$path"
  curl -sS "$BASE$path" -w '\n[HTTP %{http_code}]\n'
}

ppost() {
  local title="$1" path="$2" data="$3"
  printf '\n----------------------------------------------------------------------\n'
  printf '# [payment-end] %s\n' "$title"
  printf '$ curl -sS -X POST "%s%s" --data %s\n' "$PAYBASE" "$path" "'$data'"
  curl -sS -X POST "$PAYBASE$path" -H 'Content-Type: application/json' \
    --data "$data" -w '\n[HTTP %{http_code}]\n'
}

pget() {
  local title="$1" path="$2"
  printf '\n----------------------------------------------------------------------\n'
  printf '# [payment-end] %s\n' "$title"
  printf '$ curl -sS "%s%s"\n' "$PAYBASE" "$path"
  curl -sS "$PAYBASE$path" -w '\n[HTTP %{http_code}]\n'
}

ctrl() {
  local action="$1"
  printf '\n# proxy control: POST %s -> ' "$action"
  curl -sS -X POST "$CTRL/$action" -w ' [HTTP %{http_code}]\n'
}

# ---- 1. 测厚周期 + 启用门岗台账的开放场次 ---------------------------------
cpost "1. Register thickness cycle RC (cell C1 open interval [90,110] mm)" \
  "/api/cycles" "curl-rc-cycle" \
  '{"id":"RC","name":"curl 退费剧本","cells":[{"id":"C1","initial_mm":100,"open_min_mm":90,"open_max_mm":110}]}'

cpost "2. Ambiguous maintenance pass P1 (length 0 or 1, +25 mm per C1)" \
  "/api/cycles/RC/passes" "curl-rc-pass" \
  '{"id":"PC1","route":["C1"],"delta_mm":25,"possible_lengths":[0,1]}'

cpost "3. Anchor reading R0 = 100 after P1 forces length 0" \
  "/api/cycles/RC/readings" "curl-rc-r0" \
  '{"id":"RR0","cell_id":"C1","value_mm":100,"anchor_type":"pass","anchor_pass_id":"PC1"}'

cpost "4. Open SRC with the gate ledger enabled (max occupancy 10)" \
  "/api/cycles/RC/sessions" "curl-rc-open" \
  '{"id":"SRC","cell_ids":["C1"],"gate_ledger":{"max_occupancy":10}}'

# ---- 2. 支付端两笔原付款（独立进程 + 持久库） -----------------------------
ppost "5. Register original payment PAY-C1 with received 2500 cents" \
  "/admin/payments" '{"credential":"PAY-C1","received_cents":2500}'
ppost "6. Register original payment PAY-C2 with received 2500 cents" \
  "/admin/payments" '{"credential":"PAY-C2","received_cents":2500}'

# ---- 3. 门岗额度：T-CP 分给 A，但回传记录尚未到达（断网门岗情形） ----------
cpost "7. Grant gate A quota 2 with tickets T-CP and T-CX (no upload yet)" \
  "/api/sessions/SRC/gate-grants" "curl-rc-grant" \
  '{"gate_id":"A","amount":2,"tickets":["T-CP","T-CX"]}'

# ---- 4. 开放期间登记团体单 GRC，分摊合计严格等于实收 ------------------------
cpost "8. Register paid group order GRC: T-CP pending gate, T-CR refundable" \
  "/api/refund/orders" "curl-reg-grc" \
  '{"id":"GRC","session_id":"SRC","name":"curl 同一团体两笔合付","tickets":[
    {"ticket_no":"T-CP","allocations":[
      {"payment_id":"PAY-C1","amount_cents":2000},
      {"payment_id":"PAY-C2","amount_cents":1000}]},
    {"ticket_no":"T-CR","allocations":[
      {"payment_id":"PAY-C1","amount_cents":500},
      {"payment_id":"PAY-C2","amount_cents":1500}]}]}'

# ---- 5. 测厚订正使场次进入待清场 -------------------------------------------
cpost "9. Correction RR1 = 125 replaces RR0: C1 out of [90,110], SRC pending" \
  "/api/cycles/RC/readings" "curl-rc-r1" \
  '{"id":"RR1","cell_id":"C1","value_mm":125,"anchor_type":"pass","anchor_pass_id":"PC1","replaces_reading_id":"RR0"}'

cget "10. Query T-CP: expected gate_pending with gate A outstanding quota evidence" \
  "/api/refund/sessions/SRC/tickets/T-CP"
cget "11. Query T-CR: expected refundable, condition never_assigned_to_gate" \
  "/api/refund/sessions/SRC/tickets/T-CR"

cpost "12. Refund attempt on T-CP is refused (gate usage not clear)" \
  "/api/refund/orders/GRC/tickets/T-CP/refund" "curl-rf-cp" '{}'

# ---- 6. 故障脚本：PAY-C1 丢回复，PAY-C2 明确拒绝 ---------------------------
ppost "13. Arm PAY-C1: next refund commits but the reply is dropped" \
  "/admin/faults" '{"credential":"PAY-C1","mode":"drop_reply","times":1}'
ppost "14. Arm PAY-C2: next refund is explicitly rejected" \
  "/admin/faults" '{"credential":"PAY-C2","mode":"reject","times":1}'

RF_BODY='{"note":"curl 首次按票退款：一笔丢回复、一笔被拒"}'
cpost "15. Refund T-CR: two allocation lines -> PAY-C1 unknown, PAY-C2 failed" \
  "/api/refund/orders/GRC/tickets/T-CR/refund" "curl-rf-1" "$RF_BODY"

pget "16. Payment-end actuals after step 15: PAY-C1 refunded 500 (reply lost)" \
  "/payments/PAY-C1"
pget "17. Payment-end actuals: PAY-C2 untouched (explicit rejection)" \
  "/payments/PAY-C2"

# ---- 7. 暂时断开支付链路；对账报不可达 --------------------------------------
ctrl down
cget "18. Link cut: center proxy query to PAY-C1 returns 502 PAYMENT_UNREACHABLE" \
  "/api/refund/payments/PAY-C1"
cpost "19. Reconcile while link down: per-payment errors, nothing guessed" \
  "/api/refund/reconcile" "curl-rc-down" '{}'
ctrl up
sleep 0.3

# ---- 8. 恢复后对账确认丢回复的那笔；重试明确失败的那笔 ----------------------
cpost "20. Reconcile after recovery: PAY-C1 confirmed from payment records" \
  "/api/refund/reconcile" "curl-rc-up" '{}'
ppost "21. Clear the PAY-C2 rejection fault" \
  "/admin/faults" '{"credential":"PAY-C2","mode":"none"}'
cpost "22. Repeat urge on T-CR: retry PAY-C2 -> both lines confirmed" \
  "/api/refund/orders/GRC/tickets/T-CR/refund" "curl-rf-2" \
  '{"note":"curl 恢复后催办重试"}'
cpost "23. Reconcile again: no open lines" \
  "/api/refund/reconcile" "curl-rc-final" '{}'

pget "24. Final payment-end facts: PAY-C1=500 (1 instruction), PAY-C2=1500 (1)" \
  "/payments/PAY-C1"
pget "25. Final payment-end facts for PAY-C2" \
  "/payments/PAY-C2"
cget "26. Full refund ledger summary" "/api/refund/ledger"

# ---- 9. 原请求号重送沿用幂等规则 -------------------------------------------
cpost "27. Resend the original refund request id/body: returns first response (replayed)" \
  "/api/refund/orders/GRC/tickets/T-CR/refund" "curl-rf-1" "$RF_BODY"

# ---- 10. 机器校验所有关键不变量 --------------------------------------------
echo
echo "======================================================================"
echo "# Final verifier (real HTTP against the running stack)"
BASE="$BASE" PAYBASE="$PAYBASE" python3 -I - <<'PYEOF'
import json, os, urllib.request, urllib.error

BASE = os.environ["BASE"]
PAY = os.environ["PAYBASE"]
checks = 0

def get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read().decode())

def post(url, body, rid):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "X-Request-Id": rid})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())

def ok(cond, msg):
    global checks
    checks += 1
    print(("  VERIFY ✓ " if cond else "  VERIFY ✗ ") + msg)
    if not cond:
        raise SystemExit(1)

t = get(f"{BASE}/api/refund/sessions/SRC/tickets/T-CR")["ticket"]
ok(t["state"] == "refund_applied" and t["refund"]["all_confirmed"], "T-CR refund_applied and fully confirmed")
lines = {l["payment_id"]: l for l in t["refund"]["lines"]}
ok(lines["PAY-C1"]["status"] == "succeeded" and lines["PAY-C1"]["confirmed_cents"] == 500, "PAY-C1 line confirmed 500 after reconcile")
ok(lines["PAY-C2"]["status"] == "succeeded" and lines["PAY-C2"]["confirmed_cents"] == 1500, "PAY-C2 line confirmed 1500 after retry")
ok(lines["PAY-C2"]["attempts"] == 2, "PAY-C2 has 2 attempts (rejected then retried)")

cp = get(f"{BASE}/api/refund/sessions/SRC/tickets/T-CP")["ticket"]
ok(cp["state"] == "gate_pending" and cp["block_code"] == "TICKET_GATE_CONFIRMATION_PENDING", "T-CP remains gate_pending and was never refunded")

o = get(f"{BASE}/api/refund/orders/GRC")["order"]
tr = next(x for x in o["tickets"] if x["ticket_no"] == "T-CR")
ok(tr["allocations"] == [{"payment_id": "PAY-C1", "amount_cents": 500},
                         {"payment_id": "PAY-C2", "amount_cents": 1500}],
   "T-CR original allocation snapshot unchanged")
cp_alloc = next(x for x in o["tickets"] if x["ticket_no"] == "T-CP")
ok(cp_alloc["allocations"] == [{"payment_id": "PAY-C1", "amount_cents": 2000},
                               {"payment_id": "PAY-C2", "amount_cents": 1000}],
   "T-CP original allocation snapshot unchanged")

for pid, refunded, rid in [("PAY-C1", 500, "RF-GRC-T-CR-PAY-C1"),
                           ("PAY-C2", 1500, "RF-GRC-T-CR-PAY-C2")]:
    p = get(f"{PAY}/payments/{pid}")
    ok(p["refunded_cents"] == refunded and len(p["refunds"]) == 1
       and p["refunds"][0]["refund_id"] == rid,
       f"payment end {pid}: actual refunded={refunded}, exactly one stable instruction")

status, replay = post(f"{BASE}/api/refund/orders/GRC/tickets/T-CR/refund",
                      {"note": "curl 首次按票退款：一笔丢回复、一笔被拒"}, "curl-rf-1")
ok(status == 200 and replay.get("replayed") is True
   and [l["status"] for l in replay["ticket"]["refund"]["lines"]] == ["unknown", "failed"],
   "original request id replay returns the first response with replayed=true")

led = get(f"{BASE}/api/refund/ledger")["summary"]
ok(led["confirmed_refunded_cents"] == 2000, f"ledger confirmed total 2000 cents (got {led['confirmed_refunded_cents']})")
print(f"\n# curl refund walkthrough verifier passed: {checks} checks")
PYEOF

printf '\n======================================================================\n'
printf '# Refund curl walkthrough finished. Work dir (logs/DBs): %s\n' "$WORK"
printf '# Key codes: 422/409 validation & gate blocks; 502 during proxy down;\n'
printf '# 200 refund/reconcile; replay step 27 carries "replayed": true.\n'
