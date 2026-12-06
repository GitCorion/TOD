"""Espejo de Radarr/Sonarr hacia el catálogo de TOD.

Radarr y Sonarr son la biblioteca a largo plazo; TOD es la capa de
reproducción instantánea. Este módulo copia sus altas a `media_items` para
que TOD pueda buscarlas, publicarlas como `.strm` y servirlas sin esperar a
la cola de los *arr.

No descarga ni modifica nada en Radarr/Sonarr.
"""

from __future__ import annotations

import time
from contextlib import closing
from datetime import date, datetime, timezone
from typing import Any

from .db import connect
from .search_settings import load as load_search_settings
from .title_sync import upsert_episodes, upsert_movies

# Respaldo completo: si el *arr pierde sus ficheros, TOD mantiene el
# catálogo y busca fuentes para todo lo que falte.


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _date(value: Any) -> str | None:
    text = str(value or "").strip()
    return text[:10] if len(text) >= 10 else None


def _image_url(images: Any, cover_type: str = "poster") -> str | None:
    """Devuelve el póster que ya conoce Radarr/Sonarr, sin llamar a TMDB."""
    for image in images or []:
        if not isinstance(image, dict):
            continue
        if (image.get("coverType") or "").lower() != cover_type:
            continue
        url = str(
            image.get("remoteUrl") or image.get("url") or ""
        ).strip()
        if url:
            return url
    return None


def _series_item(row: dict[str, Any]) -> dict[str, Any] | None:
    try:
        tmdb = int(row.get("tmdbId") or 0)
    except (TypeError, ValueError):
        tmdb = 0
    title = str(row.get("title") or "").strip()
    if not tmdb or not title:
        return None
    genres = row.get("genres")
    genres_str = ", ".join(str(g).strip() for g in genres if g) if isinstance(genres, list) else (str(genres) if genres else None)
    runtime = int(row.get("runtime") or 0)
    raw_type = str(row.get("seriesType") or "standard").lower()
    series_type = raw_type if raw_type in ("standard", "daily", "anime") else "standard"
    return {
        "tmdb": tmdb,
        "title": title,
        "year": row.get("year"),
        "original_title": row.get("originalTitle"),
        "overview": row.get("overview"),
        "poster_path": _image_url(row.get("images")),
        "backdrop_path": _image_url(row.get("images"), "fanart"),
        "vote_average": None,
        "popularity": None,
        "runtime_seconds": runtime * 60 if runtime > 0 else None,
        "genres": genres_str or None,
        "imdb_id": row.get("imdbId") or None,
        "certification": row.get("certification") or None,
        "network_studio": row.get("network") or None,
        "series_status": row.get("status") or None,
        "series_type": series_type,
        "is_anime": 1 if series_type == "anime" else 0,
        "arr_profile_id": row.get("qualityProfileId"),
    }


def _queue_ids(client, kind: str) -> tuple[set[int], bool]:
    """IDs con descarga activa en el *arr; `ok` distingue vacío de fallo."""
    queue = getattr(client, "queue", None)
    if not callable(queue):
        return set(), False
    try:
        data = queue()
    except Exception:
        return set(), False
    records = data.get("records") if isinstance(data, dict) else data
    ids: set[int] = set()
    for record in records or []:
        try:
            value = (
                record.get("movieId") if kind == "radarr"
                else record.get("episodeId")
            )
            if value:
                ids.add(int(value))
        except (TypeError, ValueError):
            continue
    return ids, True


def _movie_item(row: dict[str, Any]) -> dict[str, Any] | None:
    try:
        tmdb = int(row.get("tmdbId") or 0)
    except (TypeError, ValueError):
        tmdb = 0
    title = str(row.get("title") or "").strip()
    if not tmdb or not title:
        return None
    runtime = int(row.get("runtime") or 0)
    genres = row.get("genres")
    genres_str = ", ".join(str(g).strip() for g in genres if g) if isinstance(genres, list) else (str(genres) if genres else None)
    min_avail_raw = str(row.get("minimumAvailability") or "").lower()
    min_avail = {
        "announced": "announced",
        "incinemas": "in_cinemas",
        "in_cinemas": "in_cinemas",
        "released": "released",
    }.get(min_avail_raw, "released")
    return {
        "tmdb": tmdb,
        "title": title,
        "year": row.get("year"),
        "release_date": _date(
            row.get("digitalRelease")
            or row.get("physicalRelease")
            or row.get("inCinemas")
        ),
        "original_title": row.get("originalTitle"),
        "overview": row.get("overview"),
        "poster_path": _image_url(row.get("images")),
        "backdrop_path": _image_url(row.get("images"), "fanart"),
        "vote_average": None,
        "popularity": row.get("popularity"),
        "runtime_seconds": runtime * 60 if runtime > 0 else None,
        "genres": genres_str or None,
        "imdb_id": row.get("imdbId") or None,
        "certification": row.get("certification") or None,
        "network_studio": row.get("studio") or None,
        "in_cinemas_date": _date(row.get("inCinemas")),
        "digital_release_date": _date(row.get("digitalRelease")),
        "physical_release_date": _date(row.get("physicalRelease")),
        "minimum_availability": min_avail,
        "arr_profile_id": row.get("qualityProfileId"),
    }



