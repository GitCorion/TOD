"""Tests de búsqueda, ficha, reparto y monitorización de Personas."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from catalogo import api_people, api_tmdb, lists, naming, ondemand, people, profiles
from catalogo.config import Config
from catalogo.db import init_db
from catalogo.tmdb import person_credit_items, person_item

MIGRATIONS = Path(__file__).resolve().parents[1] / "catalogo" / "migrations"


class FakeTmdbClient:
    def search_person(self, query: str, *, page: int = 1) -> dict:
        return {
            "page": page,
            "total_pages": 1,
            "results": [
                {
                    "id": 525,
                    "name": "Christopher Nolan",
                    "known_for_department": "Directing",
                    "profile_path": "/nolan.jpg",
                    "popularity": 45.0,
                    "known_for": [
                        {
                            "id": 27205,
                            "media_type": "movie",
                            "title": "Origen",
                            "original_title": "Inception",
                            "release_date": "2010-07-16",
                            "poster_path": "/inception.jpg",
                        }
                    ],
                }
            ],
        }

    def popular_people(self, *, page: int = 1) -> dict:
        return self.search_person("", page=page)

    def person_details(self, person_id: int, *, with_credits: bool = False) -> dict:
        payload = {
            "id": int(person_id),
            "name": "Christopher Nolan",
            "known_for_department": "Directing",
            "profile_path": "/nolan.jpg",
            "biography": "Director británico-estadounidense.",
            "birthday": "1970-07-30",
            "place_of_birth": "Londres, Reino Unido",
            "popularity": 45.0,
        }
        if with_credits:
            payload["combined_credits"] = self.person_combined_credits(person_id)
        return payload

    def person_combined_credits(self, person_id: int) -> dict:
        return {
            "cast": [
                {
                    "id": 1001,
                    "media_type": "movie",
                    "title": "Cameo Pasado",
                    "original_title": "Past Cameo",
                    "release_date": "2015-05-01",
                    "character": "Himself",
                    "popularity": 10.0,
                    "genre_ids": [18],
                },
                {
                    "id": 2001,
                    "media_type": "tv",
                    "name": "Late Night Talk",
                    "original_name": "Late Night Talk",
                    "first_air_date": "2020-01-01",
                    "character": "Self",
                    "popularity": 5.0,
                    "genre_ids": [10767],
                },
                {
                    "id": 2002,
                    "media_type": "tv",
                    "name": "Serie Dramática",
                    "original_name": "Drama Series",
                    "first_air_date": "2023-02-01",
                    "character": "Detective",
                    "popularity": 25.0,
                    "genre_ids": [18],
                },
            ],
            "crew": [
                {
                    "id": 1002,
                    "media_type": "movie",
                    "title": "Película Dirigida",
                    "original_title": "Directed Movie",
                    "release_date": "2020-08-12",
                    "job": "Director",
                    "department": "Directing",
                    "popularity": 80.0,
                    "genre_ids": [878],
                },
                {
                    "id": 1003,
                    "media_type": "movie",
                    "title": "Estreno Futuro",
                    "original_title": "Future Release",
                    "release_date": "2099-07-17",
                    "job": "Director",
                    "department": "Directing",
                    "popularity": 90.0,
                    "genre_ids": [28],
                },
                {
                    "id": 1001,
                    "media_type": "movie",
                    "title": "Cameo Pasado",
                    "original_title": "Past Cameo",
                    "release_date": "2015-05-01",
                    "job": "Producer",
                    "department": "Production",
                    "popularity": 10.0,
                    "genre_ids": [18],
                },
            ],
        }

    def movie_details(self, tmdb_id: int) -> dict:
        titles = {
            1001: ("Cameo Pasado", "Past Cameo", "2015-05-01"),
            1002: ("Película Dirigida", "Directed Movie", "2020-08-12"),
            1003: ("Estreno Futuro", "Future Release", "2099-07-17"),
        }
        t, ot, rd = titles[int(tmdb_id)]
        return {
            "id": int(tmdb_id),
            "title": t,
            "original_title": ot,
            "release_date": rd,
            "original_language": "en",
            "popularity": 50.0,
            "poster_path": f"/{tmdb_id}.jpg",
            "overview": f"Sinopsis de {t}",
            "vote_average": 7.5,
            "vote_count": 250,
            "runtime": 110,
        }

    def tv_details(self, tmdb_id: int) -> dict:
        return {
            "id": int(tmdb_id),
            "name": "Serie Dramática",
            "original_name": "Drama Series",
            "first_air_date": "2023-02-01",
            "original_language": "en",
            "popularity": 25.0,
            "overview": "Sinopsis de la serie",
            "vote_average": 7.8,
            "vote_count": 500,
            "seasons": [{"season_number": 1}, {"season_number": 2}],
        }

    def season_details(self, tmdb_id: int, season: int) -> dict:
        return {
            "episodes": [
                {"episode_number": 1, "name": f"Ep {season}x01", "air_date": "2023-02-01"},
                {"episode_number": 2, "name": f"Ep {season}x02", "air_date": "2023-02-08"},
            ]
        }

    def alternative_titles(self, kind: str, tmdb_id: int) -> list[str]:
        return []

    def movie_credits(self, tmdb_id: int) -> dict:
        return {
            "cast": [
                {"id": 10, "name": "Cillian Murphy", "character": "J. Robert Oppenheimer", "order": 0, "profile_path": "/cm.jpg"},
            ],
            "crew": [
                {"id": 525, "name": "Christopher Nolan", "job": "Director", "department": "Directing", "profile_path": "/nolan.jpg"},
            ],
        }

    def tv_credits(self, tmdb_id: int) -> dict:
        return self.movie_credits(tmdb_id)


@pytest.fixture
def env(tmp_path):
    people.invalidate_caches()
    db = tmp_path / "tod.db"
    lib = tmp_path / "library"
    lib.mkdir()
    init_db(db, MIGRATIONS)
    cfg = Config(
        db_path=db,
        legacy_db=db,
        library_root=tmp_path / "arr_lib",
        seed_root=tmp_path / "descargas",
        migrations_dir=MIGRATIONS,
        prowlarr_url="http://127.0.0.1:1/api/v1",
        prowlarr_api_key=None,
        qbittorrent_url="http://127.0.0.1:1",
        qbittorrent_user="x",
        qbittorrent_pass=None,
        jackett_url="http://127.0.0.1:1/api/v2.0",
        jackett_api_key=None,
        max_stream_bytes=0,
        tmdb_api_key=None,
        catalog_library=lib,
        max_active_ondemand=4,
    )
    ondemand.invalidate_caches()
    return db, cfg, FakeTmdbClient()


def test_person_normalization_and_dedup():
    raw = FakeTmdbClient().person_combined_credits(525)
    items = person_credit_items(raw)
    # 1001 appears in both cast and crew -> deduplicated into 1 entry
    by_id = {(c["kind"], c["tmdb"]): c for c in items}
    assert len(by_id) == 5
    cameo = by_id[("movie", 1001)]
    assert cameo["is_cast"] is True
    assert cameo["is_crew"] is True
    assert "Himself" in cameo["roles"]
    assert "Producer" in cameo["roles"]

    p = person_item({"id": 525, "name": "Christopher Nolan", "known_for": []})
    assert p is not None
    assert p["tmdb_id"] == 525


def test_sync_person_director_and_future_modes(env):
    db, cfg, client = env
    tag = lists.save_tag(db, "nolan", "#3b82f6")
    rf = naming.save_root_folder(db, name="Cine", kind="movie", path="/mnt/cine")
    prof = profiles.list_profiles(db)[0]

    # 1. Monitor only future directed movies
    saved = people.save_monitored_person(
        db,
        cfg,
        {
            "tmdb_id": 525,
            "media_scope": "movie",
            "role_scope": "director",
            "import_mode": "future",
            "quality_profile_id": prof["id"],
            "root_folder_id": rf["id"],
            "tag_id": tag["id"],
        },
        tmdb_client=client,
    )
    assert saved["name"] == "Christopher Nolan"
    res_future = people.sync_person(db, cfg, 525, tmdb_client=client)
    assert res_future["added_movies"] == 1
    assert res_future["keys"] == ["movie:tmdb:1003"]

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM media_items WHERE kind='movie'").fetchall()
    assert len(rows) == 1
    assert rows[0]["tmdb"] == 1003
    assert rows[0]["origin"] == "person"
    assert rows[0]["origin_detail"] == "Christopher Nolan"
    assert rows[0]["monitored"] == 1
    assert rows[0]["quality_profile_id"] == prof["id"]
    assert rows[0]["root_folder_id"] == rf["id"]
    conn.close()
    assert [t["id"] for t in lists.get_media_tags(db, "movie", 1003)] == [tag["id"]]

    # 2. Switch to full filmography (director) -> adds 1002, skips 1001 (Producer only) and 1003 (already exists)
    people.save_monitored_person(
        db,
        cfg,
        {"tmdb_id": 525, "media_scope": "movie", "role_scope": "director", "import_mode": "all"},
        tmdb_client=client,
    )
    res_all = people.sync_person(db, cfg, 525, tmdb_client=client)
    assert res_all["added_movies"] == 1
    assert res_all["keys"] == ["movie:tmdb:1002"]

    # 3. Idempotent on repeat
    res_again = people.sync_person(db, cfg, 525, tmdb_client=client)
    assert res_again["added_movies"] == 0
    assert res_again["missing"] == 0


def test_sync_person_series_excludes_talk_shows_and_applies_preset(env):
    db, cfg, client = env
    people.save_monitored_person(
        db,
        cfg,
        {
            "tmdb_id": 525,
            "media_scope": "series",
            "role_scope": "cast",
            "import_mode": "all",
            "series_monitor_mode": "first_season",
            "exclude_talk_shows": True,
        },
        tmdb_client=client,
    )
    res = people.sync_person(db, cfg, 525, tmdb_client=client)
    # 2001 (Talk show 10767) excluded; 2002 imported with 2 seasons x 2 episodes
    assert res["added_series"] == 1
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    eps = conn.execute(
        "SELECT season, episode, monitored FROM media_items WHERE kind='series' AND tmdb=2002 ORDER BY season, episode"
    ).fetchall()
    conn.close()
    assert len(eps) == 4
    assert [r["monitored"] for r in eps if r["season"] == 1] == [1, 1]
    assert [r["monitored"] for r in eps if r["season"] == 2] == [0, 0]


def test_search_detail_credits_and_global_palette(env):
    db, cfg, client = env
    people.save_monitored_person(db, cfg, {"tmdb_id": 525}, tmdb_client=client)

    search = people.search_people(db, cfg, "nolan", tmdb_client=client)
    assert len(search["results"]) == 1
    assert search["results"][0]["monitored"] is True

    detail = people.person_detail(db, cfg, 525, tmdb_client=client)
    assert detail["person"]["name"] == "Christopher Nolan"
    assert detail["counts"]["movies"] == 3
    assert detail["counts"]["series"] == 2

    credits = people.title_credits(cfg, "movie", 872585, tmdb_client=client)
    assert credits["crew"][0]["name"] == "Christopher Nolan"
    assert credits["cast"][0]["name"] == "Cillian Murphy"

    palette = ondemand.search_catalog(db, "nolan")
    assert len(palette["people"]) == 1
    assert palette["people"][0]["tmdb_id"] == 525


def test_api_people_and_tmdb_credits_handlers(env, monkeypatch):
    db, cfg, client = env
    monkeypatch.setattr(people, "_client", lambda config, tmdb_client=None: tmdb_client or client)

    class FakeRunner:
        def __init__(self):
            self.submitted = []

        def submit(self, kind, params, **kwargs):
            self.submitted.append((kind, params))
            return 42

    class FakeApp:
        def __init__(self):
            self.db_path = db
            self.config = cfg
            self.runner = FakeRunner()
            self.audits = []

        def audit(self, event, **kwargs):
            self.audits.append((event, kwargs))

    app = FakeApp()

    code, s_res = api_people.handle(app, ["people", "search"], {"q": "nolan"}, {}, mutate=False)
    assert code == 200
    assert s_res["results"][0]["tmdb_id"] == 525

    code, m_res = api_people.handle(
        app,
        ["people", "525", "monitor"],
        {},
        {"role_scope": "director", "media_scope": "movie", "import_mode": "future"},
        mutate=True,
    )
    assert code == 200
    assert m_res["person"]["tmdb_id"] == 525
    assert m_res["job_id"] == 42
    assert app.runner.submitted == [("people-sync", {"tmdb_id": 525})]

    code, list_res = api_people.handle(app, ["people"], {}, {}, mutate=False)
    assert code == 200
    assert len(list_res["items"]) == 1

    code, det_res = api_people.handle(app, ["people", "525"], {}, {}, mutate=False)
    assert code == 200
    assert det_res["person"]["name"] == "Christopher Nolan"

    code, cr_res = api_tmdb.handle(app, ["tmdb", "credits", "movie", "872585"], {})
    assert code == 200
    assert cr_res["cast"][0]["name"] == "Cillian Murphy"

    code, un_res = api_people.handle(app, ["people", "525", "unmonitor"], {}, {"delete": True}, mutate=True)
    assert code == 200
    assert un_res["deleted"] is True
    assert people.list_monitored_people(db) == []
