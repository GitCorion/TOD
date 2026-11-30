"""Borrado de fuentes confirmadas muertas.

Solo actúa sobre releases que el chequeo de salud ha marcado ``dead`` hace un
tiempo, sin sesión activa, sin siembra vigente y sin hermano vivo para el mismo
título. Nunca toca descargas abandonadas ni completadas: esas siguen siendo
decisión del usuario o de qBittorrent.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from .db import connect

DEFAULT_OLDER_HOURS = 24
DEFAULT_LIMIT = 10
_ACTIVE_SEED_STATES = ("approved", "active", "seeding")


class DeadRead(Protocol):
    def torrents(self, category: str | None = None) -> list[dict]: ...


class DeadWrite(Protocol):
    def delete(self, info_hash: str, *, delete_files: bool = False) -> None: ...


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _qbit_can_delete(qbit_read: DeadRead | None, info_hash: str | None) -> bool:
    """No borrar un torrent que aún está sembrando o descargando con vida."""
    if qbit_read is None or not info_hash:
        return True
    try:
        torrents = qbit_read.torrents() or []
    except Exception:
        return False
    wanted = str(info_hash).lower()
    for torrent in torrents:
        if str(torrent.get("hash") or "").lower() != wanted:
            continue
        state = str(torrent.get("state") or "").lower()
        if "error" in state or "missing" in state:
            return True
        if "up" in state or "seed" in state or float(torrent.get("progress") or 0) >= 1:
            return False
    return True


def _candidates(
    db_path: str,
    *,
    older_hours: int,
    limit: int,
    qbit_read: DeadRead | None,
    now: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    cutoff = (now - timedelta(hours=max(0, older_hours))).isoformat()
    accepted: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT r.id AS release_id, r.asset_id, r.info_hash, r.tracker,
                   r.title, r.health_checked_at, m.key
            FROM releases r
            JOIN media_items m ON m.id = r.asset_id
            WHERE r.health = 'dead'
              AND r.health_checked_at IS NOT NULL
              AND r.health_checked_at <= ?
            ORDER BY r.health_checked_at ASC
            LIMIT ?
            """,
            (cutoff, max(1, limit) * 5),
        ).fetchall()
        for row in rows:
            item = dict(row)
            release_id = int(item["release_id"])
            asset_id = int(item["asset_id"])
            key = str(item["key"] or "")
            info_hash = str(item["info_hash"] or "")
            reason = None
            sibling = conn.execute(
                """
                SELECT 1 FROM releases
                WHERE asset_id = ? AND id <> ?
                  AND health IN ('alive', 'unknown', 'stale')
                  AND COALESCE(seeders, 0) >= 1
                LIMIT 1
                """,
                (asset_id, release_id),
            ).fetchone()
            if sibling is not None:
                reason = "hermano_vivo"
            if reason is None:
                active_seed = conn.execute(
                    """
                    SELECT 1 FROM seed_commitments
                    WHERE state IN (?, ?, ?)
                      AND (release_id = ? OR (? <> '' AND info_hash = ?))
                    LIMIT 1
                    """,
                    (*_ACTIVE_SEED_STATES, release_id, info_hash, info_hash),
                ).fetchone()
                if active_seed is not None:
                    reason = "siembra_activa"
            if reason is None:
                active_torrent = conn.execute(
                    """
                    SELECT 1 FROM torrents
                    WHERE state NOT IN ('removed', 'evicted')
                      AND (release_id = ? OR (? <> '' AND info_hash = ?))
                    LIMIT 1
                    """,
                    (release_id, info_hash, info_hash),
                ).fetchone()
                if active_torrent is not None:
                    reason = "torrent_activo"
            if reason is None:
                file_in_use = conn.execute(
                    """
                    SELECT 1 FROM torrent_files
                    WHERE release_id = ?
                      AND state NOT IN ('evicted', 'missing', 'unknown')
                      AND (local_path IS NOT NULL OR library_path IS NOT NULL)
                    LIMIT 1
                    """,
                    (release_id,),
                ).fetchone()
                if file_in_use is not None:
                    reason = "fichero_activo"
            if reason is None:
                # Proteger solo el fichero enlazado a ESTE release. Un .strm
                # local con otro torrent activo no tiene nada que ver.
                in_use = conn.execute(
                    """
                    SELECT 1 FROM media_items m
                    JOIN torrent_files f ON f.id = m.active_file_id
                    WHERE m.id = ? AND f.release_id = ?
                    LIMIT 1
                    """,
                    (asset_id, release_id),
                ).fetchone()
                if in_use is not None:
                    reason = "fichero_en_uso"
            if reason is None and not _qbit_can_delete(qbit_read, info_hash):
                reason = "qbit_activo"
            item["reason"] = reason
            if reason is None:
                accepted.append(item)
            else:
                skipped.append(
                    {"release_id": release_id, "key": key, "reason": reason}
                )
            if len(accepted) >= max(1, limit):
                break
    return accepted, skipped


