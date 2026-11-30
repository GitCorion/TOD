import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from catalogo import api_playback, log
from catalogo.db import init_db
from catalogo.errors import WebError
from catalogo.playback import _SnapshotQbit, detail_payload, now_payload

MIGRATIONS = Path(__file__).resolve().parents[1] / "catalogo" / "migrations"


def _stamp(seconds_ago):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def seed(tmp_path):
    db = tmp_path / "catalogo.db"
    init_db(db, MIGRATIONS)
    conn = sqlite3.connect(db)
    for key, title in (("movie:tmdb:1", "Viva"), ("movie:tmdb:2", "Preparando")):
        conn.execute(
            "INSERT INTO media_items(key, media_id, kind, tmdb, title, year, status) "
            "VALUES(?,?,?,?,?,?,?)",
            (key, key, "movie", int(key.rsplit(":", 1)[1]), title, 2024, "COLD"),
        )
    asset_id = conn.execute(
        "SELECT id FROM media_items WHERE key='movie:tmdb:1'"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO releases(asset_id, tracker, title, size_bytes, health, source, privacy, info_hash) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (asset_id, "Tracker", "Viva.mkv", 1000, "alive", "prowlarr", "private", "hash1"),
    )
    release_id = conn.execute("SELECT id FROM releases").fetchone()[0]
    conn.execute(
        "INSERT INTO stream_leases(media_id, session_id, client_ip, user_agent, last_seen) "
        "VALUES(?,?,?,?,?), (?,?,?,?,?)",
        (
            "movie:tmdb:1", "jellyfin:a", "10.0.0.2", "Jellyfin", _stamp(10),
            "movie:tmdb:1", "range", "127.0.0.1", "Mozilla", _stamp(20),
        ),
    )
    conn.execute(
        "INSERT INTO play_intents(media_id, source, client_ip, created_at, expires_at, "
        "ready_at, first_byte_at, consumed_at) VALUES(?,?,?,?,?,?,?,?)",
        ("movie:tmdb:1", "range", "10.0.0.2", _stamp(30), _stamp(-300),
         _stamp(25), _stamp(24), None),
    )
    conn.execute(
        "INSERT INTO play_intents(media_id, source, client_ip, created_at, expires_at) "
        "VALUES(?,?,?,?,?)",
        ("movie:tmdb:2", "manual", "127.0.0.1", _stamp(15), _stamp(-300)),
    )
    conn.execute(
        "INSERT INTO stream_failures(asset_id, release_id, reason, until) "
        "VALUES(?,?,?,?)",
        (asset_id, release_id, "no_contiguous_buffer", _stamp(-60)),
    )
    conn.execute(
        "INSERT INTO events(kind, asset_id, payload) VALUES(?,?,?)",
        ("web.prepare", asset_id, '{"release_id": 1}'),
    )
    conn.commit()
    conn.close()
    return db, asset_id, release_id


def test_now_payload_groups_leases_and_marks_activity(tmp_path):
    db, _asset_id, _release_id = seed(tmp_path)
    data = now_payload(db, jellyfin_keys={"movie:tmdb:2"})
    items = {item["key"]: item for item in data["items"]}
    assert set(items) == {"movie:tmdb:1", "movie:tmdb:2"}
    assert items["movie:tmdb:1"]["activity"] == "playing"
    assert items["movie:tmdb:1"]["playing_via"] == "jellyfin"
    assert items["movie:tmdb:1"]["outcome"] == "playing"
    assert items["movie:tmdb:1"]["in_jellyfin"] is False
    assert len(items["movie:tmdb:1"]["leases"]) == 2
    assert data["counts"] == {
        "playing": 2, "preparing": 0, "played": 0, "unconfirmed": 0,
    }


