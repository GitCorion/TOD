"""Recepción de webhooks de Radarr, Sonarr y Seerr.

Permite que TOD reaccione al instante cuando entra un alta manual o vía
Jellyseerr/Overseerr, cuando Radarr/Sonarr captura un release (`Grab`) o
cuando termina de importar un fichero (`Download`), en lugar de esperar al
ciclo periódico de `arr-mirror` o `worker-cycle`.
"""

from __future__ import annotations

import hmac
from typing import Any

from . import jobs


def _int_or_none(value: Any) -> int | None:
    try:
        num = int(value)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def extract_api_key(headers: Any, params: dict[str, str]) -> str:
    """Extrae la clave de API de cabeceras estándar o query string."""
    header_key = str(headers.get("X-Api-Key") or "").strip()
    if header_key:
        return header_key
    auth = str(headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return str(params.get("apikey") or params.get("api_key") or "").strip()


def authorize(token: str | None, headers: Any, params: dict[str, str]) -> bool:
    """Valida el token web si hay uno configurado."""
    if not token:
        return True
    provided = extract_api_key(headers, params)
    if not provided:
        return False
    return hmac.compare_digest(provided, token)


def _episode_pairs(rows: Any) -> list[list[int]]:
    pairs: list[list[int]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        season = _int_or_none(row.get("seasonNumber"))
        episode = _int_or_none(row.get("episodeNumber"))
        if season and episode:
            pairs.append([season, episode])
    return pairs


def parse_arr_webhook(payload: dict[str, Any]) -> dict[str, Any]:
    """Normaliza un payload de Radarr, Sonarr o Seerr a una acción de sincronización."""
    if not isinstance(payload, dict):
        return {"action": "ignore", "reason": "payload_no_dict"}

    event_type = str(
        payload.get("eventType") or payload.get("notification_type") or ""
    ).strip()

    if event_type in ("Test", "TEST_NOTIFICATION"):
        return {"action": "test", "event": event_type}

    if isinstance(payload.get("movie"), dict):
        movie = payload["movie"]
        remote = payload.get("remoteMovie") if isinstance(payload.get("remoteMovie"), dict) else {}
        tmdb = _int_or_none(movie.get("tmdbId") or remote.get("tmdbId"))
        arr_id = _int_or_none(movie.get("id"))
        if not tmdb and not arr_id:
            return {"action": "ignore", "event": event_type, "reason": "sin_id"}
        if event_type not in (
            "MovieAdded",
            "Grab",
            "Download",
            "MovieDelete",
            "MovieFileDelete",
            "MovieFileDeleted",
        ):
            return {"action": "ignore", "event": event_type, "reason": "evento_no_manejado"}
        release = payload.get("release") if isinstance(payload.get("release"), dict) else None
        download_id = str(payload.get("downloadId") or "").strip().lower() or None
        return {
            "action": "sync",
            "source": "radarr",
            "event": "MovieFileDelete" if event_type == "MovieFileDeleted" else event_type,
            "kind": "movie",
            "arr_id": arr_id,
            "tmdb": tmdb,
            "title": str(movie.get("title") or "").strip() or None,
            "year": _int_or_none(movie.get("year")),
            "download_id": download_id,
            "release": release,
            "payload": movie,
        }

    if isinstance(payload.get("series"), dict):
        series = payload["series"]
        tmdb = _int_or_none(series.get("tmdbId"))
        tvdb = _int_or_none(series.get("tvdbId"))
        arr_id = _int_or_none(series.get("id"))
        if not tmdb and not arr_id:
            return {"action": "ignore", "event": event_type, "reason": "sin_id"}
        if event_type not in (
            "SeriesAdd",
            "Grab",
            "Download",
            "SeriesDelete",
            "EpisodeFileDelete",
            "EpisodeFileDeleted",
        ):
            return {"action": "ignore", "event": event_type, "reason": "evento_no_manejado"}
        release = payload.get("release") if isinstance(payload.get("release"), dict) else None
        download_id = str(payload.get("downloadId") or "").strip().lower() or None
        return {
            "action": "sync",
            "source": "sonarr",
            "event": "EpisodeFileDelete" if event_type == "EpisodeFileDeleted" else event_type,
            "kind": "series",
            "arr_id": arr_id,
            "tmdb": tmdb,
            "tvdb": tvdb,
            "title": str(series.get("title") or "").strip() or None,
            "year": _int_or_none(series.get("year")),
            "episodes": _episode_pairs(payload.get("episodes")),
            "download_id": download_id,
            "release": release,
            "payload": series,
        }

    # Soporte opcional directo de Overseerr/Jellyseerr.
    if isinstance(payload.get("media"), dict):
        media = payload["media"]
        media_type = str(media.get("media_type") or "").lower()
        tmdb = _int_or_none(media.get("tmdbId"))
        if tmdb and media_type in ("movie", "tv"):
            if event_type and event_type not in (
                "MEDIA_APPROVED",
                "MEDIA_AUTO_APPROVED",
                "MEDIA_AVAILABLE",
            ):
                return {"action": "ignore", "event": event_type, "reason": "evento_no_manejado"}
            return {
                "action": "sync",
                "source": "seer",
                "event": "SeerrAdded",
                "kind": "series" if media_type == "tv" else "movie",
                "arr_id": None,
                "tmdb": tmdb,
                "tvdb": _int_or_none(media.get("tvdbId")),
                "title": str(payload.get("subject") or "").strip() or None,
                "year": None,
                "episodes": [],
                "download_id": None,
                "release": None,
                "payload": None,
            }

    return {"action": "ignore", "event": event_type, "reason": "formato_desconocido"}


def handle_arr_webhook(
    app: Any, payload: dict[str, Any], *, client_ip: str = ""
) -> tuple[int, dict[str, Any]]:
    """Procesa el webhook de Radarr/Sonarr/Seerr y encola `arr-sync-item`."""
    parsed = parse_arr_webhook(payload)
    action = parsed.get("action")
    if action == "test":
        return 200, {"ok": True, "event": parsed.get("event")}
    if action != "sync":
        return 200, {
            "ok": True,
            "ignored": True,
            "event": parsed.get("event"),
            "reason": parsed.get("reason"),
        }

    params = {k: v for k, v in parsed.items() if k != "action"}
    job_id = app.runner.submit(
        "arr-sync-item",
        params,
        requested_by=f"webhook:{parsed.get('source') or client_ip}",
        allow_duplicate=True,
    )
    app.audit(
        "webhook.arr",
        payload={
            "job_id": job_id,
            "source": parsed.get("source"),
            "event": parsed.get("event"),
            "kind": parsed.get("kind"),
            "tmdb": parsed.get("tmdb"),
            "arr_id": parsed.get("arr_id"),
            "title": parsed.get("title"),
        },
    )
    return 202, {
        "ok": True,
        "job_id": job_id,
        "job": jobs.get_job(app.db_path, job_id),
        "event": parsed.get("event"),
        "kind": parsed.get("kind"),
        "tmdb": parsed.get("tmdb"),
    }
