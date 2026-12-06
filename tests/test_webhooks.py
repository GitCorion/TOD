import json
import sqlite3
import threading
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

import pytest

from catalogo import admin
from catalogo.arr_mirror import mirror_single_movie, mirror_single_series
from catalogo.bulk_sync import sync_sources
from catalogo.config import Config
from catalogo.db import init_db
from catalogo.jobs import JobContext
from catalogo.library_sync import sync_movie_file
from catalogo.qbit_sync import sync_single_hash
from catalogo.web import make_server

MIGRATIONS = Path(__file__).resolve().parents[1] / "catalogo" / "migrations"


def _config(tmp_path: Path, db: Path, *, token: str | None = None) -> Config:
    return Config(
        db_path=db,
        legacy_db=db,
        library_root=tmp_path / "library",
        seed_root=tmp_path / "descargas",
        migrations_dir=MIGRATIONS,
        prowlarr_url="http://127.0.0.1:1/api/v1",
        prowlarr_api_key="prowlarr-key",
        qbittorrent_url="http://127.0.0.1:1",
        qbittorrent_user="admin",
        qbittorrent_pass="pass",
        jackett_url="http://127.0.0.1:1/api/v2.0",
        jackett_api_key=None,
        max_stream_bytes=0,
        tmdb_api_key=None,
        catalog_library=tmp_path / "catalogo",
        radarr_url="http://127.0.0.1:7878/api/v3",
        radarr_api_key="radarr-key",
        sonarr_url="http://127.0.0.1:8989/api/v3",
        sonarr_api_key="sonarr-key",
        jellyfin_url="http://127.0.0.1:8086",
        jellyfin_api_key="jf-key",
        web_token=token,
    )


def _post(url: str, body: dict, headers: dict[str, str] | None = None):
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


class FakeRadarr:
    def __init__(self, movies: dict[int, dict], queue_ids: list[int] | None = None):
        self.movies_by_id = movies
        self.queue_ids = queue_ids or []

    def movie_by_id(self, movie_id: int):
        return self.movies_by_id.get(int(movie_id))

    def movie_by_tmdb(self, tmdb: int):
        for row in self.movies_by_id.values():
            if int(row.get("tmdbId") or 0) == int(tmdb):
                return row
        return None

    def queue(self):
        return {"records": [{"movieId": mid} for mid in self.queue_ids]}


class FakeSonarr:
    def __init__(self, series: dict[int, dict], episodes: dict[int, list[dict]], files: dict[int, list[dict]]):
        self._series = series
        self._episodes = episodes
        self._files = files

    def series_by_id(self, series_id: int):
        return self._series.get(int(series_id))

    def series_by_tmdb(self, tmdb: int):
        for row in self._series.values():
            if int(row.get("tmdbId") or 0) == int(tmdb):
                return row
        return None

    def episodes(self, series_id: int):
        return self._episodes.get(int(series_id), [])

    def episode_files(self, series_id: int):
        return self._files.get(int(series_id), [])

    def queue(self):
        return {"records": []}


class FakeProwlarr:
    def __init__(self, results: list[dict]):
        self.results = results
        self.calls = 0

    def indexers(self):
        return [
            {
                "id": 1,
                "name": "TrackerEspanol (API)",
                "language": "es-ES",
                "privacy": "private",
                "capabilities": {"movieSearchParams": ["q", "tmdbId"], "tvSearchParams": ["q", "tvdbId"]},
            }
        ]

    def torznab_search(self, indexer_id, **kwargs):
        self.calls += 1
        return list(self.results)

    def search(self, query, **kwargs):
        self.calls += 1
        return list(self.results)


class FakeQbit:
    def __init__(self, torrents: dict[str, dict], files: dict[str, list[dict]]):
        self._torrents = torrents
        self._files = files

    def torrent(self, info_hash: str):
        return self._torrents.get(info_hash.lower())

    def torrents(self, category=None):
        rows = list(self._torrents.values())
        if category:
            rows = [r for r in rows if r.get("category") == category]
        return rows

    def files(self, info_hash: str):
        return self._files.get(info_hash.lower(), [])


