from pathlib import Path
from types import SimpleNamespace

from catalogo import quality_gate, quality_prune
from catalogo.db import init_db
from catalogo.title_sync import upsert_movies

MIGRATIONS = Path(__file__).resolve().parents[1] / "catalogo" / "migrations"


def _config(tmp_path, db):
    lib = tmp_path / "catalogo"
    lib.mkdir()
    return SimpleNamespace(db_path=db, catalog_library=lib)


def _seed(tmp_path):
    db = tmp_path / "catalogo.db"
    init_db(db, MIGRATIONS)
    return db


def test_defaults_reject_junk_and_allow_future(tmp_path):
    db = _seed(tmp_path)
    rules = quality_gate.load(db)
    assert rules.enabled is True
    assert rules.min_runtime_minutes == 30
    assert rules.min_votes == 5

    junk = {
        "title": "Corto sin ficha",
        "overview": "",
        "vote_count": 1,
        "vote_average": 8.0,
        "runtime_seconds": 180,
        "release_date": "2001-09-20",
    }
    decision = quality_gate.evaluate(junk, kind="movie", rules=rules)
    assert decision.allowed is False
    assert set(decision.reasons) == {
        quality_gate.REASON_OVERVIEW,
        quality_gate.REASON_VOTES,
        quality_gate.REASON_RUNTIME,
    }
    assert "sinopsis" in quality_gate.rejection_message(
        "Corto sin ficha", decision, rules
    )

    good = {
        "title": "Película normal",
        "overview": "Sinopsis",
        "vote_count": 250,
        "vote_average": 7.4,
        "runtime_seconds": 110 * 60,
        "release_date": "2001-09-20",
    }
    assert quality_gate.evaluate(good, kind="movie", rules=rules).allowed

    future = {
        "title": "Estreno futuro",
        "overview": "",
        "vote_count": 0,
        "release_date": "2099-07-17",
    }
    assert quality_gate.evaluate(future, kind="movie", rules=rules).allowed


def test_save_quality_rules(tmp_path):
    db = _seed(tmp_path)
    saved = quality_gate.save(
        db,
        enabled=False,
        min_runtime_minutes=60,
        min_votes=25,
        require_overview=False,
    )
    assert saved.enabled is False
    assert quality_gate.load(db) == saved
    assert quality_gate.evaluate({"title": "x"}, kind="movie", rules=saved).allowed


def test_prune_only_removes_unbacked_low_quality_movies(tmp_path):
    db = _seed(tmp_path)
    config = _config(tmp_path, db)
    upsert_movies(
        db,
        [
            {
                "tmdb": 1,
                "title": "Corto",
                "overview": "",
                "vote_count": 1,
                "vote_average": 8.0,
                "runtime_seconds": 180,
                "release_date": "2001-01-01",
            },
            {
                "tmdb": 2,
                "title": "Película buena",
                "overview": "Sinopsis",
                "vote_count": 500,
                "vote_average": 7.8,
                "runtime_seconds": 110 * 60,
                "release_date": "2001-01-01",
            },
            {
                "tmdb": 3,
                "title": "Corto con fuente",
                "overview": "",
                "vote_count": 1,
                "vote_average": 8.0,
                "runtime_seconds": 180,
                "release_date": "2001-01-01",
            },
        ],
    )
    import sqlite3

    conn = sqlite3.connect(db)
    asset_id = conn.execute(
        "SELECT id FROM media_items WHERE tmdb = 3"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO releases(asset_id, tracker, title, health) "
        "VALUES(?, 'Test', 'Corto con fuente', 'alive')",
        (asset_id,),
    )
    conn.commit()
    conn.close()

    preview = quality_prune.prune(db, config, dry_run=True)
    assert [item["title"] for item in preview["items"]] == ["Corto"]
    assert preview["removed"] == 0

    applied = quality_prune.prune(db, config, dry_run=False)
    assert applied["removed"] == 1
    conn = sqlite3.connect(db)
    titles = {row[0] for row in conn.execute("SELECT title FROM media_items")}
    conn.close()
    assert titles == {"Película buena", "Corto con fuente"}
