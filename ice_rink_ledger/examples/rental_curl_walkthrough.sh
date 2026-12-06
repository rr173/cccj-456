#!/usr/bin/env bash
# Reproducible curl walkthrough for the ice-rink skate-rental ledger.
# Starts a temporary server on an ephemeral port with a fresh SQLite
# database and plays the three required situations:
#   1. overlapping member option sets -> distinct shoes;
#   2. a new order re-arranges not-yet-picked groups' planned shoes;
#   3. concrete overdue loan -> whole groups 待调剂 -> partial returns
#      restore commitments in acceptance order, and a newer order cannot
#      preempt the older pending group.
# Every request is a real curl call; raw JSON responses are saved under
# the temporary work directory (resp-*.json) while the transcript prints a
# compact summary.  The full pretty JSON is always available by re-running
# the same curl commands against the printed base URL.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d /tmp/ice-rink-rental-curl-XXXXXX)"
DB="$WORK/rental.db"
LOG="$WORK/server.log"
PORT="${PORT:-$(python3 -I -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')}"
BASE="http://127.0.0.1:$PORT"

python3 -I "$ROOT/server.py" --host 127.0.0.1 --port "$PORT" --db "$DB" >"$LOG" 2>&1 &
SERVER_PID=$!
trap 'kill "$SERVER_PID" 2>/dev/null || true' EXIT

for _ in $(seq 1 100); do
  if curl -fsS "$BASE/healthz" >/dev/null 2>&1; then
    break
  fi
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    echo "server failed to start; log: $LOG" >&2
    cat "$LOG" >&2
    exit 1
  fi
  sleep 0.1
done

cat >"$WORK/summarize.py" <<'PYEOF'
import json, sys

def brief_shoe(s):
    loan = s.get("active_loan")
    loan_s = f" loan={loan['order_id']}:{loan['member_id']}@p{loan['picked_at_clock']}" if loan else ""
    over = " OVERDUE" if s.get("overdue") else ""
    return f"    shoe {s['id']} size={s['size']} style={s['style']} {s['status']}{over}{loan_s}"

def brief_order(o):
    plan = o.get("plan")
    plan_s = " plan=" + json.dumps(plan, ensure_ascii=False, sort_keys=True) if plan else ""
    extra = []
    if o.get("picked_at_clock") is not None:
        extra.append(f"picked@{o['picked_at_clock']}")
    if o.get("returned_at_clock") is not None:
        extra.append(f"returned@{o['returned_at_clock']}")
    if o.get("expired_at_clock") is not None:
        extra.append(f"expired@{o['expired_at_clock']}")
    if o.get("canceled_at_clock") is not None:
        extra.append(f"canceled@{o['canceled_at_clock']}")
    rets = o.get("returns") or []
    ret_s = ""
    if rets:
        ret_s = " returns=[" + ", ".join(
            f"{r['shoe_id']}->{r['member_id']}@{r['returned_at_clock']}"
            + ("(repair)" if r.get("needs_repair") else "") for r in rets
        ) + "]"
    evs = [e["event_type"] for e in o.get("events", [])]
    ev_s = f" events={evs}" if evs else ""
    reason = o.get("pending_reason")
    reason_s = f" pending_reason={reason.get('reason') if isinstance(reason, dict) else reason}" if reason else ""
    return f"    order {o['id']} seq={o['accept_seq']} [{o['start']},{o['end']}) {o['status']} " + " ".join(extra) + plan_s + ret_s + reason_s + ev_s

raw = open(sys.argv[1], encoding="utf-8").read()
try:
    b = json.loads(raw)
except json.JSONDecodeError:
    print(raw[:2000]); sys.exit(0)
if "error" in b:
    e = b["error"]
    print(f"  ERROR {e.get('code')}: {e.get('message')}")
    if e.get("details"):
        print("  details=" + json.dumps(e["details"], ensure_ascii=False)[:1200])
    sys.exit(0)
if b.get("replayed"):
    print("  [replayed original successful result]")
if "clock" in b:
    print(f"  clock={b['clock']}" + (f" previous={b.get('previous_clock')} advanced={b.get('advanced')}" if "previous_clock" in b else ""))
if "changed" in b:
    print(f"  changed={b['changed']}")
if "expired_order_ids" in b:
    print(f"  expired_order_ids={b['expired_order_ids']} overdue_shoe_ids={b['overdue_shoe_ids']}")
if "order_fully_returned" in b:
    print(f"  order_fully_returned={b['order_fully_returned']}")
if "retention" in b:
    print(f"  retention committed={b['retention']['committed_order_ids']} "
          f"pending={b['retention']['pending_order_ids']}")