def test_webhook_auth_test_and_enqueues_concurrent_jobs(tmp_path):
    db = tmp_path / "tod.db"
    init_db(db, MIGRATIONS)
    cfg = _config(tmp_path, db, token="secreto")
    server = make_server("127.0.0.1", 0, cfg)
    server.app.runner.stop()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        status, _ = _post(f"{base}/webhooks/arr", {"eventType": "Test"})
        assert status == 401

        status, payload = _post(
            f"{base}/webhooks/arr",
            {"eventType": "Test"},
            headers={"X-Api-Key": "secreto"},
        )
        assert status == 200
        assert payload["ok"] is True

        s1, p1 = _post(
            f"{base}/webhooks/arr?apikey=secreto",
            {
                "eventType": "MovieAdded",
                "movie": {"id": 10, "tmdbId": 9316, "title": "Ong Bak", "year": 2003},
            },
        )
        s2, p2 = _post(
            f"{base}/webhooks/arr",
            {
                "eventType": "MovieAdded",
                "movie": {"id": 11, "tmdbId": 16353, "title": "Ong Bak 2", "year": 2008},
            },
            headers={"Authorization": "Bearer secreto"},
        )
        assert s1 == 202 and s2 == 202
        assert p1["job_id"] != p2["job_id"]
        assert p1["kind"] == "movie"
        assert p1["tmdb"] == 9316
    finally:
        server.shutdown()
        server.server_close()

    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind = 'webhook.arr'"
        ).fetchone()[0] == 2


def test_queued_arr_torrent_does_not_block_bulk_sync_sources(tmp_path):
    db = tmp_path / "tod.db"
    init_db(db, MIGRATIONS)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO media_items(key,kind,tmdb,title,year,status) VALUES(?,?,?,?,?,?)",
            ("movie:tmdb:9316", "movie", 9316, "Ong Bak", 2003, "COLD"),
        )
        asset_id = conn.execute("SELECT id FROM media_items").fetchone()[0]
        conn.execute(
            "INSERT INTO torrents(info_hash, category, state, qbit_state, progress) VALUES(?,?,?,?,?)",
            ("hash9316", "radarr", "downloading", "queuedDL", 0.0),
        )
        tor_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO torrent_files(asset_id, torrent_id, file_index, rel_path, state) VALUES(?,?,?,?,?)",
            (asset_id, tor_id, 0, "Ong.Bak.2003.mkv", "unknown"),
        )
        conn.commit()

    prowlarr = FakeProwlarr(
        [
            {
                "title": "Ong.Bak.2003.1080p.Castellano.mkv",
                "size": 5_000_000_000,
                "seeders": 15,
                "peers": 2,
                "indexer": "TrackerEspanol (API)",
                "guid": "ong-1",
                "infoHash": "prowlarrhash",
                "downloadUrl": "http://prowlarr/dl/1",
                "tmdbId": 9316,
            }
        ]
    )
    report = sync_sources(
        db, prowlarr, key="movie:tmdb:9316", kind="movie", delay=0, recheck=True
    )
    assert report["assets_checked"] == 1
    assert report["inserted"] == 1


