"""Leases de reproducción.

Cada petición de streaming renueva un lease. El worker de movimiento a
archivo no mueve un activo si tiene un lease reciente.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .db import connect

# Medusa renueva el lease cada segundo durante la reproducción. Escribir en
# SQLite a ese ritmo añade latencia al propio stream; agrupamos las renovaciones
# en una ventana corta. El primer lease de cada sesión siempre se escribe.
_TOUCH_WINDOW = 10.0
_TOUCH_AT: dict[tuple[Any, ...], float] = {}
_TOUCH_LOCK = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def touch(
    db_path: str,
    media_id: str,
    session_id: str,
    *,
    client_ip: str | None = None,
    user_agent: str | None = None,
    release_id: int | None = None,
    now: datetime | None = None,
) -> None:
    current = now or _now()
    touch_key = (str(db_path), media_id, session_id)
    now_mono = time.monotonic()
    with _TOUCH_LOCK:
        last = _TOUCH_AT.get(touch_key)
        if last is not None and now_mono - last < _TOUCH_WINDOW:
            return
        _TOUCH_AT[touch_key] = now_mono
        if len(_TOUCH_AT) > 1024:
            for key in [
                key for key, value in _TOUCH_AT.items()
                if now_mono - value > 120
            ]:
                _TOUCH_AT.pop(key, None)
    # El lease es telemetría, no un requisito para servir vídeo. Si la base
    # está ocupada por un job, se descarta en milisegundos en vez de esperar
    # cinco segundos y romper la reproducción con "database is locked".
    try:
        conn = sqlite3.connect(Path(db_path), timeout=0.2)
    except sqlite3.Error:
        with _TOUCH_LOCK:
            _TOUCH_AT.pop(touch_key, None)
        return
    try:
        conn.execute("PRAGMA busy_timeout = 200")
        conn.execute(
            """
            INSERT INTO stream_leases(media_id, session_id, client_ip,
                                      user_agent, release_id, last_seen)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(media_id, session_id) DO UPDATE SET
                client_ip = excluded.client_ip,
                user_agent = excluded.user_agent,
                release_id = COALESCE(excluded.release_id, stream_leases.release_id),
                last_seen = excluded.last_seen
            """,
            (
                media_id, session_id, client_ip, user_agent,
                int(release_id) if release_id is not None else None,
                current.isoformat(),
            ),
        )
        conn.commit()
    except sqlite3.Error:
        with _TOUCH_LOCK:
            _TOUCH_AT.pop(touch_key, None)
        return
    finally:
        conn.close()


def active(
    db_path: str,
    media_id: str,
    *,
    grace_seconds: int = 120,
    now: datetime | None = None,
) -> bool:
    current = now or _now()
    threshold = (current - timedelta(seconds=max(0, grace_seconds))).isoformat()
    with closing(connect(db_path)) as conn:
        row = conn.execute(
            """
            SELECT 1 FROM stream_leases
            WHERE media_id = ? AND last_seen >= ?
            LIMIT 1
            """,
            (media_id, threshold),
        ).fetchone()
    return row is not None


def release(db_path: str, media_id: str, session_id: str) -> int:
    with _TOUCH_LOCK:
        _TOUCH_AT.pop((str(db_path), media_id, session_id), None)
    with closing(connect(db_path)) as conn:
        cur = conn.execute(
            "DELETE FROM stream_leases WHERE media_id = ? AND session_id = ?",
            (media_id, session_id),
        )
        conn.commit()
    return cur.rowcount


def cleanup(db_path: str, *, before_seconds: int = 3600,
            now: datetime | None = None) -> int:
    current = now or _now()
    threshold = (current - timedelta(seconds=before_seconds)).isoformat()
    with closing(connect(db_path)) as conn:
        cur = conn.execute(
            "DELETE FROM stream_leases WHERE last_seen < ?", (threshold,)
        )
        conn.commit()
    return cur.rowcount