def _profile_map(conn, kind: str) -> dict[int, int]:
    """Devuelve {arr_profile_id: tod_profile_id} si existe quality_profiles."""
    col = "radarr_profile_id" if kind == "radarr" else "sonarr_profile_id"
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='quality_profiles'"
        ).fetchone()
        if not exists:
            return {}
        rows = conn.execute(
            f"SELECT id, {col} FROM quality_profiles WHERE {col} IS NOT NULL"
        ).fetchall()
        return {int(r[col]): int(r["id"]) for r in rows}
    except Exception:
        return {}


def _apply_movie_mirror_state(
    conn,
    updates: list[tuple[int | None, str, int, bool, bool]],
    meta_items: dict[str, dict[str, Any]],
    fallback_keys: list[str],
    stamp: str,
) -> None:
    conn.executemany(
        """
        UPDATE media_items SET
            library_added = 1,
            library_added_at = COALESCE(library_added_at, ?),
            library_source = 'radarr',
            runtime_seconds = COALESCE(runtime_seconds, ?),
            updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        WHERE key = ?
        """,
        [(stamp, runtime, key) for runtime, key, *_rest in updates],
    )
    pmap = _profile_map(conn, "radarr")
    conn.executemany(
        """
        UPDATE media_items SET
            genres = COALESCE(?, genres),
            imdb_id = COALESCE(?, imdb_id),
            certification = COALESCE(?, certification),
            network_studio = COALESCE(?, network_studio),
            in_cinemas_date = COALESCE(?, in_cinemas_date),
            digital_release_date = COALESCE(?, digital_release_date),
            physical_release_date = COALESCE(?, physical_release_date),
            minimum_availability = COALESCE(minimum_availability, ?),
            quality_profile_id = COALESCE(quality_profile_id, ?)
        WHERE key = ?
        """,
        [
            (
                it.get("genres"),
                it.get("imdb_id"),
                it.get("certification"),
                it.get("network_studio"),
                it.get("in_cinemas_date"),
                it.get("digital_release_date"),
                it.get("physical_release_date"),
                it.get("minimum_availability") or "released",
                pmap.get(int(it["arr_profile_id"])) if it.get("arr_profile_id") else None,
                k,
            )
            for k, it in meta_items.items()
        ],
    )
    fallback_set = set(fallback_keys)
    non_fallback = [
        (key,) for _runtime, key, *_rest in updates if key not in fallback_set
    ]
    if non_fallback:
        conn.executemany(
            """
            UPDATE media_items SET monitored = 0
            WHERE kind = 'movie' AND monitored = 1
              AND monitor_source IN ('rss','tmdb','series','auto','qbit','arr_fallback')
              AND key = ?
            """,
            non_fallback,
        )
    if fallback_keys:
        conn.executemany(
            """
            UPDATE media_items SET
                monitored = 1,
                monitored_at = COALESCE(monitored_at, ?),
                monitor_source = 'arr_fallback',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE kind = 'movie'
              AND key = ?
              AND (
                  monitor_source IS NULL
                  OR monitor_source NOT IN ('manual')
              )
            """,
            [(stamp, key) for key in fallback_keys],
        )