def test_job_arr_sync_item_movie_added_searches_exports_and_notifies_jellyfin(tmp_path, monkeypatch):
    db = tmp_path / "tod.db"
    init_db(db, MIGRATIONS)
    cfg = _config(tmp_path, db)

    radarr = FakeRadarr(
        {
            10: {
                "id": 10,
                "tmdbId": 9316,
                "title": "Ong Bak",
                "year": 2003,
                "monitored": True,
                "hasFile": False,
                "runtime": 105,
                "digitalRelease": "2003-01-21T00:00:00Z",
            }
        }
    )
    prowlarr = FakeProwlarr(
        [
            {
                "title": "Ong.Bak.2003.1080p.BluRay.mkv",
                "size": 4_000_000_000,
                "seeders": 25,
                "peers": 3,
                "indexer": "TrackerEspanol (API)",
                "guid": "ong-added",
                "infoHash": "addedhash",
                "downloadUrl": "http://prowlarr/dl/added",
                "tmdbId": 9316,
            }
        ]
    )
    notified: list[tuple[list[str], str]] = []
    monkeypatch.setattr(admin, "_arr_clients", lambda c: (radarr, None))
    monkeypatch.setattr(admin, "_prowlarr", lambda c: prowlarr)
    monkeypatch.setattr(admin, "_jackett", lambda c: None)
    monkeypatch.setattr(
        admin,
        "notify_medusa_refresh",
        lambda c, paths: {"ok": False, "reason": "test_mock"},
    )
    monkeypatch.setattr(
        admin,
        "jellyfin_notify",
        lambda c, paths, update_type="Created": (
            notified.append((list(paths), update_type)) or {"ok": True, "paths": len(paths)}
        ),
    )

    ctx = JobContext(
        job_id=1,
        kind="arr-sync-item",
        params={
            "source": "radarr",
            "event": "MovieAdded",
            "kind": "movie",
            "arr_id": 10,
            "tmdb": 9316,
        },
        db_path=db,
        config=cfg,
        cancel_event=threading.Event(),
    )
    res = admin.job_arr_sync_item(ctx)
    assert res["ok"] is True
    assert res["keys"] == ["movie:tmdb:9316"]
    assert res["written"] >= 1
    strm_file = cfg.catalog_library / "movies" / "Ong Bak (2003)" / "Ong Bak (2003).strm"
    assert strm_file.is_file()
    assert notified and str(strm_file) in notified[0][0]
    assert notified[0][1] == "Created"

    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        m = conn.execute("SELECT * FROM media_items WHERE key='movie:tmdb:9316'").fetchone()
        assert m["library_added"] == 1
        assert m["library_source"] == "radarr"
        assert conn.execute("SELECT COUNT(*) FROM releases WHERE asset_id=?", (m["id"],)).fetchone()[0] == 1


