#!/usr/bin/env bash
# Back up the database to backups/cafepos-YYYYmmdd-HHMMSS.dump (keeps the newest 30).
#   scripts/backup.sh [folder]
# Uses DATABASE_URL (environment or .env) if set — needs pg_dump 16+ on this machine.
# Otherwise assumes the Docker install and dumps from the "db" container.
set -euo pipefail
cd "$(dirname "$0")/.."
dir="${1:-backups}"; mkdir -p "$dir"
out="$dir/cafepos-$(date +%Y%m%d-%H%M%S).dump"
trap 'rm -f "$out"' ERR

url="${DATABASE_URL:-}"
if [[ -z "$url" && -f .env ]]; then url="$(sed -n 's/^DATABASE_URL=//p' .env | head -1 | tr -d "\"'")"; fi

if [[ -n "$url" ]]; then
  pg_dump --format=custom --no-owner --no-privileges "$url" > "$out"
else
  docker compose exec -T db sh -c 'pg_dump --format=custom --no-owner --no-privileges -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$out"
fi
[[ -s "$out" ]] || { echo "backup came out empty" >&2; exit 1; }

ls -1t "$dir"/cafepos-*.dump | tail -n +31 | xargs -r rm --
echo "$out"
