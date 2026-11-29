"""Puente catálogo → Radarr/Sonarr.

Cuando TOD descarga algo bajo demanda, lo registra en el *arr correspondiente
para que no vuelva a bajarlo:

- si el *arr ya tiene una descarga en cola para el título, se salta: el
  *arr la importará y aplicará su categoría posterior;
- si el título no existe, lo añade sin lanzar búsqueda;
- coloca el fichero en la carpeta del *arr (hardlink si se puede);
- fuerza un reescaneo.

El catálogo conserva su copia y sigue sembrando según su política. Nunca se
borra la entrada de cola del *arr: TOD reconoce esas descargas como fuente y
las adopta al reproducir, pero la importación y la categoría siguen siendo
responsabilidad del *arr.
"""

from __future__ import annotations

import os
import shutil
from contextlib import closing
from pathlib import Path
from typing import Any

from .db import connect
from .strm import safe_name
from . import profiles as _profiles_mod


def _source(row) -> Path | None:
    for column in ("local_path", "library_path"):
        value = row[column]
        if value and Path(value).is_file():
            return Path(value)
    return None


def _place(src: Path, dst: Path) -> str:
    """Coloca el fichero sin duplicar disco cuando es posible."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
        return "hardlink"
    except OSError:
        pass
    temporary = dst.with_name(dst.name + ".part")
    shutil.copyfile(src, temporary)
    os.replace(temporary, dst)
    return "copy"


def _first_path(rows: list[dict]) -> str | None:
    for row in rows:
        path = str(row.get("path") or "").strip()
        if path and row.get("accessible", True):
            return path
    return None


def _first_profile(rows: list[dict]) -> int | None:
    try:
        return int(rows[0]["id"]) if rows else None
    except (KeyError, TypeError, ValueError):
        return None


def _mapped_profile(
    db_path,
    arr_kind: str,
    arr_client,
    *,
    tod_profile_id: int | None = None,
) -> int | None:
    """Resuelve el profile_id de Radarr/Sonarr a partir del perfil de TOD.

    Prioriza `tod_profile_id` asignado al título/serie; si no tiene mapping,
    usa el perfil por defecto de TOD y, en última instancia, el primer perfil
    disponible en el *arr.
    """
    col = "radarr_profile_id" if arr_kind == "radarr" else "sonarr_profile_id"
    try:
        tod_profiles = _profiles_mod.list_profiles(db_path)
        by_id = {int(p["id"]): p for p in tod_profiles}
        if tod_profile_id and int(tod_profile_id) in by_id:
            mapped_id = by_id[int(tod_profile_id)].get(col)
            if mapped_id:
                return int(mapped_id)
        default = next((p for p in tod_profiles if p.get("is_default")), None)
        if default and default.get(col):
            return int(default[col])
    except Exception:
        pass
    return _first_profile(arr_client.quality_profiles())


def _queued_ids(client, kind: str) -> tuple[set[int], bool]:
    """IDs con descarga activa en la cola del *arr.

    Devuelve `(ids, ok)`. `ok` distingue una cola vacía de un fallo de la
    API: si no se pudo consultar, el puente no puede saber si el *arr ya
    está importando el título y sigue adelante como antes.
    """
    check = getattr(client, "queue", None)
    if not callable(check):
        return set(), False
    try:
        data = check()
    except Exception:
        return set(), False
    records = data.get("records") if isinstance(data, dict) else data
    ids: set[int] = set()
    for record in records or []:
        if not isinstance(record, dict):
            continue
        values = []
        if kind == "radarr":
            values.append(record.get("movieId"))
        else:
            values.append(record.get("episodeId"))
            episode_ids = record.get("episodeIds")
            if isinstance(episode_ids, (list, tuple)):
                values.extend(episode_ids)
        for value in values:
            try:
                if value:
                    ids.add(int(value))
            except (TypeError, ValueError):
                continue
    return ids, True


def bridge_downloads(
    db_path,
    radarr,
    sonarr,
    *,
    limit: int = 1,
    dry_run: bool = True,
) -> dict:
    """Copia a Radarr/Sonarr lo descargado por TOD.

    `limit` cuenta descargas completas: un pack de temporada se puentea
    entero en la misma pasada, con un solo reescaneo de la serie.
    """
    report: dict[str, Any] = {
        "checked": 0,
        "bridged": [],
        "skipped": [],
        "errors": [],
        "dry_run": dry_run,
    }
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT t.id AS torrent_id, t.info_hash,
                   m.id AS asset_id, m.key, m.kind, m.tmdb, m.tvdb_id,
                   m.title, m.year, m.season, m.episode,
                   m.quality_profile_id,
                   f.local_path, f.library_path
            FROM torrents t
            JOIN torrent_files f ON f.torrent_id = t.id
            JOIN media_items m ON m.id = f.asset_id
            WHERE t.category = 'ondemand'
              AND f.state IN ('ready', 'archived', 'seeding')
              AND f.asset_id IS NOT NULL
            ORDER BY t.id DESC, f.id DESC
            LIMIT ?
            """,
            # Se recorren varias descargas completas: el límite se aplica al
            # número de torrents, no a filas.
            (max(500, int(limit) * 50),),
        ).fetchall()

    radarr_root: str | None = None
    radarr_profile: int | None = None
    sonarr_root: str | None = None
    sonarr_profile: int | None = None
    radarr_by_tmdb: dict[int, dict[str, Any]] | None = None
    if radarr is not None and callable(getattr(radarr, "movies", None)):
        try:
            radarr_by_tmdb = {
                int(m.get("tmdbId") or 0): m
                for m in radarr.movies()
                if m.get("tmdbId")
            }
        except Exception:
            radarr_by_tmdb = None
    sonarr_by_tmdb: dict[int, dict[str, Any]] | None = None
    if sonarr is not None and callable(getattr(sonarr, "series", None)):
        try:
            sonarr_by_tmdb = {
                int(s.get("tmdbId") or 0): s
                for s in sonarr.series()
                if s.get("tmdbId")
            }
        except Exception:
            sonarr_by_tmdb = None
    radarr_queue, radarr_queue_ok = (
        _queued_ids(radarr, "radarr") if radarr is not None else (set(), False)
    )
    sonarr_queue, sonarr_queue_ok = (
        _queued_ids(sonarr, "sonarr") if sonarr is not None else (set(), False)
    )

    def movie_defaults(tod_profile_id: int | None = None) -> tuple[str | None, int | None]:
        nonlocal radarr_root, radarr_profile
        if radarr_root is None:
            radarr_root = _first_path(radarr.root_folders())
        if tod_profile_id:
            specific = _mapped_profile(db_path, "radarr", radarr, tod_profile_id=tod_profile_id)
            if specific is not None:
                return radarr_root, specific
        if radarr_profile is None:
            radarr_profile = _mapped_profile(db_path, "radarr", radarr)
        return radarr_root, radarr_profile

    def series_defaults(tod_profile_id: int | None = None) -> tuple[str | None, int | None]:
        nonlocal sonarr_root, sonarr_profile
        if sonarr_root is None:
            sonarr_root = _first_path(sonarr.root_folders())
        if tod_profile_id:
            specific = _mapped_profile(db_path, "sonarr", sonarr, tod_profile_id=tod_profile_id)
            if specific is not None:
                return sonarr_root, specific
        if sonarr_profile is None:
            sonarr_profile = _mapped_profile(db_path, "sonarr", sonarr)
        return sonarr_root, sonarr_profile

    bridged_count = 0
    # `limit` cuenta descargas, no ficheros: un pack se puentea entero en la
    # misma pasada, con un solo reescaneo de la serie.
    torrent_bridged = False
    current_torrent: int | None = None
    rescanned: set[int] = set()

    def count_bridge() -> None:
        nonlocal bridged_count, torrent_bridged
        if torrent_bridged:
            return
        bridged_count += 1
        torrent_bridged = True

    for row in rows:
        torrent_id = int(row["torrent_id"])
        if torrent_id != current_torrent:
            if bridged_count >= int(limit):
                break
            current_torrent = torrent_id
            torrent_bridged = False
        report["checked"] += 1
        asset = dict(row)
        source = _source(row)
        if source is None:
            report["skipped"].append(
                {"key": asset["key"], "reason": "sin_fichero"}
            )
            continue
        try:
            tmdb = int(asset["tmdb"] or 0)
        except (TypeError, ValueError):
            tmdb = 0
        if not tmdb:
            report["skipped"].append(
                {"key": asset["key"], "reason": "sin_tmdb"}
            )
            continue

        if asset["kind"] == "movie":
            if radarr is None:
                report["skipped"].append(
                    {"key": asset["key"], "reason": "sin_radarr"}
                )
                continue
            try:
                movie = radarr_by_tmdb.get(tmdb) if radarr_by_tmdb is not None else radarr.movie_by_tmdb(tmdb)
                added = False
                if movie is None:
                    root, profile = movie_defaults(asset.get("quality_profile_id"))
                    if not root or not profile:
                        report["skipped"].append(
                            {"key": asset["key"], "reason": "sin_root_o_perfil"}
                        )
                        continue
                    if dry_run:
                        report["bridged"].append(
                            {
                                "key": asset["key"],
                                "action": "add",
                                "title": asset["title"],
                            }
                        )
                        count_bridge()
                        continue
                    created = radarr.add_movie(
                        tmdb=tmdb,
                        title=asset["title"] or "",
                        year=asset["year"],
                        root_folder=root,
                        quality_profile_id=profile,
                        monitored=False,
                    )
                    movie = radarr.movie_by_tmdb(tmdb) or created
                    added = True
                if not movie:
                    report["skipped"].append(
                        {"key": asset["key"], "reason": "no_en_radarr"}
                    )
                    continue
                if movie.get("hasFile"):
                    report["skipped"].append(
                        {"key": asset["key"], "reason": "ya_en_radarr"}
                    )
                    continue
                # Si Radarr ya está descargando/importando el título, se
                # deja que termine: su importación aplicará la categoría
                # posterior. TOD seguirá reconociendo el torrent como
                # fuente para reproducirlo bajo demanda.
                queued, queued_ok = (
                    _queued_ids(radarr, "radarr")
                    if added
                    else (radarr_queue, radarr_queue_ok)
                )
                movie_id = movie.get("id")
                if queued_ok and movie_id and int(movie_id) in queued:
                    report["skipped"].append(
                        {"key": asset["key"], "reason": "en_cola_de_radarr"}
                    )
                    continue
                movie_path = str(movie.get("path") or "").strip()
                if not movie_path:
                    report["skipped"].append(
                        {"key": asset["key"], "reason": "radarr_sin_ruta"}
                    )
                    continue
                title = safe_name(
                    movie.get("title") or asset["title"] or "Sin titulo"
                )
                year = movie.get("year") or asset["year"]
                suffix = f" ({year})" if year else ""
                destination = Path(movie_path) / f"{title}{suffix}{source.suffix}"
                if destination.exists():
                    report["skipped"].append(
                        {"key": asset["key"], "reason": "destino_existe"}
                    )
                    continue
                if dry_run:
                    report["bridged"].append(
                        {"key": asset["key"], "to": str(destination),
                         "action": "add" if added else "copy"}
                    )
                    count_bridge()
                    continue
                action = _place(source, destination)
                radarr.rescan_movie(int(movie["id"]))
                report["bridged"].append(
                    {
                        "key": asset["key"],
                        "to": str(destination),
                        "action": "added" if added else action,
                    }
                )
                count_bridge()
            except Exception as exc:
                report["errors"].append(
                    f"{asset['key']}: {str(exc)[:150]}"
                )
            continue

        if sonarr is None:
            report["skipped"].append(
                {"key": asset["key"], "reason": "sin_sonarr"}
            )
            continue
        try:
            series = sonarr_by_tmdb.get(tmdb) if sonarr_by_tmdb is not None else sonarr.series_by_tmdb(tmdb)
            added = False
            if series is None:
                root, profile = series_defaults(asset.get("quality_profile_id"))
                if not root or not profile:
                    report["skipped"].append(
                        {"key": asset["key"], "reason": "sin_root_o_perfil"}
                    )
                    continue
                if dry_run:
                    report["bridged"].append(
                        {
                            "key": asset["key"],
                            "action": "add",
                            "title": asset["title"],
                        }
                    )
                    count_bridge()
                    continue
                created = sonarr.add_series(
                    tvdb=asset.get("tvdb_id"),
                    tmdb=tmdb,
                    title=asset["title"] or "",
                    year=asset["year"],
                    root_folder=root,
                    quality_profile_id=profile,
                    monitored=False,
                )
                series = sonarr.series_by_tmdb(tmdb) or created
                added = True
            if not series:
                report["skipped"].append(
                    {"key": asset["key"], "reason": "no_en_sonarr"}
                )
                continue
            episode = sonarr.episode(
                series["id"],
                int(asset["season"] or 0),
                int(asset["episode"] or 0),
            )
            if episode is None:
                report["skipped"].append(
                    {"key": asset["key"], "reason": "episodio_no_en_sonarr"}
                )
                continue
            if episode.get("hasFile"):
                report["skipped"].append(
                    {"key": asset["key"], "reason": "ya_en_sonarr"}
                )
                continue
            queued, queued_ok = (
                _queued_ids(sonarr, "sonarr")
                if added
                else (sonarr_queue, sonarr_queue_ok)
            )
            episode_id = episode.get("id")
            if queued_ok and episode_id and int(episode_id) in queued:
                report["skipped"].append(
                    {"key": asset["key"], "reason": "en_cola_de_sonarr"}
                )
                continue
            series_path = str(series.get("path") or "").strip()
            if not series_path:
                report["skipped"].append(
                    {"key": asset["key"], "reason": "sonarr_sin_ruta"}
                )
                continue
            season = int(asset["season"] or 0)
            number = int(asset["episode"] or 0)
            series_title = safe_name(
                series.get("title") or asset["title"] or "Serie"
            )
            episode_title = safe_name(
                episode.get("title") or f"S{season:02d}E{number:02d}"
            )
            destination = (
                Path(series_path)
                / f"Season {season}"
                / f"{series_title} - S{season:02d}E{number:02d} - "
                  f"{episode_title}{source.suffix}"
            )
            if destination.exists():
                report["skipped"].append(
                    {"key": asset["key"], "reason": "destino_existe"}
                )
                continue
            if dry_run:
                report["bridged"].append(
                    {"key": asset["key"], "to": str(destination),
                     "action": "add" if added else "copy"}
                )
                count_bridge()
                continue
            action = _place(source, destination)
            # Se reescanea al final, cuando el pack ya está copiado entero.
            rescanned.add(int(series["id"]))
            report["bridged"].append(
                {
                    "key": asset["key"],
                    "to": str(destination),
                    "action": "added" if added else action,
                }
            )
            count_bridge()
        except Exception as exc:
            report["errors"].append(
                f"{asset['key']}: {str(exc)[:150]}"
            )
    for series_id in sorted(rescanned):
        try:
            sonarr.rescan_series(int(series_id))
        except Exception as exc:
            report["errors"].append(
                f"series {series_id}: rescan: {str(exc)[:120]}"
            )
    return report