def mirror_single_movie(
    db_path,
    radarr=None,
    *,
    movie_id: int | None = None,
    tmdb: int | None = None,
    payload: dict[str, Any] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Espeja una única película de Radarr en `media_items`."""
    stamp = now or _now()
    row: dict[str, Any] | None = None
    if radarr is not None:
        if movie_id:
            try:
                by_id = getattr(radarr, "movie_by_id", None)
                if callable(by_id):
                    row = by_id(int(movie_id))
            except Exception:
                row = None
        if row is None and tmdb:
            try:
                by_tmdb = getattr(radarr, "movie_by_tmdb", None)
                if callable(by_tmdb):
                    row = by_tmdb(int(tmdb))
            except Exception:
                row = None
    if row is None and isinstance(payload, dict):
        row = payload
    if not isinstance(row, dict):
        return {"ok": False, "reason": "sin_datos"}
    item = _movie_item(row)
    if item is None:
        return {"ok": False, "reason": "tmdb_o_titulo_faltante"}

    key = f"movie:tmdb:{item['tmdb']}"
    arr_id = int(row.get("id") or movie_id or 0)
    has_file = bool(row.get("hasFile"))
    monitored = bool(row.get("monitored", True))
    fallback_enabled = load_search_settings(db_path)["arr_fallback"]
    queue_movies, queue_ok = (
        _queue_ids(radarr, "radarr") if radarr is not None else (set(), False)
    )
    in_queue = bool(queue_ok and arr_id and arr_id in queue_movies)
    fallback_keys = (
        [key]
        if fallback_enabled and queue_ok and monitored and not has_file and not in_queue
        else []
    )
    result = upsert_movies(db_path, [item], source="radarr")
    updates = [(item.get("runtime_seconds"), key, arr_id, has_file, monitored)]
    with closing(connect(db_path)) as conn:
        _apply_movie_mirror_state(
            conn, updates, {key: item}, fallback_keys, stamp
        )
        conn.commit()
    return {
        "ok": True,
        "key": key,
        "tmdb": int(item["tmdb"]),
        "arr_id": arr_id or None,
        "has_file": has_file,
        "in_queue": in_queue,
        "monitored": monitored,
        "inserted": result.get("inserted", 0),
        "updated": result.get("updated", 0),
        "row": row,
    }


def remove_single_movie(
    db_path, tmdb: int, *, now: str | None = None
) -> dict[str, Any]:
    """Desmarca una película eliminada de Radarr y la devuelve a seguimiento."""
    stamp = now or _now()
    key = f"movie:tmdb:{int(tmdb)}"
    with closing(connect(db_path)) as conn:
        cur = conn.execute(
            """
            UPDATE media_items SET
                library_added = 0,
                library_added_at = NULL,
                library_source = NULL,
                monitored = 1,
                monitored_at = COALESCE(monitored_at, ?),
                monitor_source = 'auto',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE kind = 'movie' AND tmdb = ? AND library_added = 1
            """,
            (stamp, int(tmdb)),
        )
        conn.commit()
    return {"ok": True, "key": key, "tmdb": int(tmdb), "updated": int(cur.rowcount)}


def mirror_radarr(db_path, radarr, *, now: str | None = None) -> dict[str, Any]:
    stamp = now or _now()
    report: dict[str, Any] = {
        "seen": 0,
        "items": 0,
        "fallback": 0,
        "skipped": 0,
        "errors": [],
    }
    if radarr is None:
        return report
    try:
        rows = radarr.movies()
    except Exception as exc:
        report["errors"].append(f"radarr: {str(exc)[:180]}")
        return report

    items: list[dict[str, Any]] = []
    updates: list[tuple[int | None, str, int, bool, bool]] = []
    meta_items: dict[str, dict[str, Any]] = {}
    fallback_enabled = load_search_settings(db_path)["arr_fallback"]
    queue_movies, queue_ok = _queue_ids(radarr, "radarr")
    for row in rows:
        report["seen"] += 1
        item = _movie_item(row)
        if item is None:
            report["skipped"] += 1
            continue
        items.append(item)
        updates.append(
            (
                item.get("runtime_seconds"),
                f"movie:tmdb:{item['tmdb']}",
                int(row.get("id") or 0),
                bool(row.get("hasFile")),
                bool(row.get("monitored", True)),
            )
        )
        meta_items[f"movie:tmdb:{item['tmdb']}"] = item
    fallback_keys = [
        key for _runtime, key, movie_id, has_file, monitored in updates
        if fallback_enabled and queue_ok and monitored and not has_file
        and movie_id not in queue_movies
    ]

    if not items and rows:
        return report

    result = upsert_movies(db_path, items, source="radarr")
    report.update(
        {
            "items": len(items),
            "fallback": len(fallback_keys),
            "inserted": result.get("inserted", 0),
            "updated": result.get("updated", 0),
        }
    )
    with closing(connect(db_path)) as conn:
        conn.execute(
            "CREATE TEMP TABLE IF NOT EXISTS _arr_seen_movies "
            "(key TEXT PRIMARY KEY)"
        )
        conn.execute("DELETE FROM _arr_seen_movies")
        conn.executemany(
            "INSERT OR IGNORE INTO _arr_seen_movies(key) VALUES(?)",
            [(key,) for _runtime, key, *_rest in updates],
        )
        _apply_movie_mirror_state(
            conn, updates, meta_items, fallback_keys, stamp
        )
        # Lo que ha salido de Radarr vuelve a seguimiento por defecto.
        conn.execute(
            """
            UPDATE media_items SET
                library_added = 0,
                library_added_at = NULL,
                library_source = NULL,
                monitored = 1,
                monitored_at = COALESCE(monitored_at, ?),
                monitor_source = 'auto',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE kind = 'movie' AND library_added = 1
              AND key NOT IN (SELECT key FROM _arr_seen_movies)
            """,
            (stamp,),
        )
        conn.commit()
    return report


def _apply_series_mirror_state(
    conn,
    all_states: list[tuple[int | None, str]],
    series_meta: dict[int, dict[str, Any]],
    fallback_keys: list[str],
    stamp: str,
) -> None:
    if all_states:
        conn.executemany(
            """
            UPDATE media_items SET
                tvdb_id = COALESCE(?, tvdb_id),
                library_added = 1,
                library_added_at = COALESCE(library_added_at, ?),
                library_source = 'sonarr',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE key = ?
            """,
            [(tvdb, stamp, key) for tvdb, key in all_states],
        )
    if series_meta:
        smap = _profile_map(conn, "sonarr")
        conn.executemany(
            """
            UPDATE media_items SET
                genres = COALESCE(?, genres),
                imdb_id = COALESCE(?, imdb_id),
                certification = COALESCE(?, certification),
                network_studio = COALESCE(?, network_studio),
                series_status = COALESCE(?, series_status),
                series_type = ?,
                is_anime = ?,
                quality_profile_id = COALESCE(quality_profile_id, ?)
            WHERE kind = 'series' AND tmdb = ?
            """,
            [
                (
                    it.get("genres"),
                    it.get("imdb_id"),
                    it.get("certification"),
                    it.get("network_studio"),
                    it.get("series_status"),
                    it.get("series_type") or "standard",
                    int(it.get("is_anime") or 0),
                    smap.get(int(it["arr_profile_id"])) if it.get("arr_profile_id") else None,
                    stmdb,
                )
                for stmdb, it in series_meta.items()
            ],
        )
    fallback_set = set(fallback_keys)
    non_fallback = [
        (key,) for _tvdb, key in all_states if key not in fallback_set
    ]
    if non_fallback:
        conn.executemany(
            """
            UPDATE media_items SET monitored = 0
            WHERE kind = 'series' AND monitored = 1
              AND monitor_source IN ('rss','tmdb','series','auto','qbit','arr_fallback')
              AND key = ?
            """,
            non_fallback,
        )
    if fallback_keys:
        conn.executemany(
            """
            UPDATE media_items SET
                monitored = 1,
                monitored_at = COALESCE(monitored_at, ?),
                monitor_source = 'arr_fallback',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE kind = 'series'
              AND key = ?
              AND (
                  monitor_source IS NULL
                  OR monitor_source NOT IN ('manual')
              )
            """,
            [(stamp, key) for key in fallback_keys],
        )


def mirror_single_series(
    db_path,
    sonarr,
    *,
    series_id: int | None = None,
    tmdb: int | None = None,
    payload: dict[str, Any] | None = None,
    target_episodes: list[tuple[int, int]] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Espeja una única serie de Sonarr y sus episodios en `media_items`."""
    stamp = now or _now()
    series: dict[str, Any] | None = None
    if sonarr is not None:
        if series_id:
            try:
                by_id = getattr(sonarr, "series_by_id", None)
                if callable(by_id):
                    series = by_id(int(series_id))
            except Exception:
                series = None
        if series is None and tmdb:
            try:
                by_tmdb = getattr(sonarr, "series_by_tmdb", None)
                if callable(by_tmdb):
                    series = by_tmdb(int(tmdb))
            except Exception:
                series = None
    if series is None and isinstance(payload, dict):
        series = payload
    if not isinstance(series, dict):
        return {"ok": False, "reason": "sin_datos"}
    item = _series_item(series)
    if item is None:
        return {"ok": False, "reason": "tmdb_o_titulo_faltante"}

    arr_series_id = int(series.get("id") or series_id or 0)
    episodes: list[dict[str, Any]] = []
    if sonarr is not None and arr_series_id:
        try:
            episodes = sonarr.episodes(arr_series_id)
        except Exception:
            episodes = []
    fallback_enabled = load_search_settings(db_path)["arr_fallback"]
    queue_episodes, queue_ok = (
        _queue_ids(sonarr, "sonarr") if sonarr is not None else (set(), False)
    )
    series_monitored = bool(series.get("monitored", True))
    tvdb_val = int(series.get("tvdbId") or 0) or None

    ep_payload: list[dict[str, Any]] = []
    all_states: list[tuple[int | None, str]] = []
    fallback_keys: list[str] = []
    target_set = set(target_episodes or [])
    keys: list[str] = []

    for episode in episodes:
        try:
            season = int(episode.get("seasonNumber") or 0)
            number = int(episode.get("episodeNumber") or 0)
        except (TypeError, ValueError):
            continue
        if season < 1 or number < 1:
            continue
        episode_key = f"series:tmdb:{item['tmdb']}:{season}:{number}"
        episode_id = int(episode.get("id") or 0)
        has_file = bool(episode.get("hasFile") or episode.get("episodeFileId"))
        episode_monitored = bool(episode.get("monitored", True))
        if (
            fallback_enabled
            and queue_ok
            and series_monitored
            and episode_monitored
            and not has_file
            and episode_id not in queue_episodes
        ):
            fallback_keys.append(episode_key)
        ep_rt = int(episode.get("runtime") or 0)
        ep_payload.append(
            {
                "season": season,
                "episode": number,
                "name": episode.get("title"),
                "air_date": _date(episode.get("airDate")),
                "overview": episode.get("overview"),
                "runtime_seconds": (ep_rt * 60 if ep_rt > 0 else item.get("runtime_seconds")),
            }
        )
        all_states.append((tvdb_val, episode_key))
        if not target_set or (season, number) in target_set:
            keys.append(episode_key)

    result: dict[str, Any] = {"inserted": 0, "updated": 0, "skipped": 0}
    if ep_payload:
        result = upsert_episodes(db_path, item, ep_payload, source="sonarr")
    with closing(connect(db_path)) as conn:
        _apply_series_mirror_state(
            conn, all_states, {int(item["tmdb"]): item}, fallback_keys, stamp
        )
        conn.commit()
    return {
        "ok": True,
        "tmdb": int(item["tmdb"]),
        "arr_id": arr_series_id or None,
        "episodes": len(ep_payload),
        "keys": keys,
        "inserted": int(result.get("inserted") or 0),
        "updated": int(result.get("updated") or 0),
        "row": series,
    }


def remove_single_series(
    db_path, tmdb: int, *, now: str | None = None
) -> dict[str, Any]:
    """Desmarca una serie eliminada de Sonarr y la devuelve a seguimiento."""
    stamp = now or _now()
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT key FROM media_items "
            "WHERE kind = 'series' AND tmdb = ? AND library_added = 1",
            (int(tmdb),),
        ).fetchall()
        cur = conn.execute(
            """
            UPDATE media_items SET
                library_added = 0,
                library_added_at = NULL,
                library_source = NULL,
                monitored = 1,
                monitored_at = COALESCE(monitored_at, ?),
                monitor_source = 'auto',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE kind = 'series' AND tmdb = ? AND library_added = 1
            """,
            (stamp, int(tmdb)),
        )
        conn.commit()
    return {
        "ok": True,
        "tmdb": int(tmdb),
        "keys": [str(r["key"]) for r in rows],
        "updated": int(cur.rowcount),
    }


