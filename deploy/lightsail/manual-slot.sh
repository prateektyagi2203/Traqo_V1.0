#!/usr/bin/env bash
# Runs the slot named in paper_trades/manual_slot.request (written by traqo_api.py /api/run-missed).
# The request file is removed only after the flock is held, so the API keeps reporting "in progress".
set -euo pipefail
cd /opt/traqo
REQ=paper_trades/manual_slot.request
slot=$(tr -d '[:space:]' < "$REQ")
if ! [[ "$slot" =~ ^[0-9]{2}:[0-9]{2}$ ]]; then
  echo "[MANUAL] invalid slot request '$slot'"
  rm -f "$REQ"
  exit 1
fi
echo "[MANUAL] running slot $slot"
exec /usr/bin/flock -w 600 /tmp/traqo.lock bash -c 'rm -f "$1"; exec /opt/traqo/.venv/bin/python paper_trader.py slot "$0"' "$slot" "$REQ"
