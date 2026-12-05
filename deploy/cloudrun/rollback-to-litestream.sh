#!/bin/sh
# Move a Cloud Run service from the app-stored database (PUNCTUAL_DB_GCS_URL) back to Litestream replication.
# Usage: PROJECT=my-project REPLICA=gs://bucket/db-v6 deploy/cloudrun/rollback-to-litestream.sh
# Optional: REGION, SERVICE, ACCOUNT. Needs gcloud, jq, sqlite3, curl and application-default credentials
# (gcloud auth application-default login) with write access to the bucket. Run it when nobody clocks:
# writes made between the download and the switch are lost.
#
# Never point REPLICA at an older Litestream path (e.g. db-v5): that replica stopped at the migration, and a
# container restoring it would silently drop everything written since. The script refuses a non-empty REPLICA.
set -eu
: "${PROJECT:?set PROJECT}"
: "${REPLICA:?set REPLICA, a new empty path, e.g. gs://bucket/db-v6}"
REGION="${REGION:-europe-west1}"
SERVICE="${SERVICE:-punctual}"
export CLOUDSDK_CORE_PROJECT="$PROJECT"
[ -z "${ACCOUNT:-}" ] || export CLOUDSDK_CORE_ACCOUNT="$ACCOUNT"
ask() { printf '%s [y/N] ' "$1"; read -r a; [ "$a" = y ] || [ "$a" = Y ]; }
fail() { echo "ERROR: $*" >&2; exit 1; }

DB_URL="$(gcloud run services describe "$SERVICE" --region "$REGION" --format=json |
  jq -r '.spec.template.spec.containers[0].env[]? | select(.name == "PUNCTUAL_DB_GCS_URL") | .value')"
[ -n "$DB_URL" ] || fail "service $SERVICE has no PUNCTUAL_DB_GCS_URL: nothing to roll back"
if gcloud storage ls "$REPLICA/**" >/dev/null 2>&1; then fail "$REPLICA is not empty: pick a new path"; fi

W="$(mktemp -d)"
trap 'rm -rf "$W"' EXIT

# Seed with the Litestream release the image runs, so the container can read what we write.
VER="$(sed -n 's/^ARG LITESTREAM_VERSION=//p' Dockerfile)"
SHA="$(sed -n 's/^ARG LITESTREAM_SHA256=//p' Dockerfile)"
[ -n "$VER" ] && [ -n "$SHA" ] || fail "run from the repo root (Litestream version is read from Dockerfile)"
curl -fsSL -o "$W/ls.tgz" "https://github.com/benbjohnson/litestream/releases/download/v$VER/litestream-$VER-linux-x86_64.tar.gz"
echo "$SHA  $W/ls.tgz" | sha256sum -c - >/dev/null || fail "Litestream download does not match the Dockerfile digest"
tar -C "$W" -xzf "$W/ls.tgz" litestream
LS="$W/litestream"

echo "Service $SERVICE stores its database at $DB_URL; Litestream replica will be $REPLICA."
ask "Download it now and seed the replica? Do this only when nobody clocks." || exit 0
mkdir "$W/db"
gcloud storage cp -q "$DB_URL" "$W/db/punctual.db"
[ "$(sqlite3 "$W/db/punctual.db" 'PRAGMA integrity_check;')" = ok ] || fail "downloaded database fails its integrity check"
[ "$(sqlite3 "$W/db/punctual.db" 'SELECT COUNT(*) FROM employees;')" -gt 0 ] || fail "downloaded database has no employees"
# Litestream's own bookkeeping tables change whenever it opens the file: compare the app's data only.
dump() { sqlite3 "$1" .dump | grep -v '_litestream_' | sha256sum; }
dump "$W/db/punctual.db" > "$W/want"

printf 'dbs:\n  - path: %s\n    replica:\n      url: %s\n' "$W/db/punctual.db" "$REPLICA" > "$W/ls.yml"
"$LS" replicate -config "$W/ls.yml" -exec "sleep 10"

"$LS" restore -o "$W/check.db" "$REPLICA"
dump "$W/check.db" > "$W/got"
cmp -s "$W/want" "$W/got" || fail "the replica does not restore to the same data; service left unchanged"
echo "Replica verified: it restores to exactly the stored database."

ask "Switch $SERVICE to Litestream (always-on CPU, as before)?" || exit 0
gcloud run services update "$SERVICE" --region "$REGION" --no-cpu-throttling \
  --remove-env-vars PUNCTUAL_DB_GCS_URL --update-env-vars "LITESTREAM_REPLICA_URL=$REPLICA"
echo "Done. Check the site, clock once, then: LITESTREAM_REPLICA_URL=$REPLICA deploy/cloudrun/verify-backup.sh"
echo "$DB_URL is no longer written; keep it until the replica is confirmed."
