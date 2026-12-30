#!/usr/bin/env bash
# Pull a full JSON backup from a running Vigil Capital and keep a rolling
# history. Restore one through the app (⚙ Settings → Restore) or
# POST /api/restore.
#
# Usage: scripts/backup.sh            (settings from the environment)
#   VIGIL_URL               app base URL           (default http://127.0.0.1:8765)
#   VIGIL_PASSWORD_FILE     file holding your Vigil password (chmod 600)
#   VIGIL_BACKUP_DIR        where to keep backups  (default ~/backups/vigil-capital/daily)
#   VIGIL_BACKUP_KEEP_DAYS  days of history        (default 30)
#
# Exits non-zero (and keeps nothing) if the download fails, or the file isn't a
# complete backup or has no holdings, so a bad run never replaces a good one.
set -euo pipefail

url="${VIGIL_URL:-http://127.0.0.1:8765}"
dest="${VIGIL_BACKUP_DIR:-$HOME/backups/vigil-capital/daily}"
keep="${VIGIL_BACKUP_KEEP_DAYS:-30}"

umask 077  # backups hold financial data and the webhook URL
mkdir -p "$dest"
stamp="$(date -u +%Y-%m-%dT%H%M%SZ)"
tmp="$dest/.partial-$stamp.json"
out="$dest/vigil-backup-$stamp.json"
jar="$(mktemp)"
trap 'rm -f "$tmp" "$jar"' EXIT

if [ -z "${VIGIL_PASSWORD_FILE:-}" ]; then
  echo "set VIGIL_PASSWORD_FILE to a file holding your Vigil password" >&2; exit 1
fi
# The password goes through stdin, so it never shows in the process list.
printf %s "$(cat "$VIGIL_PASSWORD_FILE")" |
  curl -fsS --max-time 30 -c "$jar" --data-urlencode password@- "$url/login" -o /dev/null
curl -fsS --max-time 60 -b "$jar" "$url/api/backup" -o "$tmp"

python3 - "$tmp" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
tables = data.get("tables") or {}
required = {"holdings", "purchases", "sales", "dividends", "settings", "snapshots", "cash_accounts", "cash_interest", "splits"}
missing = required - set(tables)
if missing:
    sys.exit(f"backup is missing tables: {sorted(missing)}")
if not tables["holdings"]:
    sys.exit("backup has no holdings, so it isn't kept: in time it would replace the good ones")
print("rows:", {name: len(rows) for name, rows in sorted(tables.items())})
PY

mv "$tmp" "$out"
ln -sfn "$(basename "$out")" "$dest/latest.json"
find "$dest" -maxdepth 1 -name 'vigil-backup-*.json' -mtime +"$keep" -delete
echo "$(date -u +%FT%TZ) saved $out"
