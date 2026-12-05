"""Keep the SQLite file in a Google Cloud Storage object: download it on startup, upload it after every committed write.

On Cloud Run this replaces continuous replication, so the container needs CPU only while it serves a request. A write
is answered only after its upload succeeded, so a confirmed write is never lost when the instance stops.

Each upload is conditional on the object generation this process last read or wrote. A second instance (two revisions
overlapping during a deploy) therefore can never overwrite newer data: its upload fails, its writes are refused from
then on, and the process stops so the next instance starts from the stored copy.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import signal
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from typing import Protocol

logger: logging.Logger = logging.getLogger(__name__)


class SyncError(Exception):
    """A committed write could not be stored; the request must report failure."""


class Conflict(Exception):
    """The object changed since this process last saw it (another instance wrote it)."""


class Store(Protocol):
    """The object store operations the sync needs."""

    def download(self, name: str) -> tuple[bytes, int] | None:
        """The object's bytes and generation, or None if it does not exist."""
        ...

    def upload(self, name: str, data: bytes, if_generation: int) -> int:
        """Write the object only if its generation is `if_generation`; return the new generation.

        Raises:
            Conflict: The object's generation is different.
        """
        ...

    def copy(self, name: str, generation: int, dst: str) -> None:
        """Copy one generation of an object to `dst`."""
        ...


class GcsStore:
    """Google Cloud Storage JSON API over the standard library, authenticated by the instance's service account."""

    API: str = "https://storage.googleapis.com"
    TOKEN_URL: str = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"

    def __init__(self, bucket: str) -> None:
        self.bucket: str = bucket
        self._token: str = ""
        self._token_until: float = 0.0

    def _auth(self) -> str:
        if time.monotonic() >= self._token_until:
            req = urllib.request.Request(
                self.TOKEN_URL, headers={"Metadata-Flavor": "Google"}
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                tok: dict = json.load(r)
            self._token = tok["access_token"]
            self._token_until = time.monotonic() + tok["expires_in"] - 60
        return self._token

    def _call(
        self,
        method: str,
        url: str,
        data: bytes | None = None,
        ctype: str = "application/octet-stream",
    ) -> urllib.request.Request:
        return urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {self._auth()}", "Content-Type": ctype},
        )

    def _obj(self, name: str) -> str:
        return f"{self.API}/storage/v1/b/{self.bucket}/o/{urllib.parse.quote(name, safe='')}"

    def download(self, name: str) -> tuple[bytes, int] | None:
        try:
            with urllib.request.urlopen(
                self._call("GET", self._obj(name) + "?alt=media"), timeout=30
            ) as r:
                return r.read(), int(r.headers["x-goog-generation"])
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

    def upload(self, name: str, data: bytes, if_generation: int) -> int:
        q: str = urllib.parse.urlencode(
            {"uploadType": "media", "name": name, "ifGenerationMatch": if_generation}
        )
        url: str = f"{self.API}/upload/storage/v1/b/{self.bucket}/o?{q}"
        try:
            with urllib.request.urlopen(self._call("POST", url, data), timeout=30) as r:
                return int(json.load(r)["generation"])
        except urllib.error.HTTPError as e:
            if e.code == 412:
                raise Conflict(name) from e
            raise

    def copy(self, name: str, generation: int, dst: str) -> None:
        url: str = (
            f"{self._obj(name)}/copyTo/b/{self.bucket}/o/{urllib.parse.quote(dst, safe='')}"
            f"?sourceGeneration={generation}"
        )
        with urllib.request.urlopen(
            self._call("POST", url, b"{}", "application/json"), timeout=30
        ):
            pass


class DbSync:
    """The link between the local SQLite file and its stored object.

    Args:
        store: Object store.
        name: Object name of the database, e.g. `db/punctual.db`.
        db_path: Local SQLite file.
        retries: Upload attempts before a write is reported as failed.
    """

    def __init__(self, store: Store, name: str, db_path: str, retries: int = 3) -> None:
        self.store: Store = store
        self.name: str = name
        self.db_path: str = db_path
        self.retries: int = retries
        self.generation: int | None = None
        self.fenced: bool = False
        self.snapshot_hour: str | None = None
        self._lock: threading.Lock = threading.Lock()

    def restore(self) -> None:
        """Replace the local file with the stored database.

        Raises:
            RuntimeError: No stored database: refusing to start empty, which would hide a wrong bucket or path.
        """
        got = self.store.download(self.name)
        if got is None:
            raise RuntimeError(
                f"no database at {self.name}: upload one first (see deploy/README.md)"
            )
        data, self.generation = got
        for suffix in ("-wal", "-shm"):
            if os.path.exists(self.db_path + suffix):
                os.remove(self.db_path + suffix)
        tmp: str = self.db_path + ".restore"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, self.db_path)
        logger.warning(
            f"database restored from {self.name} generation {self.generation} ({len(data)} bytes)"
        )

    def _snapshot(self) -> bytes:
        """A consistent copy of the local database, checked before it leaves the instance."""
        with tempfile.TemporaryDirectory() as d:
            out: str = os.path.join(d, "snap.db")
            src = sqlite3.connect(self.db_path)
            dst = sqlite3.connect(out)
            try:
                src.backup(dst)
                ok: str = dst.execute("PRAGMA quick_check").fetchone()[0]
            finally:
                src.close()
                dst.close()
            if ok != "ok":
                raise SyncError(f"snapshot failed its check: {ok}")
            with open(out, "rb") as f:
                return f.read()

    def push(self) -> None:
        """Upload the local database after a committed write, then take the hourly snapshot if it is due.

        Raises:
            SyncError: The upload failed (the write stays local and goes up with the next one), or another
                instance wrote the object (this one stops accepting writes and shuts down).
        """
        with self._lock:
            if self.fenced:
                raise SyncError("another instance owns the database")
            data: bytes = self._snapshot()
            for attempt in range(1, self.retries + 1):
                try:
                    self.generation = self.store.upload(
                        self.name, data, self.generation or 0
                    )
                    break
                except Conflict as e:
                    self.fenced = True
                    logger.critical(
                        "stored database changed under this instance; shutting down"
                    )
                    os.kill(os.getpid(), signal.SIGTERM)
                    raise SyncError("another instance owns the database") from e
                except Exception as e:
                    logger.warning(f"upload attempt {attempt} failed: {e}")
                    if attempt == self.retries:
                        raise SyncError("upload failed") from e
                    time.sleep(0.3 * attempt)
            self._hourly()

    def _hourly(self) -> None:
        hour: str = datetime.now(UTC).strftime("%Y-%m-%dT%H")
        if hour == self.snapshot_hour or self.generation is None:
            return
        dst: str = posixpath.join(
            posixpath.dirname(self.name), "snapshots", f"{hour}.db"
        )
        try:
            self.store.copy(self.name, self.generation, dst)
            self.snapshot_hour = hour
        except Exception as e:  # noqa: BLE001 - the write is stored; a missed snapshot is retried on the next write
            logger.warning(f"hourly snapshot {dst} failed: {e}")


active: DbSync | None = None


def start(url: str, db_path: str) -> None:
    """Restore the database from `url` (gs://bucket/object) and upload every later write there.

    Args:
        url: Location of the stored database.
        db_path: Local SQLite file.
    """
    global active
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "gs" or not parsed.netloc or not parsed.path.strip("/"):
        raise ValueError(f"expected gs://bucket/object, got {url!r}")
    sync = DbSync(GcsStore(parsed.netloc), parsed.path.lstrip("/"), db_path)
    sync.restore()
    active = sync