if "counts" in b:
    print(f"  counts={json.dumps(b['counts'], ensure_ascii=False, sort_keys=True)}")
if "order" in b and isinstance(b["order"], dict):
    brief_order(b["order"])
if "shoe" in b and isinstance(b["shoe"], dict):
    brief_shoe(b["shoe"])
if "shoes" in b and isinstance(b["shoes"], list):
    for s in b["shoes"]:
        brief_shoe(s)
if "orders" in b and isinstance(b["orders"], list):
    for o in b["orders"]:
        brief_order(o)
if "added_shoe_ids" in b:
    print(f"  added_shoe_ids={b['added_shoe_ids']}")
PYEOF

RESP_NO=0
summarize() {
  python3 -I "$WORK/summarize.py" "$1"
}

post() {
  local title="$1" path="$2" request_id="$3" data="$4"
  RESP_NO=$((RESP_NO + 1))
  local body="$WORK/resp-$(printf '%02d' "$RESP_NO").json"
  printf '\n======================================================================\n'
  printf '# %s\n' "$title"
  printf '$ curl -sS -X POST "%s%s" \\\n' "$BASE" "$path"
  printf '    -H "Content-Type: application/json" \\\n'
  printf '    -H "X-Request-Id: %s" \\\n' "$request_id"
  printf "    --data '%s'\n" "$data"
  curl -sS -X POST "$BASE$path" \
    -H 'Content-Type: application/json' \
    -H "X-Request-Id: $request_id" \
    --data "$data" -o "$body" -w '[HTTP %{http_code}]\n'
  summarize "$body"
}

get() {
  local title="$1" path="$2"
  RESP_NO=$((RESP_NO + 1))
  local body="$WORK/resp-$(printf '%02d' "$RESP_NO").json"
  printf '\n======================================================================\n'
  printf '# %s\n' "$title"
  printf '$ curl -sS "%s%s"\n' "$BASE" "$path"
  curl -sS "$BASE$path" -o "$body" -w '[HTTP %{http_code}]\n'
  summarize "$body"
}

echo "Temporary work directory: $WORK"
echo "Server log: $LOG"
echo "Raw responses: $WORK/resp-*.json"

# --------------------------------------------------------------- Act 1
post "A1-1 Register three 花样刀 shoes (41/42/43)" \
  "/api/rental/shoes" "curl-a-add" \
  '{"shoes":[{"id":"A-41-HUA","size":41,"style":"花样刀"},{"id":"A-42-HUA","size":42,"style":"花样刀"},{"id":"A-43-HUA","size":43,"style":"花样刀"}]}'

post "A1-2 ORD-A1: M2 only accepts 41; M1 accepts 41/42 (overlapping options)" \
  "/api/rental/orders" "curl-a-create" \
  '{"id":"ORD-A1","start":10,"end":20,"members":[{"id":"M1","options":[{"size":41,"style":"花样刀"},{"size":42,"style":"花样刀"}]},{"id":"M2","options":[{"size":41,"style":"花样刀"}]}]}'

post "A1-3 Replay the identical creation request number" \
  "/api/rental/orders" "curl-a-create" \
  '{"id":"ORD-A1","start":10,"end":20,"members":[{"id":"M1","options":[{"size":41,"style":"花样刀"},{"size":42,"style":"花样刀"}]},{"id":"M2","options":[{"size":41,"style":"花样刀"}]}]}'

post "A1-4 Same request number with changed content -> 409 IDEMPOTENCY_CONFLICT" \
  "/api/rental/orders" "curl-a-create" \
  '{"id":"ORD-A1-CHANGED","start":10,"end":20,"members":[]}'

post "A1-5 Advance clock to 10 (ORD-A1 start)" \
  "/api/rental/clock/advance" "curl-a-clk10" '{"to":10}'

post "A1-6 Bad pickup: M2 given size 43 it does not accept -> 422" \
  "/api/rental/orders/ORD-A1/pickup" "curl-a-pick-bad" \
  '{"assignments":[{"member_id":"M1","shoe_id":"A-42-HUA"},{"member_id":"M2","shoe_id":"A-43-HUA"}]}'

post "A1-7 Confirm whole-group pickup with per-person shoe numbers" \
  "/api/rental/orders/ORD-A1/pickup" "curl-a-pickup" \
  '{"assignments":[{"member_id":"M1","shoe_id":"A-42-HUA"},{"member_id":"M2","shoe_id":"A-41-HUA"}]}'

post "A1-8 Return A-41 separately (normal)" \
  "/api/rental/shoes/A-41-HUA/return" "curl-a-ret41" '{"note":"正常归还"}'

