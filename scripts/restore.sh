#!/usr/bin/env bash
# Restore a backup made by backup.sh. THIS REPLACES everything in the target database.
#   scripts/restore.sh backups/cafepos-20261220-030000.dump [--yes]
# Target: DATABASE_URL (environment or .env), otherwise the Docker "db" container.
# Stop the app first (Docker: docker compose stop app), start it again afterwards.
set -euo pipefail
cd "$(dirname "$0")/.."
file="${1:?usage: scripts/restore.sh BACKUP_FILE [--yes]}"
[[ -f "$file" ]] || { echo "No such file: $file" >&2; exit 1; }

url="${DATABASE_URL:-}"
if [[ -z "$url" && -f .env ]]; then url="$(sed -n 's/^DATABASE_URL=//p' .env | head -1 | tr -d "\"'")"; fi

if [[ "${2:-}" != "--yes" ]]; then
  read -r -p "This replaces ALL data in the target database. Type RESTORE to continue: " answer
  [[ "$answer" == "RESTORE" ]] || { echo "Cancelled."; exit 1; }
fi

if [[ -n "$url" ]]; then
  pg_restore --clean --if-exists --no-owner --no-privileges --single-transaction --dbname "$url" "$file"
else
  docker compose exec -T db sh -c 'pg_restore --clean --if-exists --no-owner --no-privileges --single-transaction -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < "$file"
fi
echo "Restored $file"
