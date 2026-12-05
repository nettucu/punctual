# Deploy

Punctual is one container holding the app and its SQLite database. On Cloud Run the app stores the database in a GCS object itself; elsewhere [Litestream](https://litestream.io) replicates it continuously. Pick a path.

| Path | Use when |
|------|----------|
| [A. Docker Compose](#a-docker-compose-any-vps) | You have a VPS or any Docker host. |
| [B. Google Cloud Run](#b-google-cloud-run) | You want a managed, scale-to-zero deploy on GCP. |
| [C. Other container platforms](#c-other-platforms) | Fly.io, Railway, Kubernetes, ... |

Constraints that apply everywhere:
- **One instance only.** SQLite has a single writer.
- **HTTPS is required.** Browsers expose GPS only on secure origins. Compose handles it with Caddy.
- Set `PUNCTUAL_PUBLIC_URL` so printed QR codes point at the real address.
- Set `PUNCTUAL_TIMEZONE` (IANA name, default `UTC`). All displayed and typed times use it.
- Set `PUNCTUAL_LOCALE` (`en` default, or `ro`) for the interface and message language.
- Remove `PUNCTUAL_BOOTSTRAP_ADMIN_PASSWORD` after the first login and change that password.

## A. Docker Compose (any VPS)

```bash
cp .env.example .env        # fill in domain, admin email/password, public URL, timezone
docker compose -f deploy/docker-compose.yml --env-file .env up -d --build
```

Point your domain's DNS at the host first; Caddy obtains the certificate on its own. Data lives in the `data` volume.

**Backups.** Set `LITESTREAM_REPLICA_URL` in `.env`; on boot a fresh container restores the DB from the replica, then replicates with a 1 s sync. Without it the entrypoint prints a warning and runs **without backups**. Credentials depend on the target:

- **S3, MinIO, Backblaze B2:** `s3://bucket/punctual` plus `LITESTREAM_ACCESS_KEY_ID` and `LITESTREAM_SECRET_ACCESS_KEY` (these two are for S3-compatible storage only).
- **Google Cloud Storage:** `gs://bucket/db-v5` plus a service-account key file with access to that bucket. Save it as `gcs-key.json` next to `docker-compose.yml`, uncomment the `gcs.json` volume line in the compose file and set `GOOGLE_APPLICATION_CREDENTIALS=/run/secrets/gcs.json` in `.env`. (On Cloud Run no key is needed, see B.)
- **Local drill:** `file:///replica` with a volume mounted at `/replica`.

## B. Google Cloud Run

```bash
PROJECT=my-project ADMIN_EMAIL=you@example.com TIMEZONE=Europe/Bucharest UI_LOCALE=ro deploy/cloudrun/deploy.sh
```

Optional: `UI_LOCALE` (`en` default, or `ro`), `REGION` (default `europe-west1`), `SERVICE`, `BUCKET`, `ACCOUNT` (default: your active gcloud account).

The script creates a private versioned GCS bucket with cleanup rules (`lifecycle.json`), an empty database at `gs://<bucket>/db/punctual.db`, a least-privilege service account limited to that bucket, a Secret Manager secret for the first-admin password, and deploys with `--max-instances=1` and CPU only during requests. It prompts for the admin password only the first time, when the secret does not exist yet.

**How the database is kept** (`PUNCTUAL_DB_GCS_URL`, see `src/punctual/dbsync.py`). On start the app downloads the database and refuses to start if it is missing. After every committed write it uploads the whole file before answering; if the upload fails the user gets "try again" and the write goes up with the next one. Each upload is conditional on the object generation the instance last saw, so an overlapping instance (during a deploy) cannot overwrite newer data: its write fails and it shuts down. The first write of each hour also copies the database to `db/snapshots/<UTC hour>.db`. Old versions are deleted after 30 days, snapshots after 90. Nothing runs between requests, so the service costs CPU only while it answers.

**Updates.** Re-run with just `PROJECT=my-project deploy/cloudrun/deploy.sh`. When the service exists the script shows its revision and env var names, downloads the stored database to check it (if `sqlite3` is installed), then asks before deploying. It deploys the code only: env vars, secrets and data stay as they are. It offers to remove the bootstrap password if it is still attached.

**Moving a Litestream deploy to this.** Restore the replica (`LITESTREAM_REPLICA_URL=gs://<bucket>/db-v5 deploy/cloudrun/verify-backup.sh`), upload it with `gcloud storage cp --if-generation-match=0 <restored.db> gs://<bucket>/db/punctual.db`, apply `lifecycle.json`, then `gcloud run services update <service> --cpu-throttling --remove-env-vars LITESTREAM_REPLICA_URL --update-env-vars PUNCTUAL_DB_GCS_URL=gs://<bucket>/db/punctual.db` after deploying the new code. Writes made between the restore and the switch are lost: do it when nobody clocks.

**Going back to Litestream.** `PROJECT=my-project REPLICA=gs://<bucket>/db-v6 deploy/cloudrun/rollback-to-litestream.sh` downloads the stored database, seeds a new Litestream replica with the release the image runs, checks that the replica restores to the same data, then switches the service (always-on CPU, `LITESTREAM_REPLICA_URL`). `REPLICA` must be a new empty path: an older replica such as `db-v5` stopped at the migration and would silently drop everything written since, so the script refuses it. Do it when nobody clocks.

It changes nothing in your global gcloud configuration.

## C. Other platforms

Build the root `Dockerfile`, mount a persistent volume at `/data`, run a single instance, and pass the variables from `.env.example`. The container listens on `$PORT` (default 8080); `/healthz` is the health endpoint.

## Backup drill

`deploy/cloudrun/verify-backup.sh` fetches the stored database (`DB_URL=gs://<bucket>/db/punctual.db`, needs `gcloud`) or restores a Litestream replica (`LITESTREAM_REPLICA_URL=...`, needs `litestream`) into a temp file and prints the integrity check and row counts (needs `sqlite3`). Run it regularly.

Local drill without cloud: run the image with `-e LITESTREAM_REPLICA_URL=file:///replica -v somedir:/replica`, write data, kill the container, start a new one, and confirm the data is back. Measured locally: a graceful stop (SIGTERM) loses nothing; a hard kill loses at most the last ~1 s of writes.