post "A1-9 Return A-42 separately and flag it for repair" \
  "/api/rental/shoes/A-42-HUA/return" "curl-a-ret42" \
  '{"needs_repair":true,"note":"刃口需研磨"}'

post "A1-10 Repair finished: restore A-42" \
  "/api/rental/shoes/A-42-HUA/restore" "curl-a-rest42" '{"reason":"研磨完成"}'

post "A1-11 Disable un-lent A-43 for maintenance, then restore it" \
  "/api/rental/shoes/A-43-HUA/disable" "curl-a-dis43" '{"reason":"例行检修"}'

post "A1-12 Restore A-43" \
  "/api/rental/shoes/A-43-HUA/restore" "curl-a-res43" '{}'

# --------------------------------------------------------------- Act 2
post "B-1 Register seven 球刀 shoes B-40..B-46" \
  "/api/rental/shoes" "curl-b-add" \
  '{"shoes":[{"id":"B-40-QIU","size":40,"style":"球刀"},{"id":"B-41-QIU","size":41,"style":"球刀"},{"id":"B-42-QIU","size":42,"style":"球刀"},{"id":"B-43-QIU","size":43,"style":"球刀"},{"id":"B-44-QIU","size":44,"style":"球刀"},{"id":"B-45-QIU","size":45,"style":"球刀"},{"id":"B-46-QIU","size":46,"style":"球刀"}]}'

post "B-2 Create ORD-B1 (broad 40/41/44 options)" \
  "/api/rental/orders" "curl-b-create1" \
  '{"id":"ORD-B1","start":30,"end":40,"members":[{"id":"B1-M1","options":[{"size":40,"style":"球刀"},{"size":41,"style":"球刀"},{"size":44,"style":"球刀"}]},{"id":"B1-M2","options":[{"size":40,"style":"球刀"},{"size":41,"style":"球刀"},{"size":44,"style":"球刀"}]}]}'

post "B-3 Create ORD-B2 (chain 41/42/45, 42/43/45)" \
  "/api/rental/orders" "curl-b-create2" \
  '{"id":"ORD-B2","start":30,"end":40,"members":[{"id":"B2-M1","options":[{"size":41,"style":"球刀"},{"size":42,"style":"球刀"},{"size":45,"style":"球刀"}]},{"id":"B2-M2","options":[{"size":42,"style":"球刀"},{"size":43,"style":"球刀"},{"size":45,"style":"球刀"}]}]}'

post "B-4 Create ORD-B3: tight overlap forces re-arrangement of B1/B2 plans" \
  "/api/rental/orders" "curl-b-create3" \
  '{"id":"ORD-B3","start":30,"end":40,"members":[{"id":"B3-M1","options":[{"size":40,"style":"球刀"},{"size":41,"style":"球刀"}]},{"id":"B3-M2","options":[{"size":41,"style":"球刀"},{"size":42,"style":"球刀"}]}]}'

post "B-5 Advance clock to 30 (B slot start)" \
  "/api/rental/clock/advance" "curl-b-clk30" '{"to":30}'

post "B-6 Pickup ORD-B1 with a wrong-style shoe -> 422" \
  "/api/rental/orders/ORD-B1/pickup" "curl-b-pick-bad" \
  '{"assignments":[{"member_id":"B1-M1","shoe_id":"A-41-HUA"},{"member_id":"B1-M2","shoe_id":"B-44-QIU"}]}'

post "B-7 Pickup ORD-B1 using the rearranged plan (B1-M1=B-41, B1-M2=B-44)" \
  "/api/rental/orders/ORD-B1/pickup" "curl-b-pick1" \
  '{"assignments":[{"member_id":"B1-M1","shoe_id":"B-41-QIU"},{"member_id":"B1-M2","shoe_id":"B-44-QIU"}]}'

post "B-8 Pickup ORD-B2 using its refreshed plan (B2-M1=B-45, B2-M2=B-43)" \
  "/api/rental/orders/ORD-B2/pickup" "curl-b-pick2" \
  '{"assignments":[{"member_id":"B2-M1","shoe_id":"B-45-QIU"},{"member_id":"B2-M2","shoe_id":"B-43-QIU"}]}'

post "B-9 Pickup ORD-B3 (B3-M1=B-40, B3-M2=B-42)" \
  "/api/rental/orders/ORD-B3/pickup" "curl-b-pick3" \
  '{"assignments":[{"member_id":"B3-M1","shoe_id":"B-40-QIU"},{"member_id":"B3-M2","shoe_id":"B-42-QIU"}]}'

post "B-10 Advance clock to 40 (B return moment)" \
  "/api/rental/clock/advance" "curl-b-clk40" '{"to":40}'