def test_now_payload_distinguishes_preparing_and_recent(tmp_path):
    db, _asset_id, _release_id = seed(tmp_path)
    data = now_payload(db, jellyfin_keys=set())
    assert [item["activity"] for item in data["items"]] == ["playing", "preparing"]
    live = data["items"][0]
    assert live["playing_via"] == "jellyfin"
    assert live["outcome"] == "playing"
    preparing = next(item for item in data["items"] if item["key"] == "movie:tmdb:2")
    assert preparing["outcome"] == "preparing"
    assert preparing["status"]["key"] == "movie:tmdb:2"
    assert preparing["status"]["state"] == "UNAVAILABLE"
    limited = now_payload(db, limit=1)
    assert len(limited["items"]) == 1
    assert limited["items"][0]["key"] == "movie:tmdb:1"


def test_now_payload_hides_recent_when_requested(tmp_path):
    db, _asset_id, _release_id = seed(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE play_intents SET consumed_at = ?, expires_at = ? WHERE media_id = ?",
        (_stamp(5), _stamp(10), "movie:tmdb:2"),
    )
    conn.commit()
    conn.close()
    data = now_payload(db, include_recent=False)
    assert [item["key"] for item in data["items"]] == ["movie:tmdb:1"]
    full = now_payload(db)
    past = next(item for item in full["items"] if item["key"] == "movie:tmdb:2")
    assert past["activity"] == "past"
    assert past["outcome"] == "failed"
    assert full["counts"]["unconfirmed"] == 1


def test_prepare_lease_is_not_playback(tmp_path):
    db, _asset_id, _release_id = seed(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE play_intents SET consumed_at = ?, expires_at = ? WHERE media_id = ?",
        (_stamp(5), _stamp(10), "movie:tmdb:2"),
    )
    conn.execute(
        "INSERT INTO stream_leases(media_id, session_id, client_ip, user_agent, last_seen) "
        "VALUES(?,?,?,?,?)",
        ("movie:tmdb:2", "prepare:127.0.0.1", "127.0.0.1", "web", _stamp(5)),
    )
    conn.commit()
    conn.close()
    data = now_payload(db)
    item = next(row for row in data["items"] if row["key"] == "movie:tmdb:2")
    assert item["activity"] == "preparing"
    assert item["outcome"] == "preparing"
    assert item["playing_via"] is None
    assert data["counts"]["playing"] == 1
    assert data["counts"]["preparing"] == 1


