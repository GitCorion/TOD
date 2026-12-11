"""Poda de títulos que no superan el filtro de calidad.

Solo se borran películas sin fuente: sin releases, sin ficheros, fuera de
Radarr/Sonarr y sin `.strm` publicado. Los títulos que ya están en la
biblioteca o tienen una descarga nunca se tocan.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any

from . import quality_gate, strm_inventory
from .db import connect

MAX_DELETE = 5000


def _candidate_rows(db_path: str | Path) -> list[dict[str, Any]]:
    query = """
        SELECT m.id, m.key, m.title, m.year, m.runtime_seconds,
               m.overview, m.vote_average, m.vote_count, m.release_date,
               m.origin, m.popularity
        FROM media_items m
        WHERE m.kind = 'movie'
          AND m.library_added = 0
          AND NOT EXISTS (
              SELECT 1 FROM releases r WHERE r.asset_id = m.id
          )
          AND NOT EXISTS (
              SELECT 1 FROM torrent_files f WHERE f.asset_id = m.id
          )
          AND NOT EXISTS (
              SELECT 1 FROM library_files lf
              WHERE lf.kind = 'movie' AND lf.tmdb = m.tmdb
          )
        ORDER BY COALESCE(m.popularity, 0) DESC, m.title
    """
    with closing(connect(db_path)) as conn:
        return [dict(row) for row in conn.execute(query).fetchall()]


def find_rejects(
    db_path: str | Path,
    config: Any,
    *,
    limit: int = 0,
    rules: quality_gate.Rules | None = None,
) -> list[dict[str, Any]]:
    """Películas sin fuente que no pasarían el filtro si se importaran hoy."""
    rules = rules or quality_gate.load(db_path)
    published = strm_inventory.inventory(config.catalog_library)["keys"]
    items: list[dict[str, Any]] = []
    for row in _candidate_rows(db_path):
        if row["key"] in published:
            continue
        decision = quality_gate.evaluate(row, kind="movie", rules=rules)
        if decision.allowed:
            continue
        items.append(
            {
                "id": int(row["id"]),
                "key": row["key"],
                "title": row.get("title"),
                "year": row.get("year"),
                "origin": row.get("origin"),
                "popularity": row.get("popularity"),
                "runtime_seconds": row.get("runtime_seconds"),
                "vote_average": row.get("vote_average"),
                "vote_count": row.get("vote_count"),
                "reasons": list(decision.reasons),
                "reason": quality_gate.rejection_message(
                    str(row.get("title") or row["key"]), decision, rules
                ),
            }
        )
    if limit and limit > 0:
        items = items[: int(limit)]
    return items


def prune(
    db_path: str | Path,
    config: Any,
    *,
    dry_run: bool = True,
    limit: int = 0,
    rules: quality_gate.Rules | None = None,
) -> dict[str, Any]:
    """Borra las películas sin fuente que no superan el filtro."""
    items = find_rejects(db_path, config, limit=limit, rules=rules)
    removed: list[dict[str, Any]] = []
    if not dry_run and items:
        ids = [item["id"] for item in items[:MAX_DELETE]]
        placeholders = ",".join("?" for _ in ids)
        with closing(connect(db_path)) as conn:
            conn.execute(
                f"DELETE FROM media_items WHERE id IN ({placeholders})", ids
            )
            conn.commit()
        removed = [
            {
                "id": item["id"],
                "key": item["key"],
                "title": item.get("title"),
            }
            for item in items[:MAX_DELETE]
        ]
    return {
        "dry_run": bool(dry_run),
        "candidates": len(items),
        "removed": len(removed),
        "items": items,
        "deleted": removed,
    }
