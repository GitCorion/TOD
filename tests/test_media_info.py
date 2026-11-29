import sqlite3
from pathlib import Path

from catalogo.db import init_db
from catalogo.media_info import _normalize, build_media_info

MIGRATIONS = Path(__file__).resolve().parents[1] / "catalogo" / "migrations"


def seed(tmp_path):
    db = tmp_path / "catalogo.db"
    init_db(db, MIGRATIONS)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO media_items(key,media_id,kind,tmdb,title,year,status,"
        "runtime_seconds) VALUES(?,?,?,?,?,?,?,?)",
        (
            "series:tmdb:1:1",
            "series:tmdb:1:1",
            "series",
            1,
            "Nocturne",
            2026,
            "COLD",
            2880,
        ),
    )
    asset_id = conn.execute("SELECT id FROM media_items").fetchone()[0]
    conn.execute(
        "INSERT INTO releases(asset_id,tracker,title,size_bytes,health,"
        "source,privacy,seeders,quality) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            asset_id,
            "HD-Olimpo (API)",
            "Nocturne S01E01 [APTV WEB-DL 1080p AVC ES DD+ Atmos 5.1]"
            "[HDO].mkv SPANiSH",
            4_000_000_000,
            "alive",
            "prowlarr",
            "private",
            10,
            "1080p",
        ),
    )
    release_id = conn.execute("SELECT id FROM releases").fetchone()[0]
    conn.commit()
    conn.close()
    return db, asset_id, release_id


def test_media_info_falls_back_to_the_release_title(tmp_path):
    db, _asset_id, release_id = seed(tmp_path)
    info = build_media_info(
        str(db), "series:tmdb:1:1", release_id=release_id
    )
    assert info is not None
    assert info["source"] == "release"
    assert info["container"] == "matroska,webm"
    assert info["duration_seconds"] == 2880
    assert info["video"]["codec"] == "h264"
    assert info["video"]["width"] == 1920
    assert info["video"]["height"] == 1080
    assert info["audio"][0]["codec"] == "eac3"
    assert info["audio"][0]["channels"] == 6
    assert info["audio"][0]["language"] == "spa"


def test_media_info_fallback_runtime_when_missing(tmp_path):
    db, asset_id, release_id = seed(tmp_path)
    conn = sqlite3.connect(db)
    # Set runtime_seconds to None for the series
    conn.execute("UPDATE media_items SET runtime_seconds = NULL WHERE id = ?", (asset_id,))
    # Add a movie item without runtime_seconds
    conn.execute(
        "INSERT INTO media_items(key,media_id,kind,tmdb,title,year,status,runtime_seconds)"
        " VALUES('movie:tmdb:99', 'movie:99', 'movie', 99, 'Test Movie', 2025, 'COLD', NULL)"
    )
    movie_id = conn.execute("SELECT id FROM media_items WHERE key = 'movie:tmdb:99'").fetchone()[0]
    conn.execute(
        "INSERT INTO releases(asset_id,tracker,title,size_bytes,health,source,privacy,seeders,quality)"
        " VALUES(?, 'HD-Olimpo', 'Test Movie 1080p', 2000000000, 'alive', 'prowlarr', 'private', 5, '1080p')",
        (movie_id,),
    )
    conn.commit()
    conn.close()

    series_info = build_media_info(str(db), "series:tmdb:1:1", release_id=release_id)
    assert series_info is not None
    assert series_info["duration_seconds"] == 2700.0

    movie_info = build_media_info(str(db), "movie:tmdb:99")
    assert movie_info is not None
    assert movie_info["duration_seconds"] == 5400.0


def test_media_info_normalizes_ffprobe_streams():
    data = {
        "format": {
            "format_name": "matroska,webm",
            "duration": "3224.544",
            "size": "123",
        },
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "width": 1918,
                "height": 872,
                "profile": "High",
                "bits_per_raw_sample": "8",
            },
            {
                "index": 1,
                "codec_type": "audio",
                "codec_name": "eac3",
                "channels": 6,
                "tags": {"language": "spa"},
            },
            {
                "index": 2,
                "codec_type": "subtitle",
                "codec_name": "subrip",
                "tags": {"language": "spa"},
            },
        ],
    }
    info = _normalize(data, 4_664_225_386)
    assert info["source"] == "ffprobe"
    assert info["duration_seconds"] == 3224.544
    assert info["size_bytes"] == 4_664_225_386
    assert info["video"]["codec"] == "h264"
    assert info["video"]["bit_depth"] == 8
    assert info["audio"][0]["channels"] == 6
    assert info["audio"][0]["language"] == "spa"
    assert info["subtitles"][0]["codec"] == "subrip"


def test_media_info_exposes_local_path_for_library_file(tmp_path):
    db, _asset_id, release_id = seed(tmp_path)
    media_file = tmp_path / "Nocturne.S01E01.mkv"
    media_file.write_bytes(b"0" * 1024)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE media_items SET kind=CHAR(109,111,118,105,101), key=CHAR(109,111,118,105,101,58,116,109,100,98,58,49) WHERE tmdb=1")
    conn.execute(
        "INSERT INTO library_files(kind, tmdb, season, episode, path, size_bytes, source) "
        "VALUES(CHAR(109,111,118,105,101), 1, 0, 0, ?, ?, CHAR(114,97,100,97,114,114))",
        (str(media_file), 1024),
    )
    conn.commit()
    conn.close()

    info = build_media_info(str(db), "movie:tmdb:1", release_id=None)
    assert info is not None
    assert info["local_path"] == str(media_file)
    assert info["source_kind"] == "library"


