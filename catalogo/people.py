"""Búsqueda, ficha, reparto y monitorización de Personas vía TMDB."""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from . import lists, ondemand, quality_gate, strm_inventory
from .db import connect
from .title_sync import monitor_if_not_in_arr, upsert_episodes, upsert_movies
from .tmdb import (
    TmdbClient,
    episode_items,
    movie_item,
    person_credit_items,
    person_item,
    tv_item,
)

MEDIA_SCOPES = ("movie", "series", "both")
ROLE_SCOPES = ("all", "cast", "director", "cast_director", "crew")
IMPORT_MODES = ("all", "future")
TALK_GENRE_IDS = frozenset({10763, 10764, 10767})  # News, Reality, Talk

_LOCK = threading.Lock()
_PERSON_CACHE: dict[int, tuple[float, dict[str, Any]]] = {}
_CREDITS_CACHE: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}


def invalidate_caches(tmdb_id: int | None = None) -> None:
    with _LOCK:
        if tmdb_id is None:
            _PERSON_CACHE.clear()
            _CREDITS_CACHE.clear()
        else:
            _PERSON_CACHE.pop(int(tmdb_id), None)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _client(config: Any, tmdb_client: TmdbClient | None = None) -> TmdbClient:
    if tmdb_client is not None:
        return tmdb_client
    return TmdbClient.from_config(config)


