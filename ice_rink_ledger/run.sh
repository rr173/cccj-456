#!/usr/bin/env bash
# Start the ice-rink ledger HTTP backend with the standard library only.
# The ticket-refund ledger additionally talks to the independent payment
# simulator (start it with ./run_payment.sh, or point PAYMENT_URL at a
# togglable proxy in examples/refund_demo.py).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export HOST="${HOST:-127.0.0.1}"
export PORT="${PORT:-8080}"
export ICE_LEDGER_DB="${ICE_LEDGER_DB:-$ROOT/data/ledger.db}"
export PAYMENT_URL="${PAYMENT_URL:-http://127.0.0.1:8090}"

mkdir -p "$(dirname "$ICE_LEDGER_DB")"
exec python3 -I "$ROOT/server.py" \
  --host "$HOST" \
  --port "$PORT" \
  --db "$ICE_LEDGER_DB" \
  --payment-url "$PAYMENT_URL" \
  "$@"