def test_job_arr_sync_item_grab_and_download_and_delete(tmp_path, monkeypatch):
    db = tmp_path / "tod.db"
    init_db(db, MIGRATIONS)
    cfg = _config(tmp_path, db)
    movies = {
        10: {
            "id": 10,
            "tmdbId": 500,
            "title": "Prueba Grab",
            "year": 2024,
            "monitored": True,
            "hasFile": False,
        }
    }
    radarr = FakeRadarr(movies, queue_ids=[10])
    qbit = FakeQbit(
        {
            "grabhash": {
                "hash": "grabhash",
                "category": "radarr",
                "state": "queuedDL",
                "progress": 0.0,
                "save_path": str(tmp_path / "descargas" / "radarr"),
                "download_path": str(tmp_path / "descargas" / "tmp"),
                "content_path": str(tmp_path / "descargas" / "radarr" / "Prueba.mkv"),
                "tracker": "https://tracker/announce",
            }
        },
        {
            "grabhash": [
                {"index": 0, "name": "Prueba.2024.1080p.mkv", "size": 2_000_000_000, "progress": 0.0, "priority": 1}
            ]
        },
    )
    prowlarr = FakeProwlarr([])
    notified: list[tuple[list[str], str]] = []
    monkeypatch.setattr(admin, "_arr_clients", lambda c: (radarr, None))
    monkeypatch.setattr(admin, "_qb_read", lambda c: qbit)
    monkeypatch.setattr(admin, "_prowlarr", lambda c: prowlarr)
    monkeypatch.setattr(admin, "_jackett", lambda c: None)
    monkeypatch.setattr(
        admin,
        "notify_medusa_refresh",
        lambda c, paths: {"ok": False, "reason": "test_mock"},
    )
    monkeypatch.setattr(
        admin,
        "jellyfin_notify",
        lambda c, paths, update_type="Created": (
            notified.append((list(paths), update_type)) or {"ok": True, "paths": len(paths)}
        ),
    )

    # 1. Grab: enlaza torrent de qBit + importa release del Grab + publica .strm
    grab_res = admin.job_arr_sync_item(
        JobContext(
            job_id=2,
            kind="arr-sync-item",
            params={
                "source": "radarr",
                "event": "Grab",
                "kind": "movie",
                "arr_id": 10,
                "tmdb": 500,
                "download_id": "GRABHASH",
                "release": {
                    "releaseTitle": "Prueba.Grab.2024.1080p.Castellano.mkv",
                    "indexer": "TrackerEspanol (API)",
                    "size": 2_000_000_000,
                },
            },
            db_path=db,
            config=cfg,
            cancel_event=threading.Event(),
        )
    )
    assert grab_res["ok"] is True
    assert grab_res["qbit"]["ok"] is True
    assert grab_res["qbit"]["linked"] == 1
    assert grab_res["imported_releases"] == 1
    strm_file = cfg.catalog_library / "movies" / "Prueba Grab (2024)" / "Prueba Grab (2024).strm"
    assert strm_file.is_file()

    # 2. Download: Radarr ya tiene fichero en library_files y mantiene .strm
    movies[10]["hasFile"] = True
    movies[10]["movieFile"] = {"path": "/mnt/fichier/Peliculas/Prueba Grab (2024)/Prueba.mkv", "size": 2_000_000_000}
    dl_res = admin.job_arr_sync_item(
        JobContext(
            job_id=3,
            kind="arr-sync-item",
            params={
                "source": "radarr",
                "event": "Download",
                "kind": "movie",
                "arr_id": 10,
                "tmdb": 500,
            },
            db_path=db,
            config=cfg,
            cancel_event=threading.Event(),
        )
    )
    assert dl_res["library"]["has_file"] is True
    assert strm_file.is_file()

    # 3. MovieDelete: limpia library_files/library_added y poda .strm si no quedan fuentes vivas
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM releases")
        conn.execute("DELETE FROM torrent_files")
        conn.commit()
    del_res = admin.job_arr_sync_item(
        JobContext(
            job_id=4,
            kind="arr-sync-item",
            params={
                "source": "radarr",
                "event": "MovieDelete",
                "kind": "movie",
                "arr_id": 10,
                "tmdb": 500,
            },
            db_path=db,
            config=cfg,
            cancel_event=threading.Event(),
        )
    )
    assert del_res["pruned"] >= 1
    assert not strm_file.exists()
    assert notified[-1][1] == "Deleted"


def test_job_arr_sync_item_sonarr_episode_download(tmp_path, monkeypatch):
    db = tmp_path / "tod.db"
    init_db(db, MIGRATIONS)
    cfg = _config(tmp_path, db)
    sonarr = FakeSonarr(
        series={
            7: {
                "id": 7,
                "tmdbId": 777,
                "tvdbId": 888,
                "title": "Serie Test",
                "year": 2025,
                "monitored": True,
            }
        },
        episodes={
            7: [
                {
                    "id": 71,
                    "seasonNumber": 1,
                    "episodeNumber": 3,
                    "title": "Episodio 3",
                    "airDate": "2025-01-03",
                    "hasFile": True,
                    "episodeFileId": 701,
                    "monitored": True,
                }
            ]
        },
        files={
            7: [
                {
                    "id": 701,
                    "path": "/mnt/fichier/Series/Serie Test/Season 01/S01E03.mkv",
                    "size": 1_500_000_000,
                }
            ]
        },
    )
    notified: list[list[str]] = []
    monkeypatch.setattr(admin, "_arr_clients", lambda c: (None, sonarr))
    monkeypatch.setattr(
        admin,
        "notify_medusa_refresh",
        lambda c, paths: {"ok": False, "reason": "test_mock"},
    )
    monkeypatch.setattr(
        admin,
        "jellyfin_notify",
        lambda c, paths, update_type="Created": (
            notified.append(list(paths)) or {"ok": True, "paths": len(paths)}
        ),
    )

    res = admin.job_arr_sync_item(
        JobContext(
            job_id=5,
            kind="arr-sync-item",
            params={
                "source": "sonarr",
                "event": "Download",
                "kind": "series",
                "arr_id": 7,
                "tmdb": 777,
                "episodes": [[1, 3]],
            },
            db_path=db,
            config=cfg,
            cancel_event=threading.Event(),
        )
    )
    assert res["ok"] is True
    assert res["keys"] == ["series:tmdb:777:1:3"]
    assert res["library"]["episodes"] == 1
    ep_strm = cfg.catalog_library / "series" / "Serie Test (2025)" / "Season 01" / "Serie Test S01E03.strm"
    assert ep_strm.is_file()
    assert notified and str(ep_strm) in notified[0]


