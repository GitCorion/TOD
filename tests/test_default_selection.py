import json
import sqlite3
from pathlib import Path

from catalogo.db import init_db
from catalogo.status import asset_versions
from catalogo.version_match import DeviceCapabilities

MIGRATIONS = Path(__file__).resolve().parents[1] / "catalogo" / "migrations"
GB = 1024**3


def _db(tmp_path):
    db = tmp_path / "catalogo.db"
    init_db(db, MIGRATIONS)
    return db


def _caps(**overrides):
    data = {
        "max_width": 3840,
        "video_codecs": ["h264", "hevc"],
        "supports_4k": True,
        "supports_dv": False,
        "supports_hdr10": False,
        "audio_codecs": ["aac", "ac3", "eac3", "truehd"],
        "audio_passthrough": "off",
        "preferred_audio": ["es"],
        "max_bitrate_bps": 120_000_000,
    }
    data.update(overrides)
    return DeviceCapabilities.from_params({"device": json.dumps(data)})


def _release(conn, asset_id, *, title, size, is_pack=0, codec="H264"):
    cursor = conn.execute(
        "INSERT INTO releases(asset_id,tracker,title,size_bytes,health,is_pack,"
        "codec,audio_codec,audio,seeders) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (asset_id, "Tracker", title, size, "alive", is_pack, codec, "EAC3", "castellano", 5),
    )
    return int(cursor.lastrowid)


def _file(conn, asset_id, release_id, *, size, library=None, local=None, state="archived"):
    conn.execute(
        "INSERT INTO torrent_files(asset_id,release_id,file_index,rel_path,"
        "size_bytes,state,storage_location,local_path,library_path) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (
            asset_id, release_id, 0, f"file-{release_id}.mkv", size, state,
            "1FICHIER" if library else "LOCAL_DISK", local, library,
        ),
    )


def _movie_with_versions(tmp_path, *, small_ready=False):
    db = _db(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO media_items(key,kind,tmdb,title,year,status,runtime_seconds) "
        "VALUES(?,?,?,?,?,?,?)",
        ("movie:tmdb:1", "movie", 1, "Movie", 2024, "COLD", 7200),
    )
    asset_id = conn.execute("SELECT id FROM media_items").fetchone()[0]
    r_4k = _release(conn, asset_id, title="Movie 2160p HEVC", size=43 * GB, codec="HEVC")
    r_1080 = _release(conn, asset_id, title="Movie 1080p H264", size=25 * GB)
    r_small = _release(conn, asset_id, title="Movie 1080p H264 small", size=8 * GB)
    _file(conn, asset_id, r_4k, size=43 * GB, library="/mnt/remote/4k.mkv")
    _file(conn, asset_id, r_1080, size=25 * GB, library="/mnt/remote/1080.mkv", state="downloading")
    _file(
        conn, asset_id, r_small, size=8 * GB,
        local="/mnt/descargas/small.mkv",
        state="ready" if small_ready else "downloading",
    )
    conn.commit()
    conn.close()
    return db, (r_4k, r_1080, r_small)


def test_movie_prefers_smallest_playable(tmp_path):
    db, (_, r_1080, r_small) = _movie_with_versions(tmp_path)
    versions, best, selection = asset_versions(
        db, "movie:tmdb:1", capabilities=_caps(),
        with_selection=True, prefer_smallest=True,
    )
    # El 4K está disponible, pero el 1080p pesa menos. El pequeño de 8 GB
    # todavía se está descargando y no debe elegirse.
    assert best == r_1080
    labels = {item["release_id"]: item["label"] for item in versions}
    assert labels[r_1080].startswith("1080p · H.264")
    assert "Cast" not in labels[r_1080]
    by_id = {item["release_id"]: item for item in selection["score_breakdown"]}
    assert by_id[r_small]["available"] is False
    assert by_id[r_1080]["available"] is True


def test_movie_prefers_newly_ready_smallest(tmp_path):
    db, (_, _, r_small) = _movie_with_versions(tmp_path, small_ready=True)
    _, best, _ = asset_versions(
        db, "movie:tmdb:1", capabilities=_caps(),
        with_selection=True, prefer_smallest=True,
    )
    assert best == r_small


def test_series_prefers_episode_before_pack_and_smallest(tmp_path):
    db = _db(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO media_items(key,kind,tmdb,title,year,status,season,episode,runtime_seconds) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        ("series:tmdb:2:1:1", "series", 2, "Show", 2024, "COLD", 1, 1, 2700),
    )
    asset_id = conn.execute("SELECT id FROM media_items").fetchone()[0]
    episode_big = _release(conn, asset_id, title="Show S01E01 1080p H264", size=1200 * 1024**2)
    episode_small = _release(conn, asset_id, title="Show S01E01 720p H264", size=800 * 1024**2)
    pack_big = _release(conn, asset_id, title="Show S01 Complete 1080p", size=20 * GB, is_pack=1)
    pack_small = _release(conn, asset_id, title="Show S01 Complete 720p", size=10 * GB, is_pack=1)
    _file(conn, asset_id, episode_big, size=1200 * 1024**2, library="/mnt/remote/e1.mkv")
    _file(conn, asset_id, episode_small, size=800 * 1024**2, library="/mnt/remote/e2.mkv")
    _file(conn, asset_id, pack_big, size=900 * 1024**2, library="/mnt/remote/p1.mkv")
    _file(conn, asset_id, pack_small, size=700 * 1024**2, library="/mnt/remote/p2.mkv")
    conn.commit()
    conn.close()

    versions, best, _ = asset_versions(
        db, "series:tmdb:2:1:1", capabilities=_caps(),
        with_selection=True, prefer_smallest=True,
    )
    assert best == episode_small
    assert versions[0]["release_id"] == episode_small
    assert versions[0]["is_pack"] is False

    # Sin episodios sueltos, gana el pack más pequeño (10 GB, no 20 GB).
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM torrent_files WHERE release_id IN (?,?)", (episode_big, episode_small))
    conn.execute("DELETE FROM releases WHERE id IN (?,?)", (episode_big, episode_small))
    conn.commit()
    conn.close()
    _, best_pack, _ = asset_versions(
        db, "series:tmdb:2:1:1", capabilities=_caps(),
        with_selection=True, prefer_smallest=True,
    )
    assert best_pack == pack_small


def test_no_prefer_smallest_keeps_quality_order(tmp_path):
    db, (r_4k, _, _) = _movie_with_versions(tmp_path)
    _, best, _ = asset_versions(
        db, "movie:tmdb:1", capabilities=_caps(),
        with_selection=True,
    )
    assert best == r_4k