def test_range_request_alone_proves_playback(tmp_path):
    db, _asset_id, _release_id = seed(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(
        "DELETE FROM stream_leases WHERE session_id LIKE 'jellyfin:%'"
    )
    conn.commit()
    conn.close()
    data = now_payload(db)
    item = next(row for row in data["items"] if row["key"] == "movie:tmdb:1")
    assert item["activity"] == "playing"
    assert item["playing_via"] == "range"
    assert item["outcome"] == "playing"


def test_past_playback_reports_first_byte_and_available(tmp_path):
    db, _asset_id, _release_id = seed(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE stream_leases SET last_seen = ?", (_stamp(400),)
    )
    conn.execute(
        "UPDATE play_intents SET consumed_at = ?, expires_at = ? WHERE media_id = ?",
        (_stamp(400), _stamp(300), "movie:tmdb:1"),
    )
    conn.execute(
        "UPDATE play_intents SET consumed_at = ?, expires_at = ? WHERE media_id = ?",
        (_stamp(400), _stamp(300), "movie:tmdb:2"),
    )
    conn.commit()
    conn.close()
    data = now_payload(db)
    played = next(row for row in data["items"] if row["key"] == "movie:tmdb:1")
    assert played["activity"] == "past"
    assert played["outcome"] == "played"
    assert data["counts"]["played"] == 1
    assert data["counts"]["playing"] == 0


def test_detail_payload_includes_timeline_events_and_failures(tmp_path):
    db, asset_id, _release_id = seed(tmp_path)
    data = detail_payload(db, "movie:tmdb:1", jellyfin_sessions=[])
    assert data["asset_id"] == asset_id
    assert data["timeline"]["prepare_ms"] == 5000
    assert data["timeline"]["first_byte_ms"] == 6000
    assert data["timeline"]["steps"][0]["label"] == "Petición de reproducción"
    assert len(data["leases"]) == 2
    assert data["stream_failures"][0]["reason"] == "no_contiguous_buffer"
    assert data["events"][0]["kind"] == "web.prepare"
    assert data["activity"] == "playing"
    assert data["outcome"] == "playing"
    assert data["playing_via"] == "jellyfin"
    assert detail_payload(
        db, "movie:tmdb:1", jellyfin_keys={"movie:tmdb:1"}
    )["playing_via"] == "jellyfin"
    assert detail_payload(db, "movie:desconocido") is None


def test_recent_logs_accepts_several_needles():
    token = "playback-test-9f3c"
    # `warning` para que pytest no filtre el registro con su nivel por defecto.
    log.get_logger("playback-test").warning("prepare key=%s", token)
    rows = log.recent_logs(limit=500, any_q=["otra-clave", token])
    assert any(token in row["message"] for row in rows)
    assert not any(
        token in row["message"]
        for row in log.recent_logs(limit=500, any_q=["otra-clave"])
    )


def test_qbit_snapshot_avoids_repeated_requests():
    class CountingQbit:
        def __init__(self):
            self.calls = 0

        def torrents(self, category=None):
            self.calls += 1
            return [{"hash": "hash1", "progress": 0.5}]

        def files(self, info_hash):
            self.calls += 1
            return []

    client = CountingQbit()
    snapshot = _SnapshotQbit(client)
    snapshot.torrents("ondemand")
    snapshot.torrents("ondemand")
    snapshot.torrents()
    snapshot.torrents()
    snapshot.files("hash1")
    snapshot.files("hash1")
    assert client.calls == 3


class FakeApp:
    def __init__(self, db):
        self.db_path = str(db)

    def qbit(self):
        return None, "sin qbit"

    @property
    def config(self):
        return None


def test_api_now_and_detail(tmp_path):
    db, _asset_id, _release_id = seed(tmp_path)
    app = FakeApp(db)
    code, now = api_playback.handle(app, ["playback", "now"], {}, {})
    assert code == 200
    assert now["items"]
    assert now["jellyfin_detection"] is False
    code, detail = api_playback.handle(
        app, ["playback", "detail"], {"key": "movie:tmdb:1"}, {}
    )
    assert code == 200
    assert detail["logs"] == []
    assert detail["jellyfin_detection"] is False
    assert detail["activity"] in ("playing", "past", "preparing")
    with pytest.raises(WebError) as missing:
        api_playback.handle(app, ["playback", "detail"], {}, {})
    assert missing.value.status == 400
    with pytest.raises(WebError) as not_found:
        api_playback.handle(
            app, ["playback", "detail"], {"key": "movie:999"}, {}
        )
    assert not_found.value.status == 404
    with pytest.raises(WebError) as method:
        api_playback.handle(app, ["playback", "now"], {}, {}, mutate=True)
    assert method.value.status == 405


def test_detail_exposes_selected_release_and_stream_samples(tmp_path):
    from catalogo import stream_metrics

    db, _asset_id, release_id = seed(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE stream_leases SET release_id=? WHERE media_id=?",
        (release_id, "movie:tmdb:1"),
    )
    conn.commit()
    conn.close()
    stream_metrics.clear()
    stream_metrics.record(
        key="movie:tmdb:1", release_id=release_id, start=0, end=999,
        bytes_sent=1000, duration_ms=100, piece_wait_ms=0,
        source="library", qbit_calls=0,
    )
    data = detail_payload(db, "movie:tmdb:1", jellyfin_sessions=[])
    assert data["selected_release_id"] == release_id
    assert data["playback_route"] == "proxy_tod"
    assert data["stream_samples"][0]["release_id"] == release_id