def test_job_qbit_sync_keeps_strm_for_completed_arr_downloads(tmp_path, monkeypatch):
    db = tmp_path / "tod.db"
    init_db(db, MIGRATIONS)
    cfg = _config(tmp_path, db)
    strm_file = cfg.catalog_library / "movies" / "Done Movie (2025)" / "Done Movie (2025).strm"
    strm_file.parent.mkdir(parents=True, exist_ok=True)
    strm_file.write_text("http://127.0.0.1:8773/play?key=movie%3Atmdb%3A400\n", encoding="utf-8")

    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO media_items(key,kind,tmdb,title,year,library_added,library_source) VALUES(?,?,?,?,?,?,?)",
            ("movie:tmdb:400", "movie", 400, "Done Movie", 2025, 1, "radarr"),
        )
        conn.execute(
            "INSERT INTO library_files(kind,tmdb,season,episode,path,size_bytes,source) VALUES(?,?,?,?,?,?,?)",
            ("movie", 400, 0, 0, "/mnt/fichier/Peliculas/Done Movie (2025)/Done.mkv", 1000, "radarr"),
        )
        conn.commit()

    monkeypatch.setattr(admin, "_arr_clients", lambda c: (None, None))
    monkeypatch.setattr(admin, "_qb_read", lambda c: object())
    monkeypatch.setattr(
        admin,
        "qbit_sync",
        lambda *a, **k: type(
            "R",
            (),
            {
                "public": lambda self: {
                    "arr_keys": [],
                    "arr_done_keys": ["movie:tmdb:400"],
                    "lost_keys": [],
                    "changed_keys": [],
                }
            },
        )(),
    )
    monkeypatch.setattr(admin, "jellyfin_notify", lambda *a, **k: {"ok": True})

    summary = admin.job_qbit_sync(
        JobContext(
            job_id=6,
            kind="qbit-sync",
            params={},
            db_path=db,
            config=cfg,
            cancel_event=threading.Event(),
        )
    )
    assert "prune_strm" not in summary
    assert strm_file.exists()


def test_mirror_single_and_sync_movie_file(tmp_path):
    db = tmp_path / "tod.db"
    init_db(db, MIGRATIONS)
    radarr = FakeRadarr(
        {
            22: {
                "id": 22,
                "tmdbId": 9999,
                "title": "Individual",
                "year": 2025,
                "monitored": True,
                "hasFile": True,
                "movieFile": {"path": "/mnt/fichier/Peliculas/Individual (2025)/Individual.mkv", "size": 3000},
            }
        }
    )
    m = mirror_single_movie(db, radarr, movie_id=22)
    assert m["ok"] is True
    assert m["key"] == "movie:tmdb:9999"
    lib = sync_movie_file(db, m["row"], tmdb=9999)
    assert lib["has_file"] is True
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT path FROM library_files WHERE kind='movie' AND tmdb=9999"
        ).fetchone()
        assert row is not None and "Individual.mkv" in row[0]


