#!/usr/bin/env bash
# Reproducible curl walkthrough for the ice-rink ledger.
# Starts a temporary server on an ephemeral port with a fresh SQLite database,
# runs the three required scenarios, and leaves a printed HTTP transcript.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d /tmp/ice-rink-curl-XXXXXX)"
DB="$WORK/ledger.db"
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

post() {
  local title="$1" path="$2" request_id="$3" data="$4"
  printf '\n======================================================================\n'
  printf '# %s\n' "$title"
  printf '$ curl -sS -X POST "%s%s" \\\n' "$BASE" "$path"
  printf '    -H "Content-Type: application/json" \\\n'
  printf '    -H "X-Request-Id: %s" \\\n' "$request_id"
  printf '    --data %s\n' "$data"
  curl -sS -X POST "$BASE$path" \
    -H 'Content-Type: application/json' \
    -H "X-Request-Id: $request_id" \
    --data "$data" \
    -w '\n[HTTP %{http_code}]\n'
}

get() {
  local title="$1" path="$2"
  printf '\n======================================================================\n'
  printf '# %s\n' "$title"
  printf '$ curl -sS "%s%s"\n' "$BASE" "$path"
  curl -sS "$BASE$path" -w '\n[HTTP %{http_code}]\n'
}

echo "Temporary work directory: $WORK"
echo "Server log: $LOG"

post "1. Register one cycle with four cells and operator-chosen mm intervals" \
  "/api/cycles" "curl-create-cycle" \
  '{"id":"DEMO","name":"curl walkthrough","cells":[{"id":"C1","initial_mm":100,"open_min_mm":102,"open_max_mm":118},{"id":"C2","initial_mm":100,"open_min_mm":90,"open_max_mm":110},{"id":"C3","initial_mm":100,"open_min_mm":90,"open_max_mm":110},{"id":"C4","initial_mm":100,"open_min_mm":60,"open_max_mm":80}],"edges":[["C1","C2"],["C2","C3"],["C3","C4"]]}'

post "2. P1 is ambiguous and shares C3 with P2" \
  "/api/cycles/DEMO/passes" "curl-p1" \
  '{"id":"P1","route":["C1","C2","C3"],"delta_mm":10,"possible_lengths":[0,1,2,3]}'

post "3. P2 may be empty or reach shared C3" \
  "/api/cycles/DEMO/passes" "curl-p2" \
  '{"id":"P2","route":["C3","C4"],"delta_mm":10,"possible_lengths":[0,1]}'

post "4. P3 is an exact negative change on C4" \
  "/api/cycles/DEMO/passes" "curl-p3" \
  '{"id":"P3","route":["C4"],"delta_mm":-30,"length":1}'

post "5. Before the late reading, C1 [100,110] is not inside [102,118]" \
  "/api/cycles/DEMO/sessions" "curl-open-before" \
  '{"id":"S1-BEFORE","cell_ids":["C1"]}'

post "6. Late reading at shared C3 after P1 forces P1 length 3; C1 becomes 110" \
  "/api/cycles/DEMO/readings" "curl-late" \
  '{"id":"R-LATE","cell_id":"C3","value_mm":110,"anchor_type":"pass","anchor_pass_id":"P1"}'

post "7. Open S1 on C1 and store the opening thickness basis" \
  "/api/cycles/DEMO/sessions" "curl-open-s1" \
  '{"id":"S1-C1","cell_ids":["C1"]}'

post "8. Replay the identical opening request number; returns S1" \
  "/api/cycles/DEMO/sessions" "curl-open-s1" \
  '{"id":"S1-C1","cell_ids":["C1"]}'

post "9. Same request number with changed content is rejected" \
  "/api/cycles/DEMO/sessions" "curl-open-s1" \
  '{"id":"S1-CHANGED","cell_ids":["C2"]}'

post "10. Second reading at the same C3 point after P2 resolves cumulative effects" \
  "/api/cycles/DEMO/readings" "curl-shared" \
  '{"id":"R-SHARED","cell_id":"C3","value_mm":110,"anchor":{"type":"pass","pass_id":"P2"}}'

post "11. Correction 1 replaces the late reading and makes C1 range [100,110]; S1 becomes pending" \
  "/api/cycles/DEMO/readings" "curl-correct-1" \
  '{"id":"R-CORR-1","cell_id":"C3","value_mm":100,"anchor_type":"pass","anchor_pass_id":"P1","replaces_reading_id":"R-LATE"}'

post "12. Maintenance pass that could enter occupied C1 is refused" \
  "/api/cycles/DEMO/passes" "curl-p4-blocked" \
  '{"id":"P4-BLOCKED","route":["C1","C2"],"delta_mm":5,"possible_lengths":[0,1,2]}'

post "12b. Disjoint qualified C4 is still opened normally while S1 is pending" \
  "/api/cycles/DEMO/sessions" "curl-open-c4" \
  '{"id":"S3-C4","cell_ids":["C4"]}'

post "13. Correction 2 restores C1 qualification, but S1 is still pending" \
  "/api/cycles/DEMO/readings" "curl-correct-2" \
  '{"id":"R-CORR-2","cell_id":"C3","value_mm":110,"anchor_type":"pass","anchor_pass_id":"P1","replaces_reading_id":"R-CORR-1"}'

post "14. A new C1 session is still blocked before actual clearance" \
  "/api/cycles/DEMO/sessions" "curl-open-before-clear" \
  '{"id":"S2-BEFORE-CLEAR","cell_ids":["C1"]}'

post "15. Confirm actual clearance of S1-C1" \
  "/api/sessions/S1-C1/clear" "curl-clear" \
  '{"note":"C1 cleared by duty operator"}'

post "16. After clearance, register maintenance P4" \
  "/api/cycles/DEMO/passes" "curl-p4" \
  '{"id":"P4","route":["C1","C2"],"delta_mm":5,"length":2}'

post "17. Open a new session on C1 after clearance and maintenance" \
  "/api/cycles/DEMO/sessions" "curl-open-s2" \
  '{"id":"S2-C1","cell_ids":["C1"]}'

get "18. Query S1 opening basis, pending reason and event history" \
  "/api/sessions/S1-C1"

get "19. Query current possible thickness ranges for every cell" \
  "/api/cycles/DEMO/thickness"

printf '\n======================================================================\n'
printf '# Walkthrough finished. Key HTTP codes to inspect: 422 at step 5,\n'
printf '# 201 at steps 6/7/11/12b/13/16/17, 409 at steps 9/12/14, 200 at step 15.\n'
printf '# Temporary database remains at %s until the operating system cleans /tmp.\n' "$WORK"
