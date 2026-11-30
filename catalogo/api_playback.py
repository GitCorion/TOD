"""API de la vista de reproducción (solo lectura).

Reúne lo que ya saben `stream_leases`, `play_intents`, `status` y `log` para
responder dos preguntas: qué se está reproduciendo y cómo arrancó.
"""

from __future__ import annotations

from typing import Any

from . import jellyfin, log, playback
from .errors import WebError


def _flag(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() not in ("0", "false", "no", "off")


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _detection(config: Any, error: str | None) -> bool:
    """Sin API key o con fallo no podemos afirmar qué suena en Jellyfin."""
    return bool(config and config.jellyfin_api_key and error is None)


def _jellyfin_keys(config: Any) -> tuple[set[str], str | None]:
    if not config or not config.jellyfin_api_key:
        return set(), None
    try:
        return jellyfin.playing_keys(config), None
    except Exception as exc:
        return set(), str(exc)[:200]


def _jellyfin_sessions(config: Any) -> tuple[list[dict[str, Any]], str | None]:
    if not config or not config.jellyfin_api_key:
        return [], None
    try:
        sessions = jellyfin._get_sessions(
            config.jellyfin_url, config.jellyfin_api_key, timeout=3.0
        )
        return sessions, None
    except Exception as exc:
        return [], str(exc)[:200]


def handle(
    app: Any,
    parts: list[str],
    params: dict[str, str],
    body: dict[str, Any],
    *,
    client_ip: str = "",
    mutate: bool = False,
) -> tuple[int, Any] | None:
    if not parts or parts[0] != "playback":
        return None
    if mutate:
        raise WebError(405, "usa GET")

    if parts == ["playback", "now"]:
        live = _flag(params.get("live"))
        qbit = None
        qbit_error = None
        if live:
            qbit, qbit_error = app.qbit()
        keys, jellyfin_error = _jellyfin_keys(app.config)
        return 200, playback.now_payload(
            app.db_path,
            qbit=qbit,
            jellyfin_keys=keys,
            limit=_int(params.get("limit"), playback.MAX_ITEMS),
            include_recent=_flag(params.get("recent")),
            live=live,
            jellyfin_error=jellyfin_error,
            jellyfin_detection=_detection(app.config, jellyfin_error),
            qbit_error=qbit_error,
        )

    if parts == ["playback", "detail"]:
        key = str(params.get("key") or "").strip()
        if not key:
            raise WebError(400, "falta key")
        qbit, qbit_error = app.qbit()
        sessions, jellyfin_error = _jellyfin_sessions(app.config)
        try:
            keys = jellyfin.playing_keys(app.config, sessions=sessions) if sessions else set()
        except Exception as exc:
            keys = set()
            jellyfin_error = jellyfin_error or str(exc)[:200]
        data = playback.detail_payload(
            app.db_path,
            key,
            qbit=qbit,
            jellyfin_sessions=sessions,
            jellyfin_keys=keys,
        )
        if data is None:
            raise WebError(404, "título no encontrado")
        status = data.get("status") or {}
        needles = [key]
        if status.get("info_hash"):
            needles.append(str(status["info_hash"]))
        if status.get("release_id"):
            needles.append(str(status["release_id"]))
        if data.get("selected_release_id"):
            needles.append(str(data["selected_release_id"]))
        level = str(params.get("level") or "").strip().upper()
        extra_q = str(params.get("q") or "").strip()
        data["logs"] = log.recent_logs(
            limit=_int(params.get("limit"), 250),
            level=level,
            q=extra_q,
            any_q=needles,
        )
        data["jellyfin_error"] = jellyfin_error
        data["jellyfin_detection"] = _detection(app.config, jellyfin_error)
        data["qbit_error"] = qbit_error
        return 200, data

    return None