for n in 40 41 42 43 44 45; do
  post "B-11 Return B-${n}-QIU separately" \
    "/api/rental/shoes/B-${n}-QIU/return" "curl-b-ret${n}" '{"note":"B group return"}'
done

# --------------------------------------------------------------- Act 3
post "C-1 Register six 速滑 shoes C-38..C-43" \
  "/api/rental/shoes" "curl-c-add" \
  '{"shoes":[{"id":"C-38-SU","size":38,"style":"速滑"},{"id":"C-39-SU","size":39,"style":"速滑"},{"id":"C-40-SU","size":40,"style":"速滑"},{"id":"C-41-SU","size":41,"style":"速滑"},{"id":"C-42-SU","size":42,"style":"速滑"},{"id":"C-43-SU","size":43,"style":"速滑"}]}'

post "C-2 Advance clock to 50 (EARLY slot)" \
  "/api/rental/clock/advance" "curl-c-clk50" '{"to":50}'

post "C-3 Create EARLY [50,60): E2 accepts only 38" \
  "/api/rental/orders" "curl-c-early-create" \
  '{"id":"ORD-EARLY","start":50,"end":60,"members":[{"id":"E1","options":[{"size":38,"style":"速滑"},{"size":39,"style":"速滑"}]},{"id":"E2","options":[{"size":38,"style":"速滑"}]}]}'

post "C-4 Pickup EARLY: E1=C-39, E2=C-38" \
  "/api/rental/orders/ORD-EARLY/pickup" "curl-c-early-pick" \
  '{"assignments":[{"member_id":"E1","shoe_id":"C-39-SU"},{"member_id":"E2","shoe_id":"C-38-SU"}]}'

post "C-5 Create G1 [80,90) (forced C38/C40 chain)" \
  "/api/rental/orders" "curl-c-g1-create" \
  '{"id":"ORD-G1","start":80,"end":90,"members":[{"id":"G1-M1","options":[{"size":38,"style":"速滑"}]},{"id":"G1-M2","options":[{"size":38,"style":"速滑"},{"size":40,"style":"速滑"}]}]}'

post "C-6 Create G2 [80,90) (forced C39/C41 chain)" \
  "/api/rental/orders" "curl-c-g2-create" \
  '{"id":"ORD-G2","start":80,"end":90,"members":[{"id":"G2-M1","options":[{"size":39,"style":"速滑"}]},{"id":"G2-M2","options":[{"size":39,"style":"速滑"},{"size":41,"style":"速滑"}]}]}'

post "C-7 Advance to 65: EARLY overdue; C38/C39 blocked; G1+G2 -> 待调剂" \
  "/api/rental/clock/advance" "curl-c-clk65" '{"to":65}'

post "C-8 Pickup 待调剂 G1 is refused -> 409 ORDER_PENDING_ADJUSTMENT" \
  "/api/rental/orders/ORD-G1/pickup" "curl-c-g1-pick-blocked" \
  '{"assignments":[{"member_id":"G1-M1","shoe_id":"C-38-SU"},{"member_id":"G1-M2","shoe_id":"C-40-SU"}]}'

post "C-9 Advance to 66" \
  "/api/rental/clock/advance" "curl-c-clk66" '{"to":66}'

post "C-10 Partial return: C-38 comes back; C-39 still overdue" \
  "/api/rental/shoes/C-38-SU/return" "curl-c-ret38" '{"note":"部分归还"}'

post "C-11 Create newer ORD-NEW [80,90): one member accepts only size 41" \
  "/api/rental/orders" "curl-c-new-create" \
  '{"id":"ORD-NEW","start":80,"end":90,"members":[{"id":"N1","options":[{"size":41,"style":"速滑"}]}]}'

post "C-12 Advance to 67" \
  "/api/rental/clock/advance" "curl-c-clk67" '{"to":67}'

post "C-13 Return last overdue shoe C-39; EARLY fully returned; G2 restored ahead of NEW" \
  "/api/rental/shoes/C-39-SU/return" "curl-c-ret39" '{"note":"逾期归还"}'

post "C-14 Add duplicate size-41 shoe C-41-X; deferred NEW recovers" \
  "/api/rental/shoes" "curl-c-add41x" \
  '{"shoes":[{"id":"C-41-X","size":41,"style":"速滑"}]}'

post "C-15 Advance to 80 and pick up restored G1/G2 and recovered NEW" \
  "/api/rental/clock/advance" "curl-c-clk80" '{"to":80}'

