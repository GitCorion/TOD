"""Sync de solo lectura de qBittorrent + dedup Radarr/Sonarr.

Reglas:
  - Nunca llama a endpoints mutantes de qBittorrent.
  - `torrents/info` se lee una sola vez.
  - `torrents/files` solo para categorías propias, completos o ya mapeados.
  - Los Radarr en cola al 0% no se tocan.
  - El dedup solo reutiliza torrents con progress == 1 y fichero existente.
"""

from __future__ import annotations

import os
import re
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .db import connect
from .qbittorrent import QbittorrentClient
from .title_sync import monitor_if_not_in_arr

VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".avi", ".ts", ".webm", ".mov"}
SXXEYY = re.compile(r"(?i)\bS(\d{1,2})E(\d{1,3})\b")
XXYY = re.compile(r"(?i)\b(\d{1,2})x(\d{2,3})\b")
ONDEMAND_CATEGORIES = {"ondemand", "catalogo"}


@dataclass
class SyncReport:
    torrents_seen: int = 0
    torrents_written: int = 0
    files_fetched: int = 0
    files_written: int = 0
    media_created: int = 0
    media_linked: int = 0
    torrents_removed: int = 0
    reseed_required: int = 0
    missing_files: int = 0
    errors: list[str] = field(default_factory=list)
    by_category: dict[str, int] = field(default_factory=dict)
    # Títulos del *arr con descarga en curso, para publicar su .strm.
    arr_keys: set[str] = field(default_factory=set)
    # Títulos del *arr ya completados; su .strm de TOD se puede podar.
    arr_done_keys: set[str] = field(default_factory=set)
    # Títulos que perdieron copia local/torrent; se poda su .strm si no quedan fuentes.
    lost_keys: set[str] = field(default_factory=set)
    # Títulos cuyo fichero cambió de ruta/estado: hay que reescribir su .strm directo.
    changed_keys: set[str] = field(default_factory=set)
    dry_run: bool = False

    def public(self) -> dict[str, Any]:
        return {
            "torrents_seen": self.torrents_seen,
            "torrents_written": self.torrents_written,
            "files_fetched": self.files_fetched,
            "files_written": self.files_written,
            "media_created": self.media_created,
            "media_linked": self.media_linked,
            "torrents_removed": self.torrents_removed,
            "reseed_required": self.reseed_required,
            "missing_files": self.missing_files,
            "by_category": dict(sorted(self.by_category.items())),
            "arr_keys": sorted(self.arr_keys)[:200],
            "arr_done_keys": sorted(self.arr_done_keys)[:200],
            "lost_keys": sorted(self.lost_keys)[:200],
            "changed_keys": sorted(self.changed_keys)[:200],
            "errors": self.errors[:20],
            "dry_run": self.dry_run,
        }


def _record_lost_asset(conn, report: SyncReport, asset_id: int | None) -> None:
    if asset_id is None:
        return
    row = conn.execute(
        "SELECT key FROM media_items WHERE id = ?", (int(asset_id),)
    ).fetchone()
    if row and row["key"]:
        report.lost_keys.add(str(row["key"]))


def _iso_from_epoch(value: Any) -> str | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return datetime.fromtimestamp(number, tz=timezone.utc).isoformat()


