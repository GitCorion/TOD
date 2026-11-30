import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from catalogo import scheduler
from catalogo.admin import JOB_HANDLERS
from catalogo.db import init_db
from catalogo.dead import clean_dead

MIGRATIONS = Path(__file__).resolve().parents[1] / "catalogo" / "migrations"


def _stamp(hours_ago):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def seed(tmp_path, *, health="dead", checked=72, state="removed", seed_state="done"):
    db = tmp_path / "catalogo.db"
    init_db(db, MIGRATIONS)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO media_items(key, media_id, kind, tmdb, title, year, status, active_file_id) "
        "VALUES(?,?,?,?,?,?,?,?)",
        ("movie:tmdb:1", "movie:tmdb:1", "movie", 1, "Muerta", 2020, "COLD", 1),
    )
    conn.execute(
        "INSERT INTO releases(asset_id, tracker, title, size_bytes, health, "
        "health_checked_at, source, privacy, info_hash) VALUES(?,?,?,?,?,?,?,?,?)",
        (1, "Tracker", "Muerta 1080p", 1000, health, _stamp(checked),
         "prowlarr", "private", "hash1"),
    )
    conn.execute(
        "INSERT INTO torrents(info_hash, release_id, tracker, state, category, "
        "progress, qbit_state) VALUES(?,?,?,?,?,?,?)",
        ("hash1", 1, "Tracker", state, "ondemand", 1, "stalledUP"),
    )
    conn.execute(
        "INSERT INTO torrent_files(id, asset_id, release_id, torrent_id, file_index, "
        "rel_path, size_bytes, state, storage_location, local_path) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (1, 1, None, 1, 0, "Muerta.mkv", 1000, "evicted", "LOCAL_DISK", None),
    )
    conn.execute(
        "INSERT INTO seed_commitments(asset_id, release_id, info_hash, tracker, "
        "size_bytes, state) VALUES(?,?,?,?,?,?)",
        (1, 1, "hash1", "Tracker", 1000, seed_state),
    )
    conn.commit()
    conn.close()
    return db


class FakeRead:
    def __init__(self, torrents=None, fail=False):
        self.torrents_data = torrents or []
        self.fail = fail

    def torrents(self, category=None):
        if self.fail:
            raise RuntimeError("qbit caído")
        return list(self.torrents_data)


class FakeWrite:
    def __init__(self, fail=False):
        self.deleted = []
        self.fail = fail

    def delete(self, info_hash, *, delete_files=False):
        if self.fail:
            raise RuntimeError("no se pudo borrar")
        self.deleted.append((info_hash, delete_files))


def test_dry_run_does_not_touch_anything(tmp_path):
    db = seed(tmp_path)
    write = FakeWrite()
    report = clean_dead(str(db), FakeRead(), write, dry_run=True)
    assert report["checked"] == 1
    assert len(report["deleted"]) == 1
    assert write.deleted == []
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM releases").fetchone()[0] == 1
    conn.close()


def test_deletes_confirmed_dead_and_cleans_database(tmp_path):
    db = seed(tmp_path)
    write = FakeWrite()
    report = clean_dead(
        str(db), FakeRead([{"hash": "hash1", "state": "error", "progress": 0}]),
        write, dry_run=False,
    )
    assert write.deleted == [("hash1", True)]
    assert len(report["deleted"]) == 1
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM releases").fetchone()[0] == 0
    assert conn.execute("SELECT state FROM torrents").fetchone()[0] == "removed"
    assert conn.execute("SELECT state, local_path FROM torrent_files").fetchone() == ("evicted", None)
    # El fichero local ajeno al release muerto se conserva.
    assert conn.execute("SELECT active_file_id FROM media_items").fetchone()[0] == 1
    # Un compromiso ya cerrado no se reescribe.
    assert conn.execute("SELECT state, reason FROM seed_commitments").fetchone() == (
        "done", None,
    )
    conn.close()


def test_recent_or_unconfirmed_release_is_skipped(tmp_path):
    db = seed(tmp_path, checked=1)
    report = clean_dead(str(db), FakeRead(), FakeWrite(), dry_run=False)
    assert report["checked"] == 0
    assert report["deleted"] == []
    db2 = seed(tmp_path / "sin-fecha", health="unknown")
    report = clean_dead(str(db2), FakeRead(), FakeWrite(), dry_run=False)
    assert report["deleted"] == []


