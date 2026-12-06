#!/usr/bin/env bash
# Start the independent simulated payment end (own persistent SQLite).
# The center's ticket-refund ledger calls this process for payment
# verification and original-route refunds.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PAYMENT_HOST="${PAYMENT_HOST:-127.0.0.1}"
export PAYMENT_PORT="${PAYMENT_PORT:-8090}"
export PAYMENT_DB="${PAYMENT_DB:-$ROOT/data/payment.db}"

mkdir -p "$(dirname "$PAYMENT_DB")"
exec python3 -I "$ROOT/payment.py" \
  --host "$PAYMENT_HOST" \
  --port "$PAYMENT_PORT" \
  --db "$PAYMENT_DB"