def test_media_info_exposes_local_path_only_when_torrent_is_complete(tmp_path):
    db, asset_id, release_id = seed(tmp_path)
    partial_file = tmp_path / "partial.mkv"
    partial_file.write_bytes(b"0" * 1024)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO torrents(info_hash, category, state, progress, save_path) "
        "VALUES(?, ?, ?, 0.25, ?)",
        ("hash_dl", "ondemand", "downloading", str(tmp_path)),
    )
    tid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO torrent_files(torrent_id, asset_id, release_id, file_index, rel_path, local_path, size_bytes, state) "
        "VALUES(?, ?, ?, 0, ?, ?, 1024, ?)",
        (tid, asset_id, release_id, "partial.mkv", str(partial_file), "downloading"),
    )
    conn.commit()
    conn.close()

    downloading_info = build_media_info(str(db), "series:tmdb:1:1", release_id=release_id)
    assert downloading_info is not None
    assert "local_path" not in downloading_info

    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE torrent_files SET state=? WHERE release_id=?",
        ("seeding", release_id),
    )
    conn.commit()
    conn.close()

    seeding_info = build_media_info(str(db), "series:tmdb:1:1", release_id=release_id)
    assert seeding_info is not None
    assert seeding_info["local_path"] == str(partial_file)
    assert seeding_info["source_kind"] == "local_seed"

    partial_file.unlink()
    missing_info = build_media_info(str(db), "series:tmdb:1:1", release_id=release_id)
    assert missing_info is not None
    assert "local_path" not in missing_info


def test_media_info_caches_ffprobe_by_path_when_release_missing(tmp_path, monkeypatch):
    from catalogo import media_info

    media_info._CACHE.clear()
    db, _asset_id, _release_id = seed(tmp_path)
    media_file = tmp_path / "Nocturne.S01E01.mkv"
    media_file.write_bytes(b"0" * (2 * 1024 * 1024))
    conn = sqlite3.connect(db)
    conn.execute("UPDATE media_items SET kind=CHAR(109,111,118,105,101), key=CHAR(109,111,118,105,101,58,116,109,100,98,58,49) WHERE tmdb=1")
    conn.execute(
        "INSERT INTO library_files(kind, tmdb, season, episode, path, size_bytes, source) "
        "VALUES(CHAR(109,111,118,105,101), 1, 0, 0, ?, ?, CHAR(114,97,100,97,114,114))",
        (str(media_file), 2 * 1024 * 1024),
    )
    conn.commit()
    conn.close()

    calls = 0
    def fake_probe(path, size):
        nonlocal calls
        calls += 1
        return {
            "source": "ffprobe",
            "container": "matroska,webm",
            "duration_seconds": 3000.0,
            "size_bytes": size,
            "video": {"index": 0, "codec": "h264", "width": 1920, "height": 1080},
            "audio": [{"index": 1, "codec": "eac3", "channels": 6, "language": "spa", "title": None}],
            "subtitles": [],
        }

    monkeypatch.setattr(media_info, "probe_file", fake_probe)
    first = build_media_info(str(db), "movie:tmdb:1", release_id=None)
    second = build_media_info(str(db), "movie:tmdb:1", release_id=None)
    assert first is not None and second is not None
    assert calls == 1
    assert second["local_path"] == str(media_file)


def test_media_info_skips_ffprobe_on_remote_fuse_mount(tmp_path, monkeypatch):
    from catalogo import media_info

    media_info._CACHE.clear()
    db, _asset_id, _release_id = seed(tmp_path)
    media_file = tmp_path / "Jackass.2026.WEBDL-1080p.DD+.5.1.mkv"
    media_file.write_bytes(b"0" * (2 * 1024 * 1024))
    conn = sqlite3.connect(db)
    conn.execute("UPDATE media_items SET kind=CHAR(109,111,118,105,101), key=CHAR(109,111,118,105,101,58,116,109,100,98,58,49), runtime_seconds=5717 WHERE tmdb=1")
    conn.execute(
        "INSERT INTO library_files(kind, tmdb, season, episode, path, size_bytes, source) "
        "VALUES(CHAR(109,111,118,105,101), 1, 0, 0, ?, ?, CHAR(114,97,100,97,114,114))",
        (str(media_file), 2 * 1024 * 1024),
    )
    conn.commit()
    conn.close()

    mounts = tmp_path / "mounts"
    mounts.write_text(f"1crypt:arr {tmp_path.resolve()} fuse.rclone rw 0 0\n", encoding="utf-8")
    orig_is_remote = media_info._is_remote_fuse
    monkeypatch.setattr(media_info, "_is_remote_fuse", lambda p: orig_is_remote(p, mounts_file=mounts))

    calls = 0
    def fail_if_probed(path, size):
        nonlocal calls
        calls += 1
        return None

    monkeypatch.setattr(media_info, "probe_file", fail_if_probed)
    info = build_media_info(str(db), "movie:tmdb:1", release_id=None)
    assert info is not None
    assert calls == 0
    assert info["local_path"] == str(media_file)
    assert info["source"] == "release"
    assert info["duration_seconds"] == 5717.0
    assert info["audio"][0]["codec"] == "eac3"
    assert info["audio"][0]["channels"] == 6