def mirror_sonarr(db_path, sonarr, *, now: str | None = None) -> dict[str, Any]:
    stamp = now or _now()
    report: dict[str, Any] = {
        "seen": 0,
        "series": 0,
        "episodes": 0,
        "fallback": 0,
        "inserted": 0,
        "updated": 0,
        "skipped": 0,
        "errors": [],
    }
    if sonarr is None:
        return report
    try:
        rows = sonarr.series()
    except Exception as exc:
        report["errors"].append(f"sonarr: {str(exc)[:180]}")
        return report

    all_states: list[tuple[int | None, str]] = []
    seen_series: set[int] = set()
    series_meta: dict[int, dict[str, Any]] = {}
    complete_series: set[int] = set()
    fallback_keys: list[str] = []
    fallback_pairs: list[tuple[str, str]] = []
    fallback_enabled = load_search_settings(db_path)["arr_fallback"]
    queue_episodes, queue_ok = _queue_ids(sonarr, "sonarr")
    for series in rows:
        report["seen"] += 1
        item = _series_item(series)
        if item is None:
            report["skipped"] += 1
            continue
        seen_series.add(int(item["tmdb"]))
        series_meta[int(item["tmdb"])] = item
        series_monitored = bool(series.get("monitored", True))
        try:
            episodes = sonarr.episodes(int(series.get("id") or 0))
        except Exception as exc:
            report["errors"].append(
                f"sonarr {item['title']}: {str(exc)[:150]}"
            )
            continue
        payload: list[dict[str, Any]] = []
        for episode in episodes:
            try:
                season = int(episode.get("seasonNumber") or 0)
                number = int(episode.get("episodeNumber") or 0)
            except (TypeError, ValueError):
                continue
            if season < 1 or number < 1:
                continue
            episode_id = int(episode.get("id") or 0)
            has_file = bool(
                episode.get("hasFile") or episode.get("episodeFileId")
            )
            episode_monitored = bool(episode.get("monitored", True))
            episode_key = (
                f"series:tmdb:{item['tmdb']}:{season}:{number}"
            )
            if (
                fallback_enabled
                and queue_ok
                and series_monitored
                and episode_monitored
                and not has_file
                and episode_id not in queue_episodes
            ):
                fallback_pairs.append(
                    (_date(episode.get("airDate")) or "", episode_key)
                )
            ep_rt = int(episode.get("runtime") or 0)
            payload.append(
                {
                    "season": season,
                    "episode": number,
                    "name": episode.get("title"),
                    "air_date": _date(episode.get("airDate")),
                    "overview": episode.get("overview"),
                    "runtime_seconds": (ep_rt * 60 if ep_rt > 0 else item.get("runtime_seconds")),
                }
            )
            all_states.append(
                (
                    int(series.get("tvdbId") or 0) or None,
                    episode_key,
                )
            )
        if not payload:
            report["skipped"] += 1
            complete_series.add(int(item["tmdb"]))
            continue
        try:
            result = upsert_episodes(
                db_path, item, payload, source="sonarr"
            )
        except Exception as exc:
            report["errors"].append(
                f"sonarr {item['title']}: {str(exc)[:150]}"
            )
            continue
        complete_series.add(int(item["tmdb"]))
        report["series"] += 1
        report["episodes"] += len(payload)
        report["inserted"] += int(result.get("inserted") or 0)
        report["updated"] += int(result.get("updated") or 0)
        report["skipped"] += int(result.get("skipped") or 0)
        # Sonarr puede devolver cientos de series; no saturar su API.
        time.sleep(0.02)
    fallback_keys = [key for _date_value, key in fallback_pairs]
    report["fallback"] = len(fallback_keys)
    if not seen_series and rows:
        return report
    with closing(connect(db_path)) as conn:
        conn.execute(
            "CREATE TEMP TABLE IF NOT EXISTS _arr_seen_episodes "
            "(key TEXT PRIMARY KEY)"
        )
        conn.execute(
            "CREATE TEMP TABLE IF NOT EXISTS _arr_seen_series "
            "(tmdb INTEGER PRIMARY KEY)"
        )
        conn.execute(
            "CREATE TEMP TABLE IF NOT EXISTS _arr_complete_series "
            "(tmdb INTEGER PRIMARY KEY)"
        )
        for table in (
            "_arr_seen_episodes",
            "_arr_seen_series",
            "_arr_complete_series",
        ):
            conn.execute(f"DELETE FROM {table}")
        if all_states:
            conn.executemany(
                "INSERT OR IGNORE INTO _arr_seen_episodes(key) VALUES(?)",
                [(key,) for _tvdb, key in all_states],
            )
        if seen_series:
            conn.executemany(
                "INSERT OR IGNORE INTO _arr_seen_series(tmdb) VALUES(?)",
                [(tmdb,) for tmdb in seen_series],
            )
        if complete_series:
            conn.executemany(
                "INSERT OR IGNORE INTO _arr_complete_series(tmdb) VALUES(?)",
                [(tmdb,) for tmdb in complete_series],
            )
        _apply_series_mirror_state(
            conn, all_states, series_meta, fallback_keys, stamp
        )
        # Episodios/series que han salido de Sonarr vuelven a seguimiento.
        conn.execute(
            """
            UPDATE media_items SET
                library_added = 0,
                library_added_at = NULL,
                library_source = NULL,
                monitored = 1,
                monitored_at = COALESCE(monitored_at, ?),
                monitor_source = 'auto',
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE kind = 'series' AND library_added = 1
              AND (
                  tmdb NOT IN (SELECT tmdb FROM _arr_seen_series)
                  OR (
                      tmdb IN (SELECT tmdb FROM _arr_complete_series)
                      AND key NOT IN (SELECT key FROM _arr_seen_episodes)
                  )
              )
            """,
            (stamp,),
        )
        conn.commit()
    return report


