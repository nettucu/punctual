#!/bin/sh
# Backup drill: fetch the stored database into a temp file and check it against expectations.
# Usage: DB_URL=gs://bucket/db/punctual.db deploy/cloudrun/verify-backup.sh      (app-stored DB, needs gcloud)
#        LITESTREAM_REPLICA_URL=gs://bucket/db-v5 deploy/cloudrun/verify-backup.sh (Litestream replica)
set -eu
OUT="$(mktemp -d)/restored.db"
if [ -n "${DB_URL:-}" ]; then
  gcloud storage cp -q "$DB_URL" "$OUT"
else
  : "${LITESTREAM_REPLICA_URL:?set DB_URL or LITESTREAM_REPLICA_URL}"
  litestream restore -o "$OUT" "$LITESTREAM_REPLICA_URL"
fi
echo "integrity: $(sqlite3 "$OUT" 'PRAGMA integrity_check;')"
for t in employees sites punches punch_voids; do
  echo "$t: $(sqlite3 "$OUT" "SELECT COUNT(*) FROM $t;")"
done
echo "latest punch: $(sqlite3 "$OUT" 'SELECT MAX(ts_utc) FROM punches;')"
echo "restored copy at $OUT"