def _row_to_person(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    data["enabled"] = bool(data.get("enabled", 1))
    data["monitor_new"] = bool(data.get("monitor_new", 1))
    data["exclude_talk_shows"] = bool(data.get("exclude_talk_shows", 1))
    data["imported_count"] = int(data.get("imported_count") or 0)
    return data


def list_monitored_people(db_path: str | Path) -> list[dict[str, Any]]:
    with closing(connect(db_path)) as conn:
        if not _table_exists(conn, "monitored_people"):
            return []
        rows = conn.execute(
            """
            SELECT mp.*,
                   qp.name AS profile_name,
                   rf.name AS root_folder_name,
                   t.name AS tag_name, t.color AS tag_color
            FROM monitored_people mp
            LEFT JOIN quality_profiles qp ON qp.id = mp.quality_profile_id
            LEFT JOIN root_folders rf ON rf.id = mp.root_folder_id
            LEFT JOIN tags t ON t.id = mp.tag_id
            ORDER BY mp.enabled DESC, mp.name COLLATE NOCASE ASC
            """
        ).fetchall()
    return [_row_to_person(r) for r in rows]


def get_monitored_person(
    db_path: str | Path, tmdb_id: int
) -> dict[str, Any] | None:
    with closing(connect(db_path)) as conn:
        if not _table_exists(conn, "monitored_people"):
            return None
        row = conn.execute(
            """
            SELECT mp.*,
                   qp.name AS profile_name,
                   rf.name AS root_folder_name,
                   t.name AS tag_name, t.color AS tag_color
            FROM monitored_people mp
            LEFT JOIN quality_profiles qp ON qp.id = mp.quality_profile_id
            LEFT JOIN root_folders rf ON rf.id = mp.root_folder_id
            LEFT JOIN tags t ON t.id = mp.tag_id
            WHERE mp.tmdb_id = ?
            """,
            (int(tmdb_id),),
        ).fetchone()
    return _row_to_person(row) if row is not None else None


def save_monitored_person(
    db_path: str | Path,
    config: Any,
    data: dict[str, Any],
    *,
    tmdb_client: TmdbClient | None = None,
) -> dict[str, Any]:
    try:
        tmdb_id = int(data.get("tmdb_id") or 0)
    except (TypeError, ValueError):
        tmdb_id = 0
    if tmdb_id <= 0:
        raise ValueError("tmdb_id de persona inválido")

    media_scope = str(data.get("media_scope") or "both")
    if media_scope not in MEDIA_SCOPES:
        raise ValueError(f"media_scope inválido: {media_scope}")
    role_scope = str(data.get("role_scope") or "all")
    if role_scope not in ROLE_SCOPES:
        raise ValueError(f"role_scope inválido: {role_scope}")
    import_mode = str(data.get("import_mode") or "all")
    if import_mode not in IMPORT_MODES:
        raise ValueError(f"import_mode inválido: {import_mode}")
    series_monitor_mode = str(data.get("series_monitor_mode") or "all")
    if series_monitor_mode not in lists.MONITOR_PRESETS:
        series_monitor_mode = "all"

    name = str(data.get("name") or "").strip()
    profile_path = data.get("profile_path")
    department = data.get("known_for_department")
    biography = data.get("biography")
    birthday = data.get("birthday")
    place_of_birth = data.get("place_of_birth")

    if not name:
        raw = _client(config, tmdb_client).person_details(tmdb_id)
        parsed = person_item(raw)
        if parsed is None:
            raise ValueError("TMDB no devolvió una persona válida")
        name = parsed["name"]
        profile_path = profile_path or parsed.get("profile_path")
        department = department or parsed.get("known_for_department")
        biography = biography or parsed.get("biography")
        birthday = birthday or parsed.get("birthday")
        place_of_birth = place_of_birth or parsed.get("place_of_birth")

    qp_id = (
        int(data["quality_profile_id"])
        if data.get("quality_profile_id") not in (None, "", 0, "0")
        else None
    )
    rf_id = (
        int(data["root_folder_id"])
        if data.get("root_folder_id") not in (None, "", 0, "0")
        else None
    )
    tag_id = (
        int(data["tag_id"])
        if data.get("tag_id") not in (None, "", 0, "0")
        else None
    )
    monitor_new = 1 if data.get("monitor_new", True) else 0
    exclude_talk = 1 if data.get("exclude_talk_shows", True) else 0
    enabled = 1 if data.get("enabled", True) else 0

    with closing(connect(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO monitored_people(
                tmdb_id, name, profile_path, known_for_department,
                biography, birthday, place_of_birth,
                media_scope, role_scope, import_mode, series_monitor_mode,
                monitor_new, exclude_talk_shows,
                quality_profile_id, root_folder_id, tag_id, enabled,
                updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            )
            ON CONFLICT(tmdb_id) DO UPDATE SET
                name = excluded.name,
                profile_path = COALESCE(excluded.profile_path, monitored_people.profile_path),
                known_for_department = COALESCE(excluded.known_for_department, monitored_people.known_for_department),
                biography = COALESCE(excluded.biography, monitored_people.biography),
                birthday = COALESCE(excluded.birthday, monitored_people.birthday),
                place_of_birth = COALESCE(excluded.place_of_birth, monitored_people.place_of_birth),
                media_scope = excluded.media_scope,
                role_scope = excluded.role_scope,
                import_mode = excluded.import_mode,
                series_monitor_mode = excluded.series_monitor_mode,
                monitor_new = excluded.monitor_new,
                exclude_talk_shows = excluded.exclude_talk_shows,
                quality_profile_id = excluded.quality_profile_id,
                root_folder_id = excluded.root_folder_id,
                tag_id = excluded.tag_id,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (
                tmdb_id,
                name,
                profile_path,
                department,
                biography,
                birthday,
                place_of_birth,
                media_scope,
                role_scope,
                import_mode,
                series_monitor_mode,
                monitor_new,
                exclude_talk,
                qp_id,
                rf_id,
                tag_id,
                enabled,
            ),
        )
        conn.commit()
    return get_monitored_person(db_path, tmdb_id) or {}


def delete_monitored_person(db_path: str | Path, tmdb_id: int) -> bool:
    with closing(connect(db_path)) as conn:
        if not _table_exists(conn, "monitored_people"):
            return False
        cur = conn.execute(
            "DELETE FROM monitored_people WHERE tmdb_id = ?", (int(tmdb_id),)
        )
        conn.commit()
        return cur.rowcount > 0


def set_monitored_person_enabled(
    db_path: str | Path, tmdb_id: int, enabled: bool
) -> dict[str, Any] | None:
    with closing(connect(db_path)) as conn:
        if not _table_exists(conn, "monitored_people"):
            return None
        conn.execute(
            """
            UPDATE monitored_people
            SET enabled = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE tmdb_id = ?
            """,
            (1 if enabled else 0, int(tmdb_id)),
        )
        conn.commit()
    return get_monitored_person(db_path, tmdb_id)


def search_people(
    db_path: str | Path,
    config: Any,
    query: str,
    *,
    page: int = 1,
    tmdb_client: TmdbClient | None = None,
) -> dict[str, Any]:
    client = _client(config, tmdb_client)
    text = (query or "").strip()
    payload = (
        client.search_person(text, page=page)
        if text
        else client.popular_people(page=page)
    )
    items = [
        p
        for row in (payload.get("results") or [])
        if isinstance(row, dict)
        for p in [person_item(row)]
        if p is not None
    ]
    monitored_map: dict[int, dict[str, Any]] = {}
    if items:
        tmdb_ids = [int(p["tmdb_id"]) for p in items]
        placeholders = ",".join("?" for _ in tmdb_ids)
        with closing(connect(db_path)) as conn:
            if _table_exists(conn, "monitored_people"):
                for row in conn.execute(
                    f"SELECT * FROM monitored_people WHERE tmdb_id IN ({placeholders})",
                    tmdb_ids,
                ).fetchall():
                    monitored_map[int(row["tmdb_id"])] = _row_to_person(row)
    for item in items:
        rec = monitored_map.get(int(item["tmdb_id"]))
        item["monitored"] = bool(rec and rec.get("enabled"))
        item["monitor_record"] = rec
    return {
        "kind": "person",
        "query": text,
        "page": int(payload.get("page") or page),
        "total_pages": int(payload.get("total_pages") or 1),
        "results": items,
    }


def _fetch_person_raw(
    config: Any,
    tmdb_id: int,
    *,
    ttl: float = 3600.0,
    tmdb_client: TmdbClient | None = None,
) -> dict[str, Any]:
    tmdb_id = int(tmdb_id)
    now = time.monotonic()
    if tmdb_client is None:
        with _LOCK:
            cached = _PERSON_CACHE.get(tmdb_id)
            if cached is not None and now - cached[0] < ttl:
                return cached[1]
    client = _client(config, tmdb_client)
    raw = client.person_details(tmdb_id, with_credits=True)
    if "combined_credits" not in raw:
        raw["combined_credits"] = client.person_combined_credits(tmdb_id)
    if tmdb_client is None:
        with _LOCK:
            _PERSON_CACHE[tmdb_id] = (now, raw)
    return raw


def _annotate_credits(
    db_path: str | Path, config: Any, credits: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Cruza créditos de películas y series con el catálogo local."""
    inventory = strm_inventory.inventory(config.catalog_library)
    published_keys = inventory["keys"]
    downloaded_ids = ondemand._asset_ids_with_downloads(db_path)
    with_releases = ondemand._asset_ids_with_releases(db_path)
    rules = quality_gate.load(db_path)

    movie_ids = sorted(
        {int(c["tmdb"]) for c in credits if c["kind"] == "movie" and c.get("tmdb")}
    )
    series_ids = sorted(
        {int(c["tmdb"]) for c in credits if c["kind"] == "series" and c.get("tmdb")}
    )

    movies_by_tmdb: dict[int, dict[str, Any]] = {}
    series_by_tmdb: dict[int, list[dict[str, Any]]] = {}
    with closing(connect(db_path)) as conn:
        if movie_ids:
            ph = ",".join("?" for _ in movie_ids)
            for row in conn.execute(
                f"SELECT id, key, tmdb, title, year, poster_path, monitored, library_added, release_date "
                f"FROM media_items WHERE kind='movie' AND tmdb IN ({ph})",
                movie_ids,
            ).fetchall():
                movies_by_tmdb[int(row["tmdb"])] = dict(row)
        if series_ids:
            ph = ",".join("?" for _ in series_ids)
            for row in conn.execute(
                f"SELECT id, key, tmdb, title, year, poster_path, monitored, library_added, air_date "
                f"FROM media_items WHERE kind='series' AND tmdb IN ({ph})",
                series_ids,
            ).fetchall():
                series_by_tmdb.setdefault(int(row["tmdb"]), []).append(dict(row))

    annotated: list[dict[str, Any]] = []
    for credit in credits:
        item = dict(credit)
        tmdb = int(credit.get("tmdb") or 0)
        avail, avail_at = ondemand._release_available(credit.get("release_date"))
        if credit["kind"] == "movie":
            row = movies_by_tmdb.get(tmdb)
            if row is None:
                item.update(
                    {
                        "asset_id": None,
                        "key": f"movie:tmdb:{tmdb}",
                        "in_catalog": False,
                        "published": False,
                        "library_added": False,
                        "downloaded": False,
                        "monitored": False,
                        "publication": "sin_catalogo",
                        "available": avail,
                        "available_at": avail_at,
                    }
                )
            else:
                published = row["key"] in published_keys
                library_added = bool(row.get("library_added"))
                downloaded = int(row["id"]) in downloaded_ids
                publication = (
                    "publicado"
                    if published
                    else "pendiente"
                    if downloaded or int(row["id"]) in with_releases
                    else "sin_fuente"
                )
                row_avail, row_avail_at = ondemand._release_available(
                    row.get("release_date") or credit.get("release_date")
                )
                item.update(
                    {
                        "asset_id": int(row["id"]),
                        "key": row["key"],
                        "in_catalog": True,
                        "published": published,
                        "library_added": library_added,
                        "downloaded": downloaded,
                        "monitored": bool(row.get("monitored")),
                        "publication": publication,
                        "available": row_avail,
                        "available_at": row_avail_at,
                        "poster_path": row.get("poster_path") or item.get("poster_path"),
                    }
                )
        else:
            ep_rows = series_by_tmdb.get(tmdb) or []
            if not ep_rows:
                item.update(
                    {
                        "asset_id": None,
                        "key": f"series:tmdb:{tmdb}",
                        "in_catalog": False,
                        "published": False,
                        "library_added": False,
                        "downloaded": False,
                        "monitored": False,
                        "publication": "sin_catalogo",
                        "available": avail,
                        "available_at": avail_at,
                        "catalog_episodes": 0,
                        "published_episodes": 0,
                    }
                )
            else:
                published_eps = sum(
                    1 for r in ep_rows if r["key"] in published_keys
                )
                published = published_eps > 0
                library_added = any(bool(r.get("library_added")) for r in ep_rows)
                downloaded = any(int(r["id"]) in downloaded_ids for r in ep_rows)
                monitored = any(bool(r.get("monitored")) for r in ep_rows)
                has_rel = any(int(r["id"]) in with_releases for r in ep_rows)
                publication = (
                    "publicado"
                    if published
                    else "pendiente"
                    if downloaded or has_rel
                    else "sin_fuente"
                )
                poster = next(
                    (r.get("poster_path") for r in ep_rows if r.get("poster_path")),
                    item.get("poster_path"),
                )
                item.update(
                    {
                        "asset_id": int(ep_rows[0]["id"]),
                        "key": f"series:tmdb:{tmdb}",
                        "in_catalog": True,
                        "published": published,
                        "library_added": library_added,
                        "downloaded": downloaded,
                        "monitored": monitored,
                        "publication": publication,
                        "available": avail,
                        "available_at": avail_at,
                        "catalog_episodes": len(ep_rows),
                        "published_episodes": published_eps,
                        "poster_path": poster,
                    }
                )
        item["quality"] = quality_gate.evaluate(
            item, kind=item["kind"], rules=rules
        ).public()
        annotated.append(item)
    return annotated


def person_detail(
    db_path: str | Path,
    config: Any,
    tmdb_id: int,
    *,
    ttl: float = 3600.0,
    tmdb_client: TmdbClient | None = None,
) -> dict[str, Any]:
    raw = _fetch_person_raw(config, tmdb_id, ttl=ttl, tmdb_client=tmdb_client)
    person = person_item(raw)
    if person is None:
        raise ValueError("persona no encontrada en TMDB")
    raw_credits = raw.get("combined_credits") or {}
    credits = person_credit_items(raw_credits)
    credits = _annotate_credits(db_path, config, credits)
    credits.sort(
        key=lambda c: (
            c.get("release_date") or "0000-00-00",
            float(c.get("popularity") or 0),
        ),
        reverse=True,
    )
    monitored = get_monitored_person(db_path, int(tmdb_id))
    counts = {
        "total": len(credits),
        "movies": sum(1 for c in credits if c["kind"] == "movie"),
        "series": sum(1 for c in credits if c["kind"] == "series"),
        "cast": sum(1 for c in credits if c.get("is_cast")),
        "director": sum(1 for c in credits if c.get("is_director")),
        "crew": sum(1 for c in credits if c.get("is_crew")),
        "in_catalog": sum(1 for c in credits if c.get("in_catalog")),
        "published": sum(1 for c in credits if c.get("published")),
        "monitored": sum(1 for c in credits if c.get("monitored")),
        "filtered": sum(
            1
            for c in credits
            if (c.get("quality") or {}).get("allowed") is False
            and not c.get("in_catalog")
        ),
    }
    return {
        "person": person,
        "monitored": monitored,
        "credits": credits,
        "counts": counts,
    }


def title_credits(
    config: Any,
    kind: str,
    tmdb_id: int,
    *,
    ttl: float = 3600.0,
    tmdb_client: TmdbClient | None = None,
) -> dict[str, Any]:
    """Reparto y dirección resumidos de una película o serie para su ficha."""
    norm_kind = "series" if kind == "series" else "movie"
    tmdb_id = int(tmdb_id)
    key = (norm_kind, tmdb_id)
    now = time.monotonic()
    if tmdb_client is None:
        with _LOCK:
            cached = _CREDITS_CACHE.get(key)
            if cached is not None and now - cached[0] < ttl:
                return cached[1]
    client = _client(config, tmdb_client)
    raw = (
        client.tv_credits(tmdb_id)
        if norm_kind == "series"
        else client.movie_credits(tmdb_id)
    )
    crew_out: list[dict[str, Any]] = []
    seen_crew: set[tuple[int, str]] = set()
    wanted_jobs = ("Director", "Creator", "Executive Producer", "Writer", "Screenplay")
    for entry in raw.get("crew") or []:
        if not isinstance(entry, dict):
            continue
        job = (entry.get("job") or "").strip()
        dept = (entry.get("department") or "").strip()
        if job not in wanted_jobs and dept != "Directing":
            continue
        p = person_item(entry)
        if p is None:
            continue
        ck = (int(p["tmdb_id"]), job or dept)
        if ck in seen_crew:
            continue
        seen_crew.add(ck)
        crew_out.append(
            {
                "tmdb_id": p["tmdb_id"],
                "name": p["name"],
                "profile_path": p["profile_path"],
                "role": job or dept or "Equipo",
                "department": dept or "Crew",
            }
        )
    crew_out = crew_out[:8]

    cast_out: list[dict[str, Any]] = []
    seen_cast: set[int] = set()
    for entry in sorted(
        (e for e in (raw.get("cast") or []) if isinstance(e, dict)),
        key=lambda e: int(e.get("order") if e.get("order") is not None else 9999),
    ):
        p = person_item(entry)
        if p is None or int(p["tmdb_id"]) in seen_cast:
            continue
        seen_cast.add(int(p["tmdb_id"]))
        cast_out.append(
            {
                "tmdb_id": p["tmdb_id"],
                "name": p["name"],
                "profile_path": p["profile_path"],
                "role": (entry.get("character") or "").strip() or "Reparto",
                "department": "Acting",
            }
        )
        if len(cast_out) >= 16:
            break

    result = {"kind": norm_kind, "tmdb": tmdb_id, "crew": crew_out, "cast": cast_out}
    if tmdb_client is None:
        with _LOCK:
            _CREDITS_CACHE[key] = (now, result)
    return result


def credit_matches_filters(
    credit: dict[str, Any],
    *,
    media_scope: str = "both",
    role_scope: str = "all",
    import_mode: str = "all",
    exclude_talk_shows: bool = True,
    today_iso: str | None = None,
) -> bool:
    kind = credit.get("kind")
    if media_scope == "movie" and kind != "movie":
        return False
    if media_scope == "series" and kind != "series":
        return False

    is_cast = bool(credit.get("is_cast"))
    is_crew = bool(credit.get("is_crew"))
    is_director = bool(credit.get("is_director"))
    if role_scope == "cast" and not is_cast:
        return False
    if role_scope == "director" and not is_director:
        return False
    if role_scope == "cast_director" and not (is_cast or is_director):
        return False
    if role_scope == "crew" and not is_crew:
        return False

    if (
        exclude_talk_shows
        and kind == "series"
        and is_cast
        and not is_director
        and not is_crew
        and (set(credit.get("genre_ids") or []) & TALK_GENRE_IDS)
    ):
        return False

    if import_mode == "future":
        today = today_iso or date.today().isoformat()
        rel = str(credit.get("release_date") or "").strip()[:10]
        if rel and rel <= today:
            return False
    return True


def _apply_media_defaults(
    db_path: str | Path,
    *,
    kind: str,
    tmdb: int,
    origin_detail: str | None = None,
    quality_profile_id: int | None = None,
    root_folder_id: int | None = None,
    tag_id: int | None = None,
    monitor_new: bool = True,
    series_monitor_mode: str = "all",
) -> None:
    with closing(connect(db_path)) as conn:
        sets = ["updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"]
        params: list[Any] = []
        if origin_detail:
            sets.append("origin_detail = COALESCE(origin_detail, ?)")
            params.append(origin_detail[:120])
        if quality_profile_id:
            sets.append("quality_profile_id = COALESCE(quality_profile_id, ?)")
            params.append(int(quality_profile_id))
        if root_folder_id:
            sets.append("root_folder_id = COALESCE(root_folder_id, ?)")
            params.append(int(root_folder_id))
        if kind == "movie" and not monitor_new:
            sets.append("monitored = 0")
        params.extend([kind, int(tmdb)])
        conn.execute(
            f"UPDATE media_items SET {', '.join(sets)} WHERE kind = ? AND tmdb = ?",
            params,
        )
        conn.commit()
    if kind == "series":
        preset = series_monitor_mode if monitor_new else "none"
        if preset in lists.MONITOR_PRESETS:
            lists.apply_series_monitor_preset(
                db_path, int(tmdb), preset, source="person"
            )
        if quality_profile_id or root_folder_id:
            lists.mass_edit_media(
                db_path,
                [f"series:{int(tmdb)}"],
                quality_profile_id=quality_profile_id or lists._UNSET,
                root_folder_id=root_folder_id or lists._UNSET,
            )
    if tag_id:
        existing_tags = [t["id"] for t in lists.get_media_tags(db_path, kind, int(tmdb))]
        if int(tag_id) not in existing_tags:
            lists.set_media_tags(
                db_path, kind, int(tmdb), [*existing_tags, int(tag_id)]
            )


def _import_credit(
    db_path: str | Path,
    config: Any,
    client: TmdbClient,
    credit: dict[str, Any],
    *,
    person_name: str,
    quality_profile_id: int | None = None,
    root_folder_id: int | None = None,
    tag_id: int | None = None,
    monitor_new: bool = True,
    series_monitor_mode: str = "all",
    rules: quality_gate.Rules | None = None,
) -> tuple[str | None, list[str], str | None]:
    """Da de alta una película o serie proveniente de una persona.

    Devuelve `(tipo, claves, motivo_de_filtro)`. Si el título no supera el
    filtro de calidad no se escribe nada y el motivo viaja a la interfaz.
    """
    tmdb = int(credit["tmdb"])
    kind = credit["kind"]
    rules = rules or quality_gate.load(db_path)
    if kind == "movie":
        try:
            raw = client.movie_details(tmdb)
            item = movie_item(raw) or dict(credit)
        except Exception:
            item = dict(credit)
        decision = quality_gate.evaluate(item, kind="movie", rules=rules)
        if not decision.allowed:
            return (
                None,
                [],
                quality_gate.rejection_message(
                    str(item.get("title") or credit.get("title") or tmdb),
                    decision,
                    rules,
                ),
            )
        try:
            item["aliases"] = client.alternative_titles("movie", tmdb)
        except Exception:
            pass
        upsert_movies(db_path, [item], source="tmdb", origin="person")
        key = f"movie:tmdb:{tmdb}"
        if monitor_new:
            with closing(connect(db_path)) as conn:
                monitor_if_not_in_arr(conn, [key], source="person")
                conn.commit()
        _apply_media_defaults(
            db_path,
            kind="movie",
            tmdb=tmdb,
            origin_detail=person_name,
            quality_profile_id=quality_profile_id,
            root_folder_id=root_folder_id,
            tag_id=tag_id,
            monitor_new=monitor_new,
        )
        return "movie", [key], None

    raw_tv = client.tv_details(tmdb)
    series = tv_item(raw_tv) or dict(credit)
    decision = quality_gate.evaluate(series, kind="series", rules=rules)
    if not decision.allowed:
        return (
            None,
            [],
            quality_gate.rejection_message(
                str(series.get("title") or credit.get("title") or tmdb),
                decision,
                rules,
            ),
        )
    try:
        series["aliases"] = client.alternative_titles("series", tmdb)
    except Exception:
        pass
    seasons = sorted(
        {
            int(s.get("season_number") or 0)
            for s in (raw_tv.get("seasons") or [])
            if int(s.get("season_number") or 0) > 0
        }
    )
    keys: list[str] = []
    for snum in seasons:
        payload = client.season_details(tmdb, snum)
        episodes = episode_items(snum, payload)
        if not episodes:
            continue
        upsert_episodes(
            db_path, series, episodes, source="tmdb", origin="person"
        )
        keys.extend(
            f"series:tmdb:{tmdb}:{snum}:{int(ep['episode'])}" for ep in episodes
        )
    if not keys:
        return None, [], None
    _apply_media_defaults(
        db_path,
        kind="series",
        tmdb=tmdb,
        origin_detail=person_name,
        quality_profile_id=quality_profile_id,
        root_folder_id=root_folder_id,
        tag_id=tag_id,
        monitor_new=monitor_new,
        series_monitor_mode=series_monitor_mode,
    )
    return "series", keys, None


def sync_person(
    db_path: str | Path,
    config: Any,
    tmdb_id: int,
    *,
    tmdb_client: TmdbClient | None = None,
    ctx: Any = None,
) -> dict[str, Any]:
    spec = get_monitored_person(db_path, int(tmdb_id))
    if spec is None:
        raise ValueError(f"persona {tmdb_id} no monitorizada")
    client = _client(config, tmdb_client)
    raw = _fetch_person_raw(config, int(tmdb_id), ttl=0.0, tmdb_client=client)
    person = person_item(raw)
    person_name = (person or {}).get("name") or spec["name"]
    credits = person_credit_items(raw.get("combined_credits") or {})

    candidates = [
        c
        for c in credits
        if credit_matches_filters(
            c,
            media_scope=spec["media_scope"],
            role_scope=spec["role_scope"],
            import_mode=spec["import_mode"],
            exclude_talk_shows=spec["exclude_talk_shows"],
        )
    ]

    with closing(connect(db_path)) as conn:
        existing_movies = {
            int(r["tmdb"])
            for r in conn.execute(
                "SELECT tmdb FROM media_items WHERE kind='movie' AND tmdb IS NOT NULL"
            ).fetchall()
        }
        existing_series = {
            int(r["tmdb"])
            for r in conn.execute(
                "SELECT DISTINCT tmdb FROM media_items WHERE kind='series' AND tmdb IS NOT NULL"
            ).fetchall()
        }

    missing = [
        c
        for c in candidates
        if (c["kind"] == "movie" and int(c["tmdb"]) not in existing_movies)
        or (c["kind"] == "series" and int(c["tmdb"]) not in existing_series)
    ]

    added_movies = 0
    added_series = 0
    keys: list[str] = []
    errors: list[str] = []
    filtered: list[str] = []
    rules = quality_gate.load(db_path)
    total = len(missing)

    for idx, credit in enumerate(missing):
        if ctx is not None:
            ctx.check()
            ctx.report(
                f"{person_name}: {idx + 1}/{total} {credit['title']}",
                progress=min(0.95, 0.1 + 0.8 * (idx / max(1, total))),
            )
        try:
            kind_added, new_keys, rejected = _import_credit(
                db_path,
                config,
                client,
                credit,
                person_name=person_name,
                quality_profile_id=spec.get("quality_profile_id"),
                root_folder_id=spec.get("root_folder_id"),
                tag_id=spec.get("tag_id"),
                monitor_new=spec["monitor_new"],
                series_monitor_mode=spec.get("series_monitor_mode") or "all",
                rules=rules,
            )
            if rejected:
                filtered.append(rejected)
                continue
            if kind_added == "movie":
                added_movies += 1
            elif kind_added == "series":
                added_series += 1
            keys.extend(new_keys)
        except Exception as exc:
            errors.append(f"{credit.get('title')}: {str(exc)[:140]}")

    status_txt = (
        f"OK ({added_movies} pel., {added_series} ser. nuevas; "
        f"{len(candidates)} elegibles"
        + (f", {len(filtered)} filtradas" if filtered else "")
        + ")"
        if not errors
        else f"Parcial ({added_movies} pel., {added_series} ser., "
        f"{len(errors)} avisos"
        + (f", {len(filtered)} filtradas" if filtered else "")
        + ")"
    )
    with closing(connect(db_path)) as conn:
        conn.execute(
            """
            UPDATE monitored_people SET
                name = ?,
                profile_path = COALESCE(?, profile_path),
                last_sync_at = ?,
                last_status = ?,
                imported_count = imported_count + ?,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE tmdb_id = ?
            """,
            (
                person_name,
                (person or {}).get("profile_path"),
                _now_iso(),
                status_txt,
                added_movies + added_series,
                int(tmdb_id),
            ),
        )
        conn.commit()
    ondemand.invalidate_caches()
    return {
        "tmdb_id": int(tmdb_id),
        "name": person_name,
        "candidates": len(candidates),
        "missing": len(missing),
        "added_movies": added_movies,
        "added_series": added_series,
        "keys": keys,
        "errors": errors,
        "filtered": filtered,
        "status": status_txt,
    }


def sync_all_monitored_people(
    db_path: str | Path,
    config: Any,
    *,
    tmdb_client: TmdbClient | None = None,
    ctx: Any = None,
) -> dict[str, Any]:
    people = [p for p in list_monitored_people(db_path) if p.get("enabled")]
    if not people:
        return {"ran": 0, "added_movies": 0, "added_series": 0, "results": [], "errors": []}

    results: list[dict[str, Any]] = []
    errors: list[str] = []
    added_movies = 0
    added_series = 0
    for idx, spec in enumerate(people):
        if ctx is not None:
            ctx.check()
            ctx.report(
                f"sincronizando {spec['name']} ({idx + 1}/{len(people)})",
                progress=idx / max(1, len(people)),
            )
        try:
            res = sync_person(
                db_path, config, int(spec["tmdb_id"]), tmdb_client=tmdb_client
            )
            results.append(res)
            added_movies += int(res.get("added_movies") or 0)
            added_series += int(res.get("added_series") or 0)
            errors.extend(res.get("errors") or [])
        except Exception as exc:
            msg = f"{spec['name']}: {str(exc)[:160]}"
            errors.append(msg)
            with closing(connect(db_path)) as conn:
                conn.execute(
                    "UPDATE monitored_people SET last_sync_at = ?, last_status = ? WHERE tmdb_id = ?",
                    (_now_iso(), f"Error: {str(exc)[:160]}", int(spec["tmdb_id"])),
                )
                conn.commit()
    return {
        "ran": len(people),
        "added_movies": added_movies,
        "added_series": added_series,
        "results": results,
        "errors": errors,
    }


def add_person_credits(
    db_path: str | Path,
    config: Any,
    tmdb_id: int,
    *,
    media_scope: str = "both",
    role_scope: str = "all",
    action: str = "catalog",
    selected: list[dict[str, Any]] | None = None,
    tmdb_client: TmdbClient | None = None,
) -> dict[str, Any]:
    """Importa créditos concretos o filtrados desde la ficha de una persona."""
    client = _client(config, tmdb_client)
    detail = person_detail(db_path, config, tmdb_id, tmdb_client=client)
    person_name = detail["person"]["name"]
    credits = detail["credits"]

    if selected:
        wanted_keys = {
            (str(it.get("kind") or "movie"), int(it.get("tmdb") or 0))
            for it in selected
            if it.get("tmdb")
        }
        targets = [
            c for c in credits if (c["kind"], int(c["tmdb"])) in wanted_keys
        ]
    else:
        targets = [
            c
            for c in credits
            if credit_matches_filters(
                c,
                media_scope=media_scope,
                role_scope=role_scope,
                import_mode="all",
                exclude_talk_shows=True,
            )
        ]

    imported = 0
    existing = 0
    keys: list[str] = []
    errors: list[str] = []
    filtered: list[str] = []
    rules = quality_gate.load(db_path)
    monitor_new = action == "library"

    for credit in targets[:80]:
        if credit.get("in_catalog"):
            existing += 1
            if credit.get("key"):
                keys.append(str(credit["key"]))
            continue
        try:
            kind_added, new_keys, rejected = _import_credit(
                db_path,
                config,
                client,
                credit,
                person_name=person_name,
                monitor_new=monitor_new,
                series_monitor_mode="all" if monitor_new else "none",
                rules=rules,
            )
            if rejected:
                filtered.append(rejected)
                continue
            if kind_added:
                imported += 1
                keys.extend(new_keys)
        except Exception as exc:
            errors.append(f"{credit.get('title')}: {str(exc)[:140]}")

    ondemand.invalidate_caches()
    return {
        "tmdb_id": int(tmdb_id),
        "name": person_name,
        "imported": imported,
        "existing": existing,
        "keys": keys,
        "errors": errors,
        "filtered": filtered,
    }
