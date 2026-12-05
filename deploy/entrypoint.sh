#!/bin/sh
# Run the app. With PUNCTUAL_DB_GCS_URL the app itself restores and stores the DB (Cloud Run, see punctual.dbsync);
# with LITESTREAM_REPLICA_URL it runs under Litestream replication, restoring a fresh container first.
set -eu
APP="uvicorn punctual.main:app --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers --forwarded-allow-ips=*"
if [ -n "${PUNCTUAL_DB_GCS_URL:-}" ]; then
  exec $APP
fi
if [ -n "${LITESTREAM_REPLICA_URL:-}" ]; then
  litestream restore -config /etc/litestream.yml -if-db-not-exists -if-replica-exists "$PUNCTUAL_DB_PATH"
  exec litestream replicate -config /etc/litestream.yml -exec "$APP"
fi
echo "WARNING: neither PUNCTUAL_DB_GCS_URL nor LITESTREAM_REPLICA_URL set, running WITHOUT backups" >&2
exec $APP
