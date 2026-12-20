#!/usr/bin/env bash
# Browser tests: a fresh database, the real backend, and Chrome clicking through the whole app
# (customer → waiter → kitchen → cashier split payment → receipts → day close → owner screens → phone layouts).
#
#   pip install -r e2e/requirements.txt && playwright install chromium     (once)
#   ADMIN_URL=postgresql://postgres:postgres@localhost:5432 e2e/run.sh
#   CHROME=/usr/bin/google-chrome e2e/run.sh                               (use an installed Chrome instead)
#
# Screenshots land in e2e/shots/ — worth a look after UI changes. Uses ADMIN_URL to (re)create the cafepos_e2e database.
set -euo pipefail
cd "$(dirname "$0")"
admin="${ADMIN_URL:?set ADMIN_URL=postgresql://user:password@host:port (no database name)}"
port="${E2E_PORT:-5055}"

psql -q "$admin/postgres" -c "DROP DATABASE IF EXISTS cafepos_e2e WITH (FORCE)" -c "CREATE DATABASE cafepos_e2e"
E2E_DATABASE_URL="$admin/cafepos_e2e" E2E_PORT="$port" python server.py > server.log 2>&1 &
server=$!
trap 'kill "$server" 2>/dev/null || true' EXIT

for _ in $(seq 1 40); do curl -fs "localhost:$port/api/health" > /dev/null && break; sleep 0.5; done
curl -fs "localhost:$port/api/health" > /dev/null || { echo "server did not start:"; cat server.log; exit 1; }

export E2E_BASE="http://localhost:$port"
python e2e.py
python layout.py