def clean_dead(
    db_path: str,
    qbit_read: DeadRead | None = None,
    qbit_write: DeadWrite | None = None,
    *,
    out_dir: str | Path | None = None,
    older_hours: int = DEFAULT_OLDER_HOURS,
    limit: int = DEFAULT_LIMIT,
    dry_run: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Borra en qBittorrent y en la base las fuentes muertas confirmadas."""
    current = now or _now()
    report: dict[str, Any] = {
        "checked": 0,
        "deleted": [],
        "skipped": [],
        "strm_removed": [],
        "errors": [],
        "dry_run": dry_run,
    }
    candidates, skipped = _candidates(
        db_path,
        older_hours=older_hours,
        limit=limit,
        qbit_read=qbit_read,
        now=current,
    )
    report["checked"] = len(candidates) + len(skipped)
    report["skipped"] = skipped
    keys: list[str] = []

    with closing(connect(db_path)) as conn:
        for item in candidates:
            release_id = int(item["release_id"])
            info_hash = str(item["info_hash"] or "")
            if not dry_run and qbit_write is not None and info_hash:
                try:
                    qbit_write.delete(info_hash, delete_files=True)
                except Exception as exc:
                    report["errors"].append(
                        f"{info_hash[:12]}: {str(exc)[:150]}"
                    )
                    continue
            file_ids = [
                int(row["id"])
                for row in conn.execute(
                    "SELECT id FROM torrent_files WHERE release_id = ?",
                    (release_id,),
                ).fetchall()
            ]
            if not dry_run:
                stamp = current.isoformat()
                conn.execute(
                    "UPDATE torrents SET state='removed', qbit_state='removed', "
                    "updated_at=? WHERE release_id=? OR (? <> '' AND info_hash=?)",
                    (stamp, release_id, info_hash, info_hash),
                )
                if file_ids:
                    placeholders = ",".join("?" for _ in file_ids)
                    conn.execute(
                        "UPDATE torrent_files SET state='evicted', local_path=NULL, "
                        "library_path=NULL, updated_at=? WHERE id IN (" + placeholders + ")",
                        (stamp, *file_ids),
                    )
                    conn.execute(
                        "UPDATE media_items SET active_file_id=NULL, status='COLD' "
                        "WHERE active_file_id IN (" + placeholders + ")",
                        (*file_ids,),
                    )
                conn.execute(
                    "UPDATE seed_commitments SET state='cancelled', "
                    "reason='dead_release', completed_at=? "
                    "WHERE state IN (?, ?, ?) AND (release_id=? OR (? <> '' AND info_hash=?))",
                    (stamp, *_ACTIVE_SEED_STATES, release_id, info_hash, info_hash),
                )
                conn.execute("DELETE FROM releases WHERE id = ?", (release_id,))
            keys.append(str(item["key"] or ""))
            report["deleted"].append(
                {
                    "release_id": release_id,
                    "key": item["key"],
                 "info_hash": info_hash[:12] or None,
                }
            )
        if not dry_run:
            conn.commit()

    if not dry_run and out_dir:
        from .strm import prune_release_variant, prune_unplayable_keys

        try:
            report["strm_removed"] = prune_unplayable_keys(
                db_path, out_dir, keys, min_seeders=1
            )
        except Exception as exc:
            report["errors"].append(f"strm: {str(exc)[:150]}")
        # Un release muerto con hermano vivo no se borra de la base, pero su
        # acceso .strm tampoco debe seguir ofreciéndose en Jellyfin.
        for item in skipped:
            try:
                report["strm_removed"].extend(
                    prune_release_variant(
                        db_path, out_dir, int(item["release_id"]),
                        key=item.get("key"),
                    )
                )
            except Exception as exc:
                report["errors"].append(f"strm: {str(exc)[:150]}")
    return report