def test_sync_single_hash_links_movie(tmp_path):
    db = tmp_path / "tod.db"
    init_db(db, MIGRATIONS)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO media_items(key,kind,tmdb,title,year) VALUES(?,?,?,?,?)",
            ("movie:tmdb:321", "movie", 321, "Hash Movie", 2024),
        )
        conn.commit()
    qbit = FakeQbit(
        {
            "abc123": {
                "hash": "abc123",
                "category": "radarr",
                "state": "downloading",
                "progress": 0.1,
                "save_path": str(tmp_path / "radarr"),
                "download_path": str(tmp_path / "tmp"),
                "content_path": str(tmp_path / "radarr" / "Hash.mkv"),
                "tracker": "https://tracker/announce",
            }
        },
        {"abc123": [{"index": 0, "name": "Hash.mkv", "size": 1000, "progress": 0.1}]},
    )
    res = sync_single_hash(db, qbit, "ABC123", keys=["movie:tmdb:321"], check_exists=False)
    assert res["ok"] is True
    assert res["linked"] == 1


def test_notify_jellyfin_paths_uses_medusa_direct_before_library_updated(tmp_path, monkeypatch):
    cfg = _config(tmp_path, tmp_path / "tod.db")
    fallback_calls: list[list[str]] = []

    monkeypatch.setattr(
        admin,
        "notify_medusa_refresh",
        lambda c, paths: {"ok": True, "created": 1, "targeted": 0, "deleted": 0},
    )
    monkeypatch.setattr(
        admin,
        "jellyfin_notify",
        lambda c, paths, update_type="Created": fallback_calls.append(list(paths)) or {"ok": True},
    )
    direct = admin._notify_jellyfin_paths(cfg, ["/mnt/catalogo/movies/A/A.strm"])
    assert direct["mode"] == "medusa_direct"
    assert fallback_calls == []

    monkeypatch.setattr(
        admin,
        "notify_medusa_refresh",
        lambda c, paths: {"ok": False, "reason": "http_error"},
    )
    fb = admin._notify_jellyfin_paths(cfg, ["/mnt/catalogo/movies/A/A.strm"])
    assert fb["mode"] == "library_updated"
    assert len(fallback_calls) == 1


