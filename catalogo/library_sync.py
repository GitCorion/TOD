"""Reconstruye `library_files` desde las API de Radarr y Sonarr."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

from .db import connect


def _file_path(base: str | None, relative: str | None) -> str | None:
    if not relative:
        return None
    path = Path(relative)
    if path.is_absolute():
        return str(path)
    if not base:
        return None
    return str(Path(base) / path)


def _movie_entry(movie: dict) -> tuple | None:
    if not movie.get("hasFile"):
        return None
    tmdb = int(movie.get("tmdbId") or 0)
    movie_file = movie.get("movieFile") or {}
    path = movie_file.get("path") or _file_path(
        movie.get("path"), movie_file.get("relativePath")
    )
    if not tmdb or not path:
        return None
    return (
        "movie",
        tmdb,
        0,
        0,
        str(path),
        int(movie_file.get("size") or 0),
        "radarr",
    )


def _series_entries(series: dict, sonarr) -> list[tuple]:
    tmdb = int(series.get("tmdbId") or 0)
    series_id = series.get("id")
    if not tmdb or series_id is None:
        return []
    files = {
        int(item.get("id") or 0): item
        for item in sonarr.episode_files(int(series_id))
    }
    entries: list[tuple] = []
    for episode in sonarr.episodes(int(series_id)):
        if not episode.get("hasFile"):
            continue
        file_id = int(episode.get("episodeFileId") or 0)
        item = files.get(file_id)
        if item is None:
            continue
        path = item.get("path") or _file_path(
            series.get("path"), item.get("relativePath")
        )
        if not path:
            continue
        season = int(episode.get("seasonNumber") or 0)
        number = int(episode.get("episodeNumber") or 0)
        if number <= 0:
            continue
        entries.append(
            (
                "series",
                tmdb,
                season,
                number,
                str(path),
                int(item.get("size") or 0),
                "sonarr",
            )
        )
    return entries


def sync_movie_file(
    db_path, movie: dict | None, *, tmdb: int | None = None
) -> dict:
    """Sincroniza `library_files` para una sola película de Radarr."""
    resolved_tmdb = int((movie or {}).get("tmdbId") or tmdb or 0)
    if not resolved_tmdb:
        return {"ok": False, "tmdb": 0, "has_file": False, "path": None}
    entry = _movie_entry(movie) if movie is not None else None
    with closing(connect(db_path)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "DELETE FROM library_files "
            "WHERE kind = 'movie' AND tmdb = ? AND source = 'radarr'",
            (resolved_tmdb,),
        )
        if entry is not None:
            db.execute(
                """
                INSERT OR REPLACE INTO library_files(
                    kind, tmdb, season, episode, path, size_bytes, source
                ) VALUES(?,?,?,?,?,?,?)
                """,
                entry,
            )
        db.commit()
    return {
        "ok": True,
        "tmdb": resolved_tmdb,
        "has_file": entry is not None,
        "path": entry[4] if entry is not None else None,
    }


def sync_series_files(
    db_path, sonarr, series: dict | None, *, tmdb: int | None = None
) -> dict:
    """Sincroniza `library_files` para una sola serie de Sonarr."""
    resolved_tmdb = int((series or {}).get("tmdbId") or tmdb or 0)
    if not resolved_tmdb:
        return {"ok": False, "tmdb": 0, "episodes": 0}
    entries: list[tuple] = []
    if series is not None and sonarr is not None:
        entries = _series_entries(series, sonarr)
    with closing(connect(db_path)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "DELETE FROM library_files "
            "WHERE kind = 'series' AND tmdb = ? AND source = 'sonarr'",
            (resolved_tmdb,),
        )
        if entries:
            db.executemany(
                """
                INSERT OR REPLACE INTO library_files(
                    kind, tmdb, season, episode, path, size_bytes, source
                ) VALUES(?,?,?,?,?,?,?)
                """,
                entries,
            )
        db.commit()
    return {"ok": True, "tmdb": resolved_tmdb, "episodes": len(entries)}


def sync_library(db_path, *, radarr=None, sonarr=None) -> dict:
    radarr_entries: list[tuple] = []
    sonarr_entries: list[tuple] = []
    movies = 0
    episodes = 0
    errors: list[str] = []
    radarr_ok = None
    sonarr_ok = None

    if radarr is not None:
        radarr_ok = False
        try:
            for movie in radarr.movies():
                entry = _movie_entry(movie)
                if entry is None:
                    continue
                radarr_entries.append(entry)
                movies += 1
            radarr_ok = True
        except Exception as exc:
            errors.append(f"radarr: {str(exc)[:160]}")

    if sonarr is not None:
        sonarr_ok = False
        try:
            for series in sonarr.series():
                entries = _series_entries(series, sonarr)
                sonarr_entries.extend(entries)
                episodes += len(entries)
            sonarr_ok = True
        except Exception as exc:
            errors.append(f"sonarr: {str(exc)[:160]}")

    if radarr is None and sonarr is None:
        return {
            "ok": False,
            "error": "sin Radarr/Sonarr configurados (API key)",
            "entries": 0,
        }

    # Solo se reemplaza la fuente que respondió bien. Un fallo temporal de
    # Radarr/Sonarr no debe borrar las rutas que ya conocíamos.
    with closing(connect(db_path)) as db:
        db.execute("BEGIN IMMEDIATE")
        if radarr_ok:
            db.execute("DELETE FROM library_files WHERE source = 'radarr'")
            db.executemany(
                """
                INSERT OR REPLACE INTO library_files(
                    kind, tmdb, season, episode, path, size_bytes, source
                ) VALUES(?,?,?,?,?,?,?)
                """,
                radarr_entries,
            )
        if sonarr_ok:
            db.execute("DELETE FROM library_files WHERE source = 'sonarr'")
            db.executemany(
                """
                INSERT OR REPLACE INTO library_files(
                    kind, tmdb, season, episode, path, size_bytes, source
                ) VALUES(?,?,?,?,?,?,?)
                """,
                sonarr_entries,
            )
        db.commit()
    entries = radarr_entries + sonarr_entries
    return {
        "ok": bool(radarr_ok or sonarr_ok),
        "entries": len(entries),
        "movies": movies,
        "episodes": episodes,
        "errors": errors,
    }
