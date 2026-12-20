#!/usr/bin/env bash
# Proves backup.sh -> restore.sh round-trips a real database (CI runs this; run it yourself after changing the schema).
#   ADMIN_URL=postgresql://postgres:postgres@localhost:5432 scripts/check_backup.sh
set -euo pipefail
cd "$(dirname "$0")/.."
admin="${ADMIN_URL:?set ADMIN_URL=postgresql://user:password@host:port (no database name)}"
for db in cafepos_bk_src cafepos_bk_dst; do
  psql -q "$admin/postgres" -c "DROP DATABASE IF EXISTS $db" -c "CREATE DATABASE $db"
done
# importing the app creates the schema and the first accounts
(cd backend && DATABASE_URL="$admin/cafepos_bk_src" OWNER_PASSWORD=check-owner-pw STAFF_PASSWORD=check-staff-pw python -c "import app")
psql -q "$admin/cafepos_bk_src" -c "INSERT INTO categories(name) VALUES ('Backup check')"

tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
DATABASE_URL="$admin/cafepos_bk_src" scripts/backup.sh "$tmp" > /dev/null
DATABASE_URL="$admin/cafepos_bk_dst" scripts/restore.sh "$tmp"/cafepos-*.dump --yes > /dev/null

count() { psql -At "$admin/$1" -c "$2"; }
[[ "$(count cafepos_bk_dst "SELECT count(*) FROM categories WHERE name='Backup check'")" == 1 ]]
[[ "$(count cafepos_bk_dst "SELECT count(*) FROM users")" == "$(count cafepos_bk_src "SELECT count(*) FROM users")" ]]
echo "backup/restore round trip OK"