def test_live_sibling_and_active_seed_protect_release(tmp_path):
    db = seed(tmp_path, seed_state="seeding")
    report = clean_dead(str(db), FakeRead(), FakeWrite(), dry_run=False)
    assert report["deleted"] == []
    assert report["skipped"][0]["reason"] == "siembra_activa"

    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE seed_commitments SET state='done' WHERE release_id=1"
    )
    conn.execute(
        "INSERT INTO releases(asset_id, tracker, title, size_bytes, health, seeders, source) "
        "VALUES(1, 'Tracker', 'Viva', 1000, 'alive', 5, 'prowlarr')"
    )
    conn.commit()
    conn.close()
    report = clean_dead(str(db), FakeRead(), FakeWrite(), dry_run=False)
    assert report["skipped"][0]["reason"] == "hermano_vivo"


def test_lease_does_not_block_unrelated_dead_release(tmp_path):
    db = seed(tmp_path, seed_state="done")
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO stream_leases(media_id, session_id, last_seen) VALUES(?,?,?)",
        ("movie:tmdb:1", "jellyfin:1", _stamp(0)),
    )
    conn.commit()
    conn.close()
    report = clean_dead(
        str(db), FakeRead([{"hash": "hash1", "state": "error"}]),
        FakeWrite(), dry_run=False,
    )
    assert len(report["deleted"]) == 1


def test_qbit_seeding_protects_dead_release(tmp_path):
    db = seed(tmp_path, seed_state="done")
    report = clean_dead(
        str(db), FakeRead([{"hash": "hash1", "state": "stalledUP", "progress": 1}]),
        FakeWrite(), dry_run=False,
    )
    assert report["skipped"][0]["reason"] == "qbit_activo"


def test_qbit_failure_never_authorizes_deletion(tmp_path):
    db = seed(tmp_path, seed_state="done")
    write = FakeWrite()
    report = clean_dead(str(db), FakeRead(fail=True), write, dry_run=False)
    assert report["skipped"][0]["reason"] == "qbit_activo"
    assert write.deleted == []


def test_active_local_file_of_release_protects_it(tmp_path):
    db = seed(tmp_path, seed_state="done")
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE torrent_files SET release_id=1, state='ready', local_path=? WHERE id=1",
        (str(tmp_path / "Muerta.mkv"),),
    )
    conn.commit()
    conn.close()
    report = clean_dead(str(db), FakeRead(), FakeWrite(), dry_run=False)
    assert report["deleted"] == []
    assert report["skipped"][0]["reason"] == "fichero_activo"


def test_seeding_torrent_of_other_source_does_not_block(tmp_path):
    db = seed(tmp_path, seed_state="done")
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE torrents SET state='seeding', qbit_state='stalledUP', "
        "release_id=NULL, info_hash='hash-local' WHERE id=1"
    )
    conn.commit()
    conn.close()
    report = clean_dead(
        str(db), FakeRead([{"hash": "hash1", "state": "error"}]),
        FakeWrite(), dry_run=False,
    )
    assert len(report["deleted"]) == 1


def test_delete_failure_keeps_database_row(tmp_path):
    db = seed(tmp_path, seed_state="done")
    report = clean_dead(
        str(db), FakeRead([{"hash": "hash1", "state": "error"}]),
        FakeWrite(fail=True), dry_run=False,
    )
    assert report["deleted"] == []
    assert report["errors"]
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM releases").fetchone()[0] == 1
    conn.close()


def test_jobs_and_schedule_are_registered():
    assert "clean-broken" in JOB_HANDLERS
    assert "clean-dead" in JOB_HANDLERS
    names = {task.name for task in scheduler.DEFAULT_TASKS}
    assert {"clean-broken", "clean-dead"} <= names


def test_prune_release_variant_keeps_main_strm(tmp_path):
    from catalogo.strm import prune_release_variant

    db = tmp_path / "catalogo.db"
    init_db(db, MIGRATIONS)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO media_items(key,media_id,kind,tmdb,title,year) "
        "VALUES('movie:tmdb:77','movie:tmdb:77','movie',77,'Prueba',2024)"
    )
    aid = conn.execute("SELECT id FROM media_items WHERE key='movie:tmdb:77'").fetchone()[0]
    conn.executemany(
        "INSERT INTO releases(asset_id,tracker,title,health,seeders) VALUES(?,?,?,?,?)",
        [(aid, "T", "Principal", "alive", 5), (aid, "T", "Muerta", "dead", 5)],
    )
    conn.commit()
    conn.close()

    folder = tmp_path / "movies" / "Prueba (2024)"
    folder.mkdir(parents=True)
    main = folder / "Prueba (2024).strm"
    variant = folder / "Prueba (2024) - Muerta.strm"
    main.write_text("http://127.0.0.1:8773/play?key=movie%3Atmdb%3A77\n")
    variant.write_text("http://127.0.0.1:8773/play?key=movie%3Atmdb%3A77&release=2\n")

    removed = prune_release_variant(str(db), str(tmp_path), 2)
    assert len(removed) == 1
    assert not variant.exists()
    assert main.exists()