def mirror_library(
    db_path, radarr=None, sonarr=None, *, now: str | None = None
) -> dict[str, Any]:
    return {
        "radarr": mirror_radarr(db_path, radarr, now=now),
        "sonarr": mirror_sonarr(db_path, sonarr, now=now),
    }


def pending_publish_keys(
    db_path,
    root,
    *,
    limit: int = 100,
) -> list[str]:
    """Títulos con fichero de biblioteca que aún no tienen `.strm`."""
    from . import strm_inventory

    published = strm_inventory.inventory(root)["keys"]
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT m.key
            FROM media_items m
            JOIN library_files lf
              ON lf.kind = m.kind AND lf.tmdb = m.tmdb
             AND (
                 m.kind = 'movie'
                 OR (lf.season = m.season AND lf.episode = m.episode)
             )
            WHERE m.library_added = 1
            ORDER BY m.id DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
    return [str(row["key"]) for row in rows if str(row["key"]) not in published]


def pending_source_keys(
    db_path,
    *,
    limit: int = 25,
    today: str | None = None,
) -> list[tuple[str, str]]:
    """Títulos espejados sin fuente viva y sin fichero local.

    Son los que hay que buscar en Prowlarr/Jackett para poder publicar su
    `.strm`. Se limita el lote para no bloquear la cola.
    """
    current = today or date.today().isoformat()
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT m.key, m.kind, m.tmdb
            FROM media_items m
            WHERE NOT EXISTS (
                  SELECT 1 FROM releases r
                  WHERE r.asset_id = m.id
                    AND r.health = 'alive'
                    AND COALESCE(r.seeders, 0) > 0
              )
              AND NOT EXISTS (
                  SELECT 1 FROM torrent_files f
                  WHERE f.asset_id = m.id
                    AND f.state IN ('ready', 'archived', 'seeding', 'complete')
              )
              AND NOT EXISTS (
                  SELECT 1 FROM library_files lf
                  WHERE lf.kind = m.kind AND lf.tmdb = m.tmdb
                    AND (
                        m.kind = 'movie'
                        OR (lf.season = m.season AND lf.episode = m.episode)
                    )
              )
              AND (m.release_date IS NULL OR m.release_date <= ?)
              AND (m.air_date IS NULL OR m.air_date <= ?)
              AND (
                  m.monitor_last_search_at IS NULL
                  OR m.monitor_last_search_at <= datetime('now', '-1 day')
              )
            ORDER BY COALESCE(m.library_added_at, '') DESC,
                     COALESCE(m.popularity, 0) DESC, m.id DESC
            LIMIT ?
            """,
            (current, current, max(1, int(limit)) * 10),
        ).fetchall()
    result: list[tuple[str, str]] = []
    per_series: dict[int, int] = {}
    for row in rows:
        kind = str(row["kind"])
        tmdb = int(row["tmdb"] or 0)
        if kind == "series" and tmdb:
            # No gastar el lote entero en 20 episodios de la misma serie.
            if per_series.get(tmdb, 0) >= 2:
                continue
            per_series[tmdb] = per_series.get(tmdb, 0) + 1
        result.append((str(row["key"]), kind))
        if len(result) >= max(1, int(limit)):
            break
    return result
