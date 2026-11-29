"""Intenciones de reproducción.

Se separan del `seed_commitment`. Una intención es efímera: confirma que la
petición viene de un play, no de un escaneo o un probe.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any

from .db import connect


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create(
    db_path: str,
    media_id: str,
    *,
    source: str = "range",
    ttl_minutes: int = 5,
    client_ip: str | None = None,
    user_agent: str | None = None,
    release_id: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    import time
    current = now or _now()
    expires = current + timedelta(minutes=max(1, ttl_minutes))
    last_err = None
    for attempt in range(5):
        try:
            with closing(connect(db_path)) as conn:
                row = conn.execute(
                    """
                    SELECT * FROM play_intents
                    WHERE media_id = ? AND consumed_at IS NULL AND expires_at > ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (media_id, current.isoformat()),
                ).fetchone()
                if row:
                    # Cambiar de versión dentro de la ventana de una intención
                    # anterior no debe heredarse: cada release elegido necesita
                    # su propia marca de ready/primer byte.
                    same_release = (
                        release_id is None
                        or (
                            row["release_id"] is not None
                            and int(row["release_id"]) == int(release_id)
                        )
                    )
                    if same_release:
                        return dict(row)
                cur = conn.execute(
                    """
                    INSERT INTO play_intents(media_id, source, client_ip, user_agent,
                                             release_id, created_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        media_id,
                        source,
                        client_ip,
                        user_agent,
                        int(release_id) if release_id is not None else None,
                        current.isoformat(),
                        expires.isoformat(),
                    ),
                )
                conn.commit()
                return dict(
                    conn.execute(
                        "SELECT * FROM play_intents WHERE id = ?", (cur.lastrowid,)
                    ).fetchone()
                )
        except Exception as exc:
            last_err = exc
            time.sleep(0.1 * (attempt + 1))
    return {
        "id": 0,
        "media_id": media_id,
        "source": source,
        "release_id": release_id,
    }


def active(
    db_path: str, media_id: str, *, now: datetime | None = None
) -> dict[str, Any] | None:
    current = now or _now()
    with closing(connect(db_path)) as conn:
        row = conn.execute(
            """
            SELECT * FROM play_intents
            WHERE media_id = ? AND consumed_at IS NULL AND expires_at > ?
            ORDER BY id DESC LIMIT 1
            """,
            (media_id, current.isoformat()),
        ).fetchone()
    return dict(row) if row else None


def consume(
    db_path: str, intent_id: int, *, now: datetime | None = None
) -> bool:
    current = now or _now()
    with closing(connect(db_path)) as conn:
        cur = conn.execute(
            """
            UPDATE play_intents SET consumed_at = ?
            WHERE id = ? AND consumed_at IS NULL
            """,
            (current.isoformat(), intent_id),
        )
        conn.commit()
    return cur.rowcount > 0


def ready(
    db_path: str, intent_id: int, *, now: datetime | None = None
) -> None:
    """Marca el momento en que el stream está listo para enviar datos."""
    current = now or _now()
    with closing(connect(db_path)) as conn:
        conn.execute(
            "UPDATE play_intents SET ready_at = COALESCE(ready_at, ?) "
            "WHERE id = ?",
            (current.isoformat(), int(intent_id)),
        )
        conn.commit()


def first_byte(
    db_path: str, intent_id: int, *, now: datetime | None = None
) -> None:
    """Marca el primer byte enviado; no pisa una marca anterior."""
    current = now or _now()
    with closing(connect(db_path)) as conn:
        conn.execute(
            "UPDATE play_intents SET first_byte_at = COALESCE(first_byte_at, ?) "
            "WHERE id = ?",
            (current.isoformat(), int(intent_id)),
        )
        conn.commit()


def cleanup(db_path: str, *, now: datetime | None = None) -> int:
    current = now or _now()
    with closing(connect(db_path)) as conn:
        cur = conn.execute(
            "DELETE FROM play_intents WHERE expires_at <= ?", (current.isoformat(),)
        )
        conn.commit()
    return cur.rowcount