def _archive_roots(value: str | tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if not value:
        return ("/mnt/library",)
    if isinstance(value, (tuple, list, set)):
        roots = tuple(str(item) for item in value if item)
        return roots or ("/mnt/library",)
    return (str(value),)


def _in_archive(path: str, value: str | tuple[str, ...] | list[str] | None) -> bool:
    return any(path.startswith(root) for root in _archive_roots(value))


def _storage_for(
    path: str | None,
    archive_root: str | tuple[str, ...] | list[str] | None = None,
) -> str:
    if not path:
        return "NONE"
    if _in_archive(path, archive_root):
        return "1FICHIER"
    if path.startswith(("/mnt/multimedia", "/mnt/descargas", "/mnt/cache")):
        return "LOCAL_DISK"
    return "NONE"


def _file_exists(
    path: str | None,
    archive_root: str | tuple[str, ...] | list[str] | None,
    check_exists: bool,
    *,
    trust_archive: bool = True,
) -> bool:
    """Existencia según qBittorrent, sin hacer stat en la biblioteca del *arr.

    `check_exists` solo comprueba rutas locales. Las rutas de archivo las
    mantiene Radarr/Sonarr; recorrerlas por red duplicaría su trabajo.
    """
    if not path:
        return False
    if _in_archive(path, archive_root):
        # Mientras se mueve no se puede dar por archivado todavía.
        return bool(trust_archive)
    if not check_exists:
        return True
    return Path(path).is_file()


def _normalize_storage(conn, archive_root) -> None:
    """Corrige filas antiguas sin tocar el disco.

    Reclasifica según la ruta: archivo (`library_path`) o descarga local
    (`local_path`). Así una fila antigua guardada como local pero situada en
    `/mnt/fichier` deja de comprobarse por red.
    """
    rows = conn.execute(
        "SELECT id, local_path, library_path, storage_location "
        "FROM torrent_files"
    ).fetchall()
    for row in rows:
        local_path = row["local_path"]
        library_path = row["library_path"]
        if not local_path and not library_path:
            continue
        if local_path and library_path:
            # Nunca se pierde la copia de archivo si existe.
            if _in_archive(library_path, archive_root):
                local, library = None, library_path
                storage = "1FICHIER"
            elif _in_archive(local_path, archive_root):
                local, library = local_path, None
                storage = "1FICHIER"
            else:
                local, library = local_path, library_path
                storage = _storage_for(library_path, archive_root)
        else:
            path = local_path or library_path
            storage = _storage_for(path, archive_root)
            if storage == "1FICHIER":
                local, library = None, path
            elif storage == "LOCAL_DISK":
                local, library = path, None
            else:
                local, library = local_path, library_path
        if (
            local == local_path
            and library == library_path
            and storage == row["storage_location"]
        ):
            continue
        conn.execute(
            "UPDATE torrent_files SET local_path=?, library_path=?, "
            "storage_location=? WHERE id=?",
            (local, library, storage, int(row["id"])),
        )


def _qbit_state_to_db(state: str | None, progress: float) -> str:
    text = (state or "").lower()
    if "error" in text or "missing" in text:
        return "error"
    if text.startswith("paused") or text.startswith("stopped"):
        return "paused"
    if progress >= 1:
        return "seeding" if text.endswith("up") or "upload" in text else "complete"
    if "up" in text and progress >= 1:
        return "seeding"
    if "dl" in text or "download" in text or "meta" in text:
        return "downloading"
    if "check" in text or "queued" in text:
        return "waiting"
    return "downloading" if progress < 1 else "seeding"


def _seed_started_at(torrent: dict, now: datetime) -> str | None:
    try:
        seconds = int(torrent.get("seeding_time") or 0)
    except (TypeError, ValueError):
        seconds = 0
    if seconds <= 0:
        return None
    return (now - timedelta(seconds=seconds)).isoformat()


def _base_path(torrent: dict, progress: float) -> str | None:
    if progress >= 1:
        return torrent.get("save_path") or torrent.get("content_path")
    return (
        torrent.get("download_path")
        or torrent.get("save_path")
        or os.path.dirname(torrent.get("content_path") or "")
        or None
    )


def _episode_from_name(name: str) -> tuple[int, int] | None:
    match = SXXEYY.search(name) or XXYY.search(name)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _video(files: list[dict]) -> list[dict]:
    return [
        item for item in files
        if Path(item.get("name") or "").suffix.lower() in VIDEO_EXT
    ]


def _main_video(files: list[dict]) -> dict | None:
    videos = _video(files)
    if not videos:
        return None
    return max(videos, key=lambda item: int(item.get("size") or 0))


def _series_episodes(conn, *, tmdb: int, tvdb: int) -> dict[tuple[int, int], int]:
    """(temporada, episodio) -> id de las fichas de una serie."""
    if tmdb:
        rows = conn.execute(
            "SELECT id, season, episode FROM media_items "
            "WHERE kind='series' AND (tmdb=? OR tvdb_id=?)",
            (int(tmdb), int(tvdb or 0)),
        ).fetchall()
    elif tvdb:
        rows = conn.execute(
            "SELECT id, season, episode FROM media_items "
            "WHERE kind='series' AND tvdb_id=?",
            (int(tvdb),),
        ).fetchall()
    else:
        return {}
    return {
        (int(row["season"]), int(row["episode"])): int(row["id"])
        for row in rows
        if row["season"] is not None and row["episode"] is not None
    }


def _pack_episode_map(conn, direct) -> dict[tuple[int, int], int]:
    """Episodios de la serie para un pack descargado por TOD.

    `prepare_download` solo enlaza el capítulo pedido. Cuando el pack lo
    descarga Sonarr, su historial aporta el resto; si lo descarga TOD no hay
    historial y el pack se mapea por los `SxxEyy` del nombre del fichero
    contra las fichas locales de la misma serie.
    """
    if direct is None or direct["kind"] != "series" or not direct["is_pack"]:
        return {}
    return _series_episodes(
        conn,
        tmdb=int(direct["tmdb"] or 0),
        tvdb=int(direct["tvdb_id"] or 0),
    )


def relink_pack_files(conn, *, report: SyncReport | None = None) -> int:
    """Completa el mapeo de packs con ficheros ya descargados.

    Los ficheros de un pack que no son el capítulo pedido nacen con
    `asset_id` nulo. Se emparejan aquí por `SxxEyy`, sin volver a pedir la
    lista a qBittorrent, para que el puente publique todos los episodios.
    """
    rows = conn.execute(
        """
        SELECT f.id AS file_id, f.rel_path,
               m.kind, m.tmdb, m.tvdb_id, m.season
        FROM torrent_files f
        JOIN torrents t ON t.id = f.torrent_id
        JOIN releases r ON r.id = t.release_id
        JOIN media_items m ON m.id = r.asset_id
        WHERE t.category IN ('ondemand', 'catalogo')
          AND r.is_pack = 1
          AND m.kind = 'series'
          AND f.asset_id IS NULL
        """
    ).fetchall()
    cache: dict[tuple[int, int], dict[tuple[int, int], int]] = {}
    linked = 0
    for row in rows:
        rel_path = row["rel_path"] or ""
        if Path(rel_path).suffix.lower() not in VIDEO_EXT:
            continue
        parsed = _episode_from_name(rel_path)
        if parsed is None:
            continue
        tmdb = int(row["tmdb"] or 0)
        tvdb = int(row["tvdb_id"] or 0)
        if not tmdb and not tvdb:
            continue
        cache_key = (tmdb, tvdb)
        episodes = cache.get(cache_key)
        if episodes is None:
            episodes = _series_episodes(conn, tmdb=tmdb, tvdb=tvdb)
            cache[cache_key] = episodes
        media_id = episodes.get(parsed)
        if media_id is None:
            continue
        conn.execute(
            "UPDATE torrent_files SET asset_id=?, updated_at="
            "strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
            "WHERE id = ? AND asset_id IS NULL",
            (media_id, int(row["file_id"])),
        )
        linked += 1
    if report is not None:
        report.media_linked += linked
    return linked


def radarr_index(client) -> dict[str, dict]:
    """DownloadId -> película (tmdb/título/año), vía API de Radarr."""
    result: dict[str, dict] = {}
    if client is None:
        return result
    try:
        movies = {
            int(item.get("id") or 0): item for item in client.movies()
        }
        for row in client.history_all():
            download_id = str(row.get("downloadId") or "").lower()
            if not download_id:
                continue
            movie = movies.get(int(row.get("movieId") or 0))
            if not movie:
                continue
            result[download_id] = {
                "tmdb": int(movie.get("tmdbId") or 0),
                "title": movie.get("title"),
                "year": movie.get("year"),
            }
    except Exception:
        return result
    return result


def sonarr_index(client) -> dict[str, list[dict]]:
    """DownloadId -> episodios (tmdb/tvdb/temporada/episodio), vía API."""
    result: dict[str, list[dict]] = defaultdict(list)
    if client is None:
        return dict(result)
    try:
        series_map = {
            int(item.get("id") or 0): item for item in client.series()
        }
        episode_cache: dict[int, dict[int, dict]] = {}
        for row in client.history_all():
            download_id = str(row.get("downloadId") or "").lower()
            if not download_id:
                continue
            series_id = int(row.get("seriesId") or 0)
            series = series_map.get(series_id)
            if not series:
                continue
            if series_id not in episode_cache:
                episode_cache[series_id] = {
                    int(item.get("id") or 0): item
                    for item in client.episodes(series_id)
                }
            episode = episode_cache[series_id].get(
                int(row.get("episodeId") or 0)
            )
            if not episode:
                continue
            item = {
                "tmdb": int(series.get("tmdbId") or 0),
                "tvdb": int(series.get("tvdbId") or 0),
                "season": int(episode.get("seasonNumber") or 0),
                "episode": int(episode.get("episodeNumber") or 0),
                "title": series.get("title"),
            }
            if item not in result[download_id]:
                result[download_id].append(item)
    except Exception:
        return dict(result)
    return dict(result)


def _ensure_movie(conn, tmdb: int, title: str | None, year: int | None) -> tuple[int | None, bool]:
    if not tmdb:
        return None, False
    key = f"movie:tmdb:{tmdb}"
    row = conn.execute(
        "SELECT id FROM media_items WHERE key = ?", (key,)
    ).fetchone()
    if row:
        return int(row["id"]), False
    conn.execute(
        """
        INSERT INTO media_items(key, media_id, kind, tmdb, title, year,
                                identity_status, status)
        VALUES (?, ?, 'movie', ?, ?, ?, 'ok', 'COLD')
        ON CONFLICT(key) DO UPDATE SET updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        """,
        (key, key, tmdb, title, year),
    )
    monitor_if_not_in_arr(conn, [key], source="qbit")
    return int(
        conn.execute("SELECT id FROM media_items WHERE key = ?", (key,)).fetchone()["id"]
    ), True


def _ensure_episode(
    conn,
    *,
    tmdb: int,
    tvdb: int,
    season: int,
    episode: int,
    title: str | None,
) -> tuple[int | None, bool]:
    if tmdb:
        key = f"series:tmdb:{tmdb}:{season}:{episode}"
        scheme = "ok"
    elif tvdb:
        key = f"series:tvdb:{tvdb}:{season}:{episode}"
        scheme = "needs_identity"
    else:
        return None, False
    row = conn.execute(
        "SELECT id FROM media_items WHERE key = ?", (key,)
    ).fetchone()
    if row:
        return int(row["id"]), False
    conn.execute(
        """
        INSERT INTO media_items(key, media_id, kind, tmdb, tvdb_id, season,
                                episode, title, identity_status, status)
        VALUES (?, ?, 'series', ?, ?, ?, ?, ?, ?, 'COLD')
        ON CONFLICT(key) DO UPDATE SET
            tvdb_id = COALESCE(media_items.tvdb_id, excluded.tvdb_id),
            updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
        """,
        (
            key,
            key,
            tmdb or None,
            tvdb or None,
            season,
            episode,
            title,
            scheme,
        ),
    )
    monitor_if_not_in_arr(conn, [key], source="qbit")
    return int(
        conn.execute("SELECT id FROM media_items WHERE key = ?", (key,)).fetchone()["id"]
    ), True


def _upsert_torrent(conn, torrent: dict, now: datetime) -> int:
    info_hash = (torrent.get("hash") or "").lower()
    progress = float(torrent.get("progress") or 0)
    category = torrent.get("category") or ""
    state = _qbit_state_to_db(torrent.get("state"), progress)
    existing = conn.execute(
        "SELECT id, release_id FROM torrents WHERE info_hash = ?", (info_hash,)
    ).fetchone()
    values = (
        torrent.get("tracker"),
        state,
        torrent.get("save_path"),
        torrent.get("download_path"),
        _iso_from_epoch(torrent.get("added_on")),
        _iso_from_epoch(torrent.get("completion_on")),
        _seed_started_at(torrent, now),
        int(torrent.get("uploaded") or 0),
        int(torrent.get("downloaded") or 0),
        float(torrent.get("ratio") or 0),
        now.isoformat(),
        category,
        torrent.get("state"),
        progress,
        _base_path(torrent, progress),
        torrent.get("content_path"),
        info_hash,
    )
    if existing:
        conn.execute(
            """
            UPDATE torrents SET
                tracker = ?, state = ?, save_path = ?, temp_path = ?,
                added_at = ?, completed_at = ?, seed_started_at = ?,
                uploaded = ?, downloaded = ?, ratio = ?, last_sync = ?,
                category = ?, qbit_state = ?, progress = ?, base_path = ?,
                content_path = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE info_hash = ?
            """,
            values[:-1] + (info_hash,),
        )
        return int(existing["id"])
    cur = conn.execute(
        """
        INSERT INTO torrents(info_hash, tracker, state, save_path, temp_path,
                             added_at, completed_at, seed_started_at, uploaded,
                             downloaded, ratio, last_sync, category, qbit_state,
                             progress, base_path, content_path)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (info_hash,) + values[:-1],
    )
    return int(cur.lastrowid)


def _path_candidates(
    rel_path: str,
    *,
    save_path: str | None,
    base_path: str | None,
    content_path: str | None,
    category: str,
    archive_root: str | tuple[str, ...] | list[str] | None = None,
) -> list[str]:
    candidates: list[str] = []
    if content_path:
        candidates.append(content_path)
    for base in (save_path, base_path):
        if base:
            candidates.append(str(Path(base) / rel_path))
    roots = list(_archive_roots(archive_root))
    roots.extend(
        str(Path(archive) / "descargas")
        for archive in _archive_roots(archive_root)
    )
    roots.extend([
        "/mnt/descargas/ondemand",
        "/mnt/descargas/radarr",
        "/mnt/descargas/tv-sonarr",
        "/mnt/descargas/catalogo",
        "/mnt/descargas/ondemand",
        "/mnt/cache/tmp/radarr",
        "/mnt/cache/tmp/completo",
        "/mnt/cache/tmp/ondemand",
    ])
    for root in roots:
        candidates.append(str(Path(root) / rel_path))
    return list(dict.fromkeys(candidates))


def _upsert_file(
    conn,
    *,
    torrent_id: int,
    asset_id: int | None,
    item: dict,
    base_path: str | None,
    save_path: str | None,
    complete: bool,
    cloud_uploaded_at: str | None,
    report: SyncReport,
    check_exists: bool,
    moving: bool = False,
    content_path: str | None = None,
    category: str = "",
    archive_root: str | tuple[str, ...] | list[str] | Path | None = None,
) -> int:
    file_index = int(item.get("index") or 0)
    rel_path = item.get("name") or ""
    size = int(item.get("size") or 0)
    progress = float(item.get("progress") or 0)
    # En un pack, el torrent puede estar al 80 % pero este episodio ya
    # está completo; su estado es 'ready' y se puede puentear/streamear.
    file_complete = complete or progress >= 0.999
    downloaded = int(size * progress)

    if moving:
        candidates = _path_candidates(
            rel_path,
            save_path=save_path,
            base_path=base_path,
            content_path=content_path,
            category=category,
            archive_root=archive_root,
        )
        path = next(
            (
                candidate
                for candidate in candidates
                if not _in_archive(candidate, archive_root)
                and Path(candidate).is_file()
            ),
            None,
        )
        if path is None and not check_exists:
            path = candidates[0] if candidates else None
        # Mientras se mueve, la ruta de destino puede no existir todavía.
        if path is None and save_path:
            path = str(Path(save_path) / rel_path)
        storage = _storage_for(path, archive_root)
        exists = _file_exists(
            path, archive_root, check_exists, trust_archive=False
        )
        if storage == "1FICHIER" and exists:
            local_path = None
            library_path = path
        else:
            local_path = path if exists else None
            library_path = None
        state = "archived" if storage == "1FICHIER" and exists else (
            "ready" if exists else "downloading"
        )
        # El TTL de archivo empieza cuando el move termina, no ahora.
        cloud_uploaded_at = None
    else:
        base = save_path if file_complete else base_path
        path = str(Path(base) / rel_path) if base else None
        storage = _storage_for(base, archive_root)
        exists = _file_exists(path, archive_root, check_exists)
        if file_complete and not exists and check_exists:
            report.missing_files += 1
        if storage == "1FICHIER":
            local_path = None
            library_path = path if exists else None
        else:
            local_path = path if exists else None
            library_path = None
        if file_complete and exists:
            state = "archived" if storage == "1FICHIER" else "ready"
        elif file_complete and not exists and check_exists:
            state = "missing"
            _record_lost_asset(conn, report, asset_id)
        elif progress > 0:
            state = "downloading"
        else:
            state = "unknown"
    row = conn.execute(
        "SELECT id, local_path, library_path, state FROM torrent_files "
        "WHERE torrent_id = ? AND file_index = ?",
        (torrent_id, file_index),
    ).fetchone()
    if (
        row is not None
        and asset_id is not None
        and (
            row["local_path"] != local_path
            or row["library_path"] != library_path
            or row["state"] != state
        )
    ):
        key_row = conn.execute(
            "SELECT key FROM media_items WHERE id = ?", (asset_id,)
        ).fetchone()
        if key_row is not None:
            report.changed_keys.add(str(key_row["key"]))
    values = (
        asset_id,
        rel_path,
        local_path,
        library_path,
        size,
        state,
        storage,
        downloaded,
        int(item.get("priority") or 0),
        cloud_uploaded_at,
        torrent_id,
        file_index,
    )
    if row:
        conn.execute(
            """
            UPDATE torrent_files SET
                asset_id = COALESCE(?, asset_id), rel_path = ?, local_path = ?,
                library_path = ?, size_bytes = ?, state = ?,
                storage_location = ?, downloaded_bytes = ?, priority = ?,
                cloud_uploaded_at = COALESCE(cloud_uploaded_at, ?),
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            WHERE torrent_id = ? AND file_index = ?
            """,
            (asset_id, rel_path, local_path, library_path, size, state,
             storage, downloaded, int(item.get("priority") or 0),
             cloud_uploaded_at, torrent_id, file_index),
        )
        return int(row["id"])
    cur = conn.execute(
        """
        INSERT INTO torrent_files(asset_id, rel_path, local_path, library_path,
                                  size_bytes, state, storage_location,
                                  downloaded_bytes, priority, cloud_uploaded_at,
                                  torrent_id, file_index)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        values,
    )
    return int(cur.lastrowid)


def _choose_active(
    conn,
    asset_id: int,
    archive_root: str | tuple[str, ...] | list[str] | None = None,
) -> tuple[str, int | None]:
    rows = conn.execute(
        """
        SELECT f.*, r.health AS release_health, r.audio AS release_audio
        FROM torrent_files f
        LEFT JOIN releases r ON r.id = f.release_id
        WHERE f.asset_id = ? AND f.state <> 'missing'
        ORDER BY
            CASE
                WHEN r.health = 'blocked' THEN 2
                WHEN r.health = 'dead' THEN 1
                ELSE 0
            END,
            CASE
                WHEN r.audio = 'castellano' THEN 0
                WHEN r.audio IN ('spanish_unverified', 'espanol') THEN 1
                ELSE 2
            END,
            COALESCE(f.size_bytes, 0) DESC
        """,
        (asset_id,),
    ).fetchall()
    videos = [
        row for row in rows
        if Path(row["rel_path"] or "").suffix.lower() in VIDEO_EXT
    ] or rows
    if not videos:
        return "COLD", None
    active = videos[0]
    if active["torrent_id"] is not None:
        torrent = conn.execute(
            "SELECT qbit_state, save_path FROM torrents WHERE id = ?",
            (active["torrent_id"],),
        ).fetchone()
        if torrent and (torrent["qbit_state"] or "").lower() == "moving":
            if _in_archive(torrent["save_path"] or "", archive_root):
                return "MOVING_TO_1FICHIER", int(active["id"])
            return "SEEDING_LOCAL", int(active["id"])
    if active["storage_location"] == "1FICHIER" and active["library_path"]:
        return "ON_1FICHIER", int(active["id"])
    if active["local_path"]:
        state = "SEEDING_LOCAL" if active["state"] in ("ready", "seeding") else "DOWNLOADING_LOCAL"
        return state, int(active["id"])
    return "COLD", None


def sync(
    db_path: str | os.PathLike[str],
    client: QbittorrentClient,
    *,
    radarr=None,
    sonarr=None,
    archive_root: str | tuple[str, ...] | list[str] | Path | None = None,
    dry_run: bool = False,
    check_exists: bool = True,
    now: datetime | None = None,
) -> SyncReport:
    current = now or datetime.now(timezone.utc)
    report = SyncReport(dry_run=dry_run)
    radarr = radarr_index(radarr)
    sonarr = sonarr_index(sonarr)

    torrents = client.torrents()
    report.torrents_seen = len(torrents)
    report.by_category = dict(Counter(t.get("category") or "" for t in torrents))

    # La lista de ficheros se pide a qBittorrent ANTES de abrir la
    # transacción. Es la llamada lenta (una por torrent) y no puede mantener
    # bloqueada la base mientras se reproduce o corre el scheduler.
    known: dict[str, Any] = {}
    with closing(connect(db_path)) as conn:
        for row in conn.execute(
            """
            SELECT t.info_hash, t.save_path, t.content_path,
                   t.qbit_state, t.progress, COUNT(f.id) AS files
            FROM torrents t
            LEFT JOIN torrent_files f ON f.torrent_id = t.id
            GROUP BY t.id
            """
        ).fetchall():
            known[(row["info_hash"] or "").lower()] = row

    files_by_hash: dict[str, list[dict]] = {}
    for torrent in torrents:
        info_hash = (torrent.get("hash") or "").lower()
        if not info_hash:
            continue
        previous = known.get(info_hash)
        category = torrent.get("category") or ""
        progress = float(torrent.get("progress") or 0)
        # Un torrent del *arr en cola tiene hash en el historial de
        # Radarr/Sonarr aunque no haya descargado nada: hay que leer sus
        # ficheros para poder mapearlo y publicar el .strm.
        history_hit = bool(
            (category != "tv-sonarr" and radarr.get(info_hash))
            or (category != "radarr" and sonarr.get(info_hash))
        )
        needs_files = (
            category in ONDEMAND_CATEGORIES
            or progress >= 1
            or history_hit
            or (previous is not None and int(previous["files"] or 0) > 0)
        )
        if (
            needs_files
            and previous is not None
            and int(previous["files"] or 0) > 0
            and (previous["save_path"] or "") == (torrent.get("save_path") or "")
            and (previous["content_path"] or "") == (torrent.get("content_path") or "")
            and float(previous["progress"] or 0) == progress
            and not (
                (previous["qbit_state"] or "").lower()
                != (torrent.get("state") or "").lower()
                and (
                    (previous["qbit_state"] or "").lower() == "moving"
                    or (torrent.get("state") or "").lower() == "moving"
                )
            )
        ):
            # Ya está indexado y no se ha movido ni cambiado de estado: no
            # hace falta repetir la llamada más cara de qBittorrent.
            needs_files = False
        if not needs_files:
            continue
        try:
            files_by_hash[info_hash] = client.files(info_hash)
            report.files_fetched += len(files_by_hash[info_hash])
        except Exception as exc:
            report.errors.append(f"{info_hash[:12]}: {exc}")

    with closing(connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for torrent in torrents:
                info_hash = (torrent.get("hash") or "").lower()
                if not info_hash:
                    continue
                try:
                    torrent_id = _upsert_torrent(conn, torrent, current)
                    report.torrents_written += 1
                    category = torrent.get("category") or ""
                    progress = float(torrent.get("progress") or 0)
                    direct = conn.execute(
                        """
                        SELECT r.asset_id, r.is_pack, m.kind, m.season,
                               m.episode, m.tmdb, m.tvdb_id
                        FROM torrents t
                        JOIN releases r ON r.id = t.release_id
                        JOIN media_items m ON m.id = r.asset_id
                        WHERE t.id = ?
                        """,
                        (torrent_id,),
                    ).fetchone()
                    existing_files = conn.execute(
                        "SELECT COUNT(*) FROM torrent_files WHERE torrent_id = ?",
                        (torrent_id,),
                    ).fetchone()[0]
                    # Si no se pidieron ficheros, se conserva lo que ya hay
                    # en la base; no se reescribe ni se pierde el mapeo.
                    files = files_by_hash.get(info_hash)
                    if files is None:
                        continue
                    complete = progress >= 1
                    moving = complete and (torrent.get("state") or "").lower() == "moving"
                    cloud = (
                        None
                        if moving
                        else (
                            _iso_from_epoch(torrent.get("completion_on"))
                            or current.isoformat()
                            if complete
                            and _storage_for(
                                torrent.get("save_path"), archive_root
                            )
                            == "1FICHIER"
                            else None
                        )
                    )
                    base_path = _base_path(torrent, progress)
                    save_path = torrent.get("save_path")

                    # Mapeo de media
                    movie = radarr.get(info_hash) if category != "tv-sonarr" else None
                    episodes = sonarr.get(info_hash, []) if category != "radarr" else []
                    movie_id = None
                    if movie and movie.get("tmdb"):
                        movie_id, created = _ensure_movie(
                            conn, movie["tmdb"], movie.get("title"), movie.get("year")
                        )
                        if movie_id:
                            report.media_linked += 1
                            if created:
                                report.media_created += 1
                    video = _main_video(files)
                    episode_map: dict[tuple[int, int], int] = {}
                    for episode in episodes:
                        media_id, created = _ensure_episode(
                            conn,
                            tmdb=episode["tmdb"],
                            tvdb=episode["tvdb"],
                            season=episode["season"],
                            episode=episode["episode"],
                            title=episode.get("title"),
                        )
                        if media_id:
                            episode_map[(episode["season"], episode["episode"])] = media_id
                            report.media_linked += 1
                            if created:
                                report.media_created += 1
                    # Un pack descargado por TOD no está en el historial de
                    # Sonarr: se mapea por SxxEyy contra las fichas locales.
                    for key, media_id in _pack_episode_map(conn, direct).items():
                        episode_map.setdefault(key, media_id)

                    for item in files:
                        asset_id = None
                        if movie_id and video and item is video:
                            asset_id = movie_id
                        elif episode_map:
                            parsed = _episode_from_name(item.get("name") or "")
                            if parsed in episode_map:
                                asset_id = episode_map[parsed]
                        if asset_id is None and direct:
                            if direct["kind"] == "movie" and video and item is video:
                                asset_id = direct["asset_id"]
                            elif direct["kind"] == "series":
                                parsed = _episode_from_name(item.get("name") or "")
                                if parsed == (direct["season"], direct["episode"]):
                                    asset_id = direct["asset_id"]
                        if asset_id is None and existing_files:
                            row = conn.execute(
                                "SELECT asset_id FROM torrent_files "
                                "WHERE torrent_id = ? AND file_index = ?",
                                (torrent_id, int(item.get("index") or 0)),
                            ).fetchone()
                            if row:
                                asset_id = row["asset_id"]
                        _upsert_file(
                            conn,
                            torrent_id=torrent_id,
                            asset_id=asset_id,
                            item=item,
                            base_path=base_path,
                            save_path=save_path,
                            complete=complete,
                            cloud_uploaded_at=cloud,
                            report=report,
                            check_exists=check_exists,
                            moving=moving,
                            content_path=torrent.get("content_path"),
                            category=category,
                            archive_root=archive_root,
                        )
                        report.files_written += 1
                        if asset_id is not None and (
                            category in ("radarr", "tv-sonarr")
                            or (
                                category in ONDEMAND_CATEGORIES
                                and (
                                    complete
                                    or float(item.get("progress") or 0) >= 0.9999
                                )
                            )
                        ):
                            key_row = conn.execute(
                                "SELECT key FROM media_items WHERE id = ?",
                                (int(asset_id),),
                            ).fetchone()
                            if key_row:
                                target = (
                                    report.arr_done_keys
                                    if (
                                        complete
                                        and category in ("radarr", "tv-sonarr")
                                    )
                                    else report.arr_keys
                                )
                                target.add(str(key_row["key"]))
                except Exception as exc:
                    report.errors.append(f"{info_hash[:12]}: {exc}")

            # qBittorrent manda: si su regla borra un torrent ondemand, el
            # catálogo cierra el compromiso y deja el .strm para re-descargar.
            seen_hashes = {
                (torrent.get("hash") or "").lower()
                for torrent in torrents
            }
            for row in conn.execute(
                "SELECT * FROM torrents "
                "WHERE state <> 'removed' AND category = 'ondemand'"
            ).fetchall():
                info_hash = (row["info_hash"] or "").lower()
                if not info_hash or info_hash in seen_hashes:
                    continue
                conn.execute(
                    "UPDATE torrents SET state='removed', "
                    "qbit_state='removed', updated_at="
                    "strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                    (int(row["id"]),),
                )
                files = conn.execute(
                    "SELECT id, asset_id, local_path, library_path, storage_location "
                    "FROM torrent_files WHERE torrent_id = ?",
                    (int(row["id"]),),
                ).fetchall()
                for file_row in files:
                    paths = [
                        path
                        for path in (
                            file_row["local_path"],
                            file_row["library_path"],
                        )
                        if path and (
                            _in_archive(path, archive_root)
                            or Path(path).is_file()
                        )
                    ]
                    if paths:
                        # El torrent desapareció, pero el fichero sigue en
                        # archivo/disco: se conserva para reproducir.
                        keep = paths[0]
                        created = "archived" if (
                            file_row["storage_location"] == "1FICHIER"
                        ) else "ready"
                        if file_row["storage_location"] == "1FICHIER":
                            local, library = None, keep
                        else:
                            local, library = keep, None
                        conn.execute(
                            "UPDATE torrent_files SET state=?, local_path=?, "
                            "library_path=?, updated_at="
                            "strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                            (created, local, library, int(file_row["id"])),
                        )
                    else:
                        conn.execute(
                            "UPDATE torrent_files SET state='evicted', "
                            "local_path=NULL, library_path=NULL, updated_at="
                            "strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                            "WHERE id = ?",
                            (int(file_row["id"]),),
                        )
                        _record_lost_asset(conn, report, file_row["asset_id"])
                commitments = conn.execute(
                    "SELECT * FROM seed_commitments "
                    "WHERE state IN ('approved','active','seeding') "
                    "AND (info_hash = ? OR "
                    "(? IS NOT NULL AND release_id = ?))",
                    (
                        row["info_hash"],
                        row["release_id"],
                        row["release_id"],
                    ),
                ).fetchall()
                for commitment in commitments:
                    # qBittorrent manda: si su regla borra el torrent, TOD
                    # acepta la decisión y cierra el compromiso. No se
                    # re-descarga ni se reseedea por debajo del mínimo.
                    conn.execute(
                        "UPDATE seed_commitments SET state='done', "
                        "reason='qbit_removed', completed_at=? "
                        "WHERE id = ?",
                        (current.isoformat(), int(commitment["id"])),
                    )
                report.torrents_removed += 1

            # Corrige clasificaciones antiguas antes de recalcular punteros.
            _normalize_storage(conn, archive_root)

            # Packs ya descargados: completa los episodios que nacieron sin
            # ficha (prepare_download solo enlaza el capítulo pedido).
            relink_pack_files(conn, report=report)

            # Recalcular estado/puntero de los media tocados.
            for row in conn.execute(
                "SELECT DISTINCT asset_id FROM torrent_files WHERE asset_id IS NOT NULL"
            ).fetchall():
                status, active = _choose_active(
                    conn, int(row["asset_id"]), archive_root
                )
                conn.execute(
                    "UPDATE media_items SET status = ?, active_file_id = ?, "
                    "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                    "WHERE id = ?",
                    (status, active, int(row["asset_id"])),
                )
            if dry_run:
                conn.rollback()
            else:
                conn.commit()
        except Exception:
            conn.rollback()
            raise
    return report


def sync_single_hash(
    db_path: str | os.PathLike[str],
    client: QbittorrentClient,
    info_hash: str,
    *,
    keys: list[str],
    archive_root: str | tuple[str, ...] | list[str] | Path | None = None,
    check_exists: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Sincroniza un único torrent de qBittorrent por `info_hash` y lo enlaza a `keys`."""
    wanted = (info_hash or "").strip().lower()
    if not wanted:
        return {"ok": False, "reason": "sin_hash"}
    torrent = None
    direct_fn = getattr(client, "torrent", None)
    if callable(direct_fn):
        torrent = direct_fn(wanted)
    if torrent is None:
        for item in client.torrents():
            if (item.get("hash") or "").lower() == wanted:
                torrent = item
                break
    if torrent is None:
        return {"ok": False, "reason": "no_encontrado_en_qbit", "info_hash": wanted}

    try:
        files = client.files(wanted)
    except Exception as exc:
        return {"ok": False, "reason": str(exc)[:180], "info_hash": wanted}

    current = now or datetime.now(timezone.utc)
    report = SyncReport()
    with closing(connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            torrent_id = _upsert_torrent(conn, torrent, current)
            category = torrent.get("category") or ""
            progress = float(torrent.get("progress") or 0)
            complete = progress >= 1
            moving = complete and (torrent.get("state") or "").lower() == "moving"
            cloud = (
                None
                if moving
                else (
                    _iso_from_epoch(torrent.get("completion_on"))
                    or current.isoformat()
                    if complete
                    and _storage_for(torrent.get("save_path"), archive_root)
                    == "1FICHIER"
                    else None
                )
            )
            base_path = _base_path(torrent, progress)
            save_path = torrent.get("save_path")

            asset_rows = []
            for key in dict.fromkeys(str(k) for k in keys if k):
                row = conn.execute(
                    "SELECT id, key, kind, season, episode FROM media_items "
                    "WHERE key = ? OR media_id = ? LIMIT 1",
                    (key, key),
                ).fetchone()
                if row is not None:
                    asset_rows.append(row)

            movie_assets = [r for r in asset_rows if r["kind"] == "movie"]
            series_assets = {
                (int(r["season"] or 0), int(r["episode"] or 0)): int(r["id"])
                for r in asset_rows
                if r["kind"] == "series"
            }
            video = _main_video(files)
            touched_assets: set[int] = set()
            linked = 0
            for item in files:
                asset_id = None
                if movie_assets and video and item is video:
                    asset_id = int(movie_assets[0]["id"])
                elif series_assets:
                    parsed = _episode_from_name(item.get("name") or "")
                    if parsed in series_assets:
                        asset_id = series_assets[parsed]
                    elif len(series_assets) == 1 and video and item is video:
                        asset_id = next(iter(series_assets.values()))
                _upsert_file(
                    conn,
                    torrent_id=torrent_id,
                    asset_id=asset_id,
                    item=item,
                    base_path=base_path,
                    save_path=save_path,
                    complete=complete,
                    cloud_uploaded_at=cloud,
                    report=report,
                    check_exists=check_exists,
                    moving=moving,
                    content_path=torrent.get("content_path"),
                    category=category,
                    archive_root=archive_root,
                )
                if asset_id is not None:
                    touched_assets.add(asset_id)
                    linked += 1
            for asset_id in touched_assets:
                status, active = _choose_active(conn, asset_id, archive_root)
                conn.execute(
                    "UPDATE media_items SET status = ?, active_file_id = ?, "
                    "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                    "WHERE id = ?",
                    (status, active, asset_id),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {
        "ok": True,
        "info_hash": wanted,
        "category": torrent.get("category") or "",
        "files": len(files),
        "linked": linked,
    }