post "C-16 Pickup G1 (G1-M1=C-38, G1-M2=C-40)" \
  "/api/rental/orders/ORD-G1/pickup" "curl-c-g1-pick" \
  '{"assignments":[{"member_id":"G1-M1","shoe_id":"C-38-SU"},{"member_id":"G1-M2","shoe_id":"C-40-SU"}]}'

post "C-17 Pickup G2 (G2-M1=C-39, G2-M2=C-41)" \
  "/api/rental/orders/ORD-G2/pickup" "curl-c-g2-pick" \
  '{"assignments":[{"member_id":"G2-M1","shoe_id":"C-39-SU"},{"member_id":"G2-M2","shoe_id":"C-41-SU"}]}'

post "C-18 Pickup NEW (N1=C-41-X)" \
  "/api/rental/orders/ORD-NEW/pickup" "curl-c-new-pick" \
  '{"assignments":[{"member_id":"N1","shoe_id":"C-41-X"}]}'

post "C-19 Advance to 90 and return all five C shoes (C-40 with repair)" \
  "/api/rental/clock/advance" "curl-c-clk90" '{"to":90}'

for spec in "C-38-SU:false" "C-39-SU:false" "C-40-SU:true" "C-41-SU:false" "C-41-X:false"; do
  sid="${spec%%:*}"; repair="${spec##*:}"
  if [ "$repair" = "true" ]; then
    data='{"needs_repair":true,"note":"需修理"}'
  else
    data='{"note":"归还"}'
  fi
  post "C-20 Return ${sid} (needs_repair=${repair})" \
    "/api/rental/shoes/${sid}/return" "curl-c-ret-${sid}" "$data"
done

post "C-21 Restore repaired C-40" \
  "/api/rental/shoes/C-40-SU/restore" "curl-c-rest40" '{}'

# --------------------------------------------------------------- Act 4
post "D-1 Add Z-44-HUA size 44" \
  "/api/rental/shoes" "curl-d-addz" \
  '{"shoes":[{"id":"Z-44-HUA","size":44,"style":"花样刀"}]}'

post "D-2 Create ORD-EXPIRE [100,110)" \
  "/api/rental/orders" "curl-d-expire-create" \
  '{"id":"ORD-EXPIRE","start":100,"end":110,"members":[{"id":"Z1","options":[{"size":44,"style":"花样刀"}]}]}'

post "D-3 Create ORD-CANCEL [120,130)" \
  "/api/rental/orders" "curl-d-cancel-create" \
  '{"id":"ORD-CANCEL","start":120,"end":130,"members":[{"id":"C1","options":[{"size":43,"style":"花样刀"}]}]}'

post "D-4 Cancel ORD-CANCEL before pickup" \
  "/api/rental/orders/ORD-CANCEL/cancel" "curl-d-cancel" '{"note":"团体改期"}'

post "D-5 Advance to 110: ORD-EXPIRE reaches its return moment and expires" \
  "/api/rental/clock/advance" "curl-d-clk110" '{"to":110}'

post "D-6 Pickup expired ORD-EXPIRE -> 409" \
  "/api/rental/orders/ORD-EXPIRE/pickup" "curl-d-expire-pick" \
  '{"assignments":[{"member_id":"Z1","shoe_id":"Z-44-HUA"}]}'

post "D-7 Advance to 130" \
  "/api/rental/clock/advance" "curl-d-clk130" '{"to":130}'

get "D-8 Full rental ledger: clock, counts, retention, every order and shoe" \
  "/api/rental/ledger"

cp "$WORK/resp-$(printf '%02d' "$RESP_NO").json" "$WORK/final-ledger.json" 2>/dev/null || true

printf '\n======================================================================\n'
printf '# Walkthrough finished.\n'
printf '# Key codes to inspect in the summary above:\n'
printf '#   409 IDEMPOTENCY_CONFLICT at A1-4; 422 ASSIGNMENT_NOT_ACCEPTABLE at A1-6/B-6;\n'
printf '#   409 ORDER_PENDING_ADJUSTMENT at C-8; 409 ORDER_NOT_COMMITTED at D-6.\n'
printf '# Required story outcomes:\n'
printf '#   A1-2 plan M1=A-42-HUA, M2=A-41-HUA (overlapping options resolved);\n'
printf '#   B-4 plan shows B1/B2 rearranged to B41/B44 and B45/B43 for new B3;\n'
printf '#   C-7 G1/G2 pending after overdue; C-10 G1 restored after ONE partial\n'
printf '#   return; C-13 G2 restored while newer ORD-NEW becomes pending; C-14 NEW\n'
printf '#   recovers after adding the duplicate size-41 shoe.\n'
printf '# Temporary work directory (raw JSON + server log): %s\n' "$WORK"