def test_job_arr_sync_item_localizes_and_cleans_renamed_strm(tmp_path, monkeypatch):
    db = tmp_path / "tod.db"
    init_db(db, MIGRATIONS)
    cfg = replace(_config(tmp_path, db), tmdb_api_key="tmdb-test-key")

    old_dir = cfg.catalog_library / "movies" / "Common Wealth (2000)"
    old_dir.mkdir(parents=True, exist_ok=True)
    old_strm = old_dir / "Common Wealth (2000).strm"
    old_nfo = old_dir / "Common Wealth (2000).nfo"
    old_strm.write_text("http://127.0.0.1:8773/play?key=movie%3Atmdb%3A11477\n", encoding="utf-8")
    old_nfo.write_text("<movie><title>Common Wealth</title></movie>", encoding="utf-8")

    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO media_items(key,kind,tmdb,title,year,library_added,library_source,status) VALUES(?,?,?,?,?,?,?,?)",
            ("movie:tmdb:11477", "movie", 11477, "Common Wealth", 2000, 1, "radarr", "COLD"),
        )
        conn.commit()

    class FakeTmdb:
        def movie_details(self, tmdb_id: int) -> dict:
            return {
                "id": tmdb_id,
                "title": "La comunidad",
                "original_title": "La comunidad",
                "release_date": "2000-09-29",
                "overview": "Estreno en España",
                "runtime": 107,
            }

    radarr = FakeRadarr(
        {
            3985: {
                "id": 3985,
                "tmdbId": 11477,
                "title": "Common Wealth",
                "year": 2000,
                "monitored": True,
                "hasFile": False,
            }
        }
    )
    prowlarr = FakeProwlarr(
        [
            {
                "title": "La.Comunidad.2000.1080p.mkv",
                "size": 3_000_000_000,
                "seeders": 12,
                "peers": 1,
                "indexer": "TrackerEspanol (API)",
                "guid": "comunidad-1",
                "infoHash": "comunidadhash",
                "downloadUrl": "http://prowlarr/dl/comunidad",
                "tmdbId": 11477,
            }
        ]
    )
    medusa_calls: list[list[str]] = []
    monkeypatch.setattr(admin, "_arr_clients", lambda c: (radarr, None))
    monkeypatch.setattr(admin, "_tmdb", lambda c: FakeTmdb())
    monkeypatch.setattr(admin, "_prowlarr", lambda c: prowlarr)
    monkeypatch.setattr(admin, "_jackett", lambda c: None)
    monkeypatch.setattr(
        admin,
        "notify_medusa_refresh",
        lambda c, paths: medusa_calls.append(list(paths)) or {"ok": True, "created": len(paths), "targeted": 0, "deleted": 0},
    )
    monkeypatch.setattr(
        admin,
        "jellyfin_notify",
        lambda *a, **k: pytest.fail("no debería caer en /Library/Media/Updated cuando Medusa responde ok"),
    )

    res = admin.job_arr_sync_item(
        JobContext(
            job_id=7,
            kind="arr-sync-item",
            params={
                "source": "radarr",
                "event": "MovieAdded",
                "kind": "movie",
                "arr_id": 3985,
                "tmdb": 11477,
            },
            db_path=db,
            config=cfg,
            cancel_event=threading.Event(),
        )
    )
    assert res["ok"] is True
    assert res["jellyfin"]["mode"] == "medusa_direct"
    assert not old_strm.exists()
    assert not old_nfo.exists()
    assert not old_dir.exists()
    new_strm = cfg.catalog_library / "movies" / "La comunidad (2000)" / "La comunidad (2000).strm"
    assert new_strm.is_file()
    assert any(str(old_strm) in call for call in medusa_calls)
    assert any(str(new_strm) in call for call in medusa_calls)


def test_mirror_single_series_persists_runtime_seconds_and_nfo_premiered(tmp_path):
    from catalogo.strm import _nfo

    db = tmp_path / "tod.db"
    init_db(db, MIGRATIONS)
    sonarr = FakeSonarr(
        series={
            8: {
                "id": 8,
                "tmdbId": 270476,
                "tvdbId": 454109,
                "title": "Widow's Bay",
                "year": 2026,
                "runtime": 37,
                "monitored": True,
            }
        },
        episodes={
            8: [
                {
                    "id": 81,
                    "seasonNumber": 1,
                    "episodeNumber": 2,
                    "title": "Alojamiento",
                    "airDate": "2026-04-28",
                    "runtime": 37,
                    "hasFile": False,
                    "monitored": True,
                }
            ]
        },
        files={},
    )
    rep = mirror_single_series(db, sonarr, series_id=8)
    assert rep["ok"] is True
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT runtime_seconds, air_date FROM media_items WHERE key='series:tmdb:270476:1:2'"
        ).fetchone()
        assert row == (37 * 60, "2026-04-28")

    movie_nfo = _nfo({"kind": "movie", "title": "Bob el jugador", "year": 1956, "tmdb": 123, "release_date": "1956-08-23"})
    assert movie_nfo is not None
    assert "<premiered>1956-08-23</premiered>" in movie_nfo[1]


