import sqlite3

import pytest

from punctual import dbsync
from punctual.settings import settings

PW = "Correct-Horse-9-battery"


class FakeStore:
    """In-memory object store with GCS generation semantics."""

    def __init__(self, fail_uploads: int = 0) -> None:
        self.objects: dict[str, tuple[bytes, int]] = {}
        self.next_gen = 100
        self.fail_uploads = fail_uploads
        self.uploads = 0

    def download(self, name):
        return self.objects.get(name)

    def upload(self, name, data, if_generation):
        if self.fail_uploads:
            self.fail_uploads -= 1
            raise OSError("network down")
        current = self.objects.get(name, (b"", 0))[1]
        if current != if_generation:
            raise dbsync.Conflict(name)
        self.next_gen += 1
        self.objects[name] = (data, self.next_gen)
        self.uploads += 1
        return self.next_gen

    def copy(self, name, generation, dst):
        data, gen = self.objects[name]
        assert gen == generation
        self.objects[dst] = (data, 1)


@pytest.fixture()
def synced(client, monkeypatch):
    """The client's database, stored in a fake bucket and restored from it, as on Cloud Run."""
    store = FakeStore()
    with open(settings.db_path, "rb") as f:
        store.objects["db/punctual.db"] = (f.read(), 1)
    sync = dbsync.DbSync(store, "db/punctual.db", settings.db_path, retries=2)
    sync.restore()
    monkeypatch.setattr(dbsync, "active", sync)
    monkeypatch.setattr(dbsync.time, "sleep", lambda _: None)
    kills: list[int] = []
    monkeypatch.setattr(dbsync.os, "kill", lambda _pid, sig: kills.append(sig))
    return client, store, sync, kills


def stored_names(store, tmp_path) -> list[str]:
    path = tmp_path / "check.db"
    path.write_bytes(store.objects["db/punctual.db"][0])
    with sqlite3.connect(path) as conn:
        return [r[0] for r in conn.execute("SELECT name FROM sites ORDER BY id")]


def admin(client):
    assert (
        client.post(
            "/auth/login", json={"email": "boss@example.com", "password": PW}
        ).status_code
        == 200
    )


def add_site(client, name):
    return client.post(
        "/api/sites", json={"name": name, "lat": 44.4, "lon": 26.1, "radius_m": 100}
    )


def test_restore_refuses_a_missing_database(tmp_path):
    sync = dbsync.DbSync(FakeStore(), "db/punctual.db", str(tmp_path / "x.db"))
    with pytest.raises(RuntimeError, match="no database"):
        sync.restore()
    assert not (tmp_path / "x.db").exists()


def test_every_write_is_stored_before_the_answer_and_reads_are_not(synced, tmp_path):
    client, store, sync, _ = synced
    admin(client)  # login writes a session
    before = store.uploads
    assert add_site(client, "Main").status_code == 201
    assert store.uploads == before + 1
    assert stored_names(store, tmp_path) == ["Main"]
    client.get("/api/sites")
    assert store.uploads == before + 1
    assert store.objects["db/punctual.db"][1] == sync.generation


def test_hourly_snapshot_once_per_hour(synced):
    client, store, sync, _ = synced
    admin(client)
    add_site(client, "A")
    snaps = [n for n in store.objects if n.startswith("db/snapshots/")]
    assert len(snaps) == 1
    sync.snapshot_hour = "2000-01-01T00"  # a new hour started
    add_site(client, "B")
    assert (
        len([n for n in store.objects if n.startswith("db/snapshots/")]) == 1
    )  # same hour, same name, newer copy
    assert sync.snapshot_hour != "2000-01-01T00"


def test_failed_upload_is_retried_then_reported(synced, tmp_path):
    client, store, _, _ = synced
    admin(client)
    store.fail_uploads = 1  # one blip: retried, the write succeeds
    assert add_site(client, "A").status_code == 201
    store.fail_uploads = 2  # down for both attempts: the user is told it failed
    r = add_site(client, "B")
    assert r.status_code == 503 and "try again" in r.json()["detail"]
    assert add_site(client, "C").status_code == 201  # the next write carries B up too
    assert stored_names(store, tmp_path) == ["A", "B", "C"]


def test_another_writer_fences_this_instance(synced):
    client, store, sync, kills = synced
    admin(client)
    data, gen = store.objects["db/punctual.db"]
    store.objects["db/punctual.db"] = (
        data,
        gen + 50,
    )  # a newer revision wrote meanwhile
    assert add_site(client, "Late").status_code == 503
    assert sync.fenced and kills
    assert add_site(client, "Later").status_code == 503
    assert store.objects["db/punctual.db"] == (data, gen + 50)  # never overwritten


def test_start_rejects_a_bad_url():
    with pytest.raises(ValueError):
        dbsync.start("s3://bucket/db", "x.db")