def test_movie_delete_prunes_strm_even_when_prowlarr_releases_remain_and_readd_bumps_added_at(
    tmp_path, monkeypatch
):
    from catalogo.title_sync import upsert_movies

    db = tmp_path / "tod.db"
    init_db(db, MIGRATIONS)
    cfg = _config(tmp_path, db)
    upsert_movies(
        db,
        [
            {
                "tmdb": 105,
                "title": "Regreso al futuro",
                "year": 1985,
                "release_date": "1985-07-03",
            }
        ],
        source="rss",
    )
    with sqlite3.connect(db) as conn:
        asset_id = conn.execute(
            "SELECT id FROM media_items WHERE key='movie:tmdb:105'"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO releases (asset_id, tracker, guid, title, info_hash, seeders, health, source) "
            "VALUES (?, 'HD-Olimpo', 'g1', 'Regreso al futuro 1080p', 'aa' || 'bb'*19, 25, 'alive', 'prowlarr')",
            (asset_id,),
        )
        conn.commit()

    old_dir = cfg.catalog_library / "movies" / "Regreso al futuro (1985)"
    old_dir.mkdir(parents=True, exist_ok=True)
    old_strm = old_dir / "Regreso al futuro (1985).strm"
    old_strm.write_text("http://127.0.0.1:8773/play?key=movie%3Atmdb%3A105&download=0\n")

    radarr = FakeRadarr(
        {
            4018: {
                "id": 4018,
                "tmdbId": 105,
                "title": "Back to the Future",
                "originalTitle": "Back to the Future",
                "year": 1985,
                "hasFile": False,
                "monitored": True,
            }
        }
    )
    prowlarr = FakeProwlarr([])
    qbit = FakeQbit({}, {})
    medusa_calls: list[tuple[list[str], str | None]] = []

    monkeypatch.setattr(admin, "_arr_clients", lambda c: (radarr, None))
    monkeypatch.setattr(admin, "_qb_read", lambda c: qbit)
    monkeypatch.setattr(admin, "_prowlarr", lambda c: prowlarr)
    monkeypatch.setattr(admin, "_jackett", lambda c: None)
    monkeypatch.setattr(admin, "_localize_arr_title", lambda dbp, c, kind, tmdb: None)
    monkeypatch.setattr(
        admin,
        "notify_medusa_refresh",
        lambda c, paths, added_at=None: (
            medusa_calls.append((list(paths), added_at))
            or {"ok": True, "targeted": len(paths), "created": 0, "deleted": 0}
        ),
    )

    # 1. MovieAdded sobre película que ya tenía .strm RSS antiguo -> envía added_at
    add_res = admin.job_arr_sync_item(
        JobContext(
            job_id=1,
            kind="arr-sync-item",
            params={
                "source": "radarr",
                "event": "MovieAdded",
                "kind": "movie",
                "arr_id": 4018,
                "tmdb": 105,
            },
            db_path=db,
            config=cfg,
            cancel_event=threading.Event(),
        )
    )
    assert add_res["ok"] is True
    assert medusa_calls and medusa_calls[-1][1] is not None

    # 2. Grab posterior hereda added_at reciente
    grab_res = admin.job_arr_sync_item(
        JobContext(
            job_id=2,
            kind="arr-sync-item",
            params={
                "source": "radarr",
                "event": "Grab",
                "kind": "movie",
                "arr_id": 4018,
                "tmdb": 105,
                "release": {
                    "releaseTitle": "Back.to.the.Future.1985.1080p.mkv",
                    "indexer": "NOBS",
                    "size": 3_000_000_000,
                },
            },
            db_path=db,
            config=cfg,
            cancel_event=threading.Event(),
        )
    )
    assert grab_res["ok"] is True
    assert medusa_calls[-1][1] is not None

    # 3. MovieDelete borra el .strm aunque sigan existiendo releases en Prowlarr
    del_res = admin.job_arr_sync_item(
        JobContext(
            job_id=3,
            kind="arr-sync-item",
            params={
                "source": "radarr",
                "event": "MovieDelete",
                "kind": "movie",
                "arr_id": 4018,
                "tmdb": 105,
            },
            db_path=db,
            config=cfg,
            cancel_event=threading.Event(),
        )
    )
    assert del_res["ok"] is True
    assert del_res["pruned"] >= 1
    assert not old_strm.exists()
