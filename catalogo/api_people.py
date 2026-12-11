"""API de búsqueda, filmografía y monitorización de Personas."""

from __future__ import annotations

from typing import Any

from . import lists, naming, people, profiles
from .errors import WebError
from .jobs import JobConflict


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def handle(
    app: Any,
    parts: list[str],
    params: dict[str, str],
    body: dict[str, Any],
    *,
    client_ip: str = "",
    mutate: bool = False,
) -> tuple[int, Any] | None:
    db = app.db_path

    if parts == ["people"] and not mutate:
        return 200, {
            "items": people.list_monitored_people(db),
            "profiles": profiles.list_profiles(db),
            "root_folders": naming.list_root_folders(db),
            "tags": lists.list_tags(db),
        }

    if parts == ["people", "search"] and not mutate:
        try:
            result = people.search_people(
                db,
                app.config,
                params.get("q") or "",
                page=_int(params.get("page"), 1),
            )
        except Exception as exc:
            raise WebError(503, "no se pudo buscar en TMDB", str(exc)[:200]) from exc
        return 200, result

    if parts == ["people", "sync"]:
        if not mutate:
            raise WebError(405, "usa POST")
        try:
            job_id = app.runner.submit(
                "people-sync",
                {},
                requested_by=client_ip,
                allow_duplicate=False,
            )
        except JobConflict:
            job_id = None
        app.audit("web.person_sync", payload={"scope": "all", "job_id": job_id})
        return 202, {"job_id": job_id}

    if len(parts) >= 2 and parts[0] == "people":
        tmdb_id = _int(parts[1], 0)
        if tmdb_id <= 0:
            raise WebError(400, "persona inválida")

        if len(parts) == 2 and not mutate:
            try:
                detail = people.person_detail(db, app.config, tmdb_id)
            except Exception as exc:
                raise WebError(404, "persona no encontrada", str(exc)[:200]) from exc
            detail["profiles"] = profiles.list_profiles(db)
            detail["root_folders"] = naming.list_root_folders(db)
            detail["tags"] = lists.list_tags(db)
            return 200, detail

        if len(parts) == 3 and parts[2] == "monitor":
            if not mutate:
                raise WebError(405, "usa POST")
            try:
                saved = people.save_monitored_person(
                    db,
                    app.config,
                    {**body, "tmdb_id": tmdb_id},
                )
            except ValueError as exc:
                raise WebError(400, str(exc)) from exc
            except Exception as exc:
                raise WebError(503, "no se pudo guardar la persona", str(exc)[:200]) from exc
            job_id = None
            if body.get("sync_now", True) and saved.get("enabled"):
                try:
                    job_id = app.runner.submit(
                        "people-sync",
                        {"tmdb_id": tmdb_id},
                        requested_by=client_ip,
                        allow_duplicate=True,
                    )
                except JobConflict:
                    job_id = None
            app.audit(
                "web.person_monitor",
                payload={
                    "tmdb_id": tmdb_id,
                    "name": saved.get("name"),
                    "role_scope": saved.get("role_scope"),
                    "media_scope": saved.get("media_scope"),
                    "import_mode": saved.get("import_mode"),
                    "job_id": job_id,
                },
            )
            return 200, {"person": saved, "job_id": job_id}

        if len(parts) == 3 and parts[2] == "unmonitor":
            if not mutate:
                raise WebError(405, "usa POST")
            if body.get("delete", True):
                deleted = people.delete_monitored_person(db, tmdb_id)
                app.audit(
                    "web.person_unmonitor",
                    payload={"tmdb_id": tmdb_id, "deleted": deleted},
                )
                return 200, {"deleted": deleted, "tmdb_id": tmdb_id}
            updated = people.set_monitored_person_enabled(db, tmdb_id, False)
            app.audit(
                "web.person_unmonitor",
                payload={"tmdb_id": tmdb_id, "enabled": False},
            )
            return 200, {"person": updated, "tmdb_id": tmdb_id}

        if len(parts) == 3 and parts[2] == "sync":
            if not mutate:
                raise WebError(405, "usa POST")
            if people.get_monitored_person(db, tmdb_id) is None:
                raise WebError(404, "persona no monitorizada")
            try:
                job_id = app.runner.submit(
                    "people-sync",
                    {"tmdb_id": tmdb_id},
                    requested_by=client_ip,
                    allow_duplicate=True,
                )
            except JobConflict:
                job_id = None
            app.audit(
                "web.person_sync",
                payload={"tmdb_id": tmdb_id, "job_id": job_id},
            )
            return 202, {"tmdb_id": tmdb_id, "job_id": job_id}

        if len(parts) == 3 and parts[2] == "add":
            if not mutate:
                raise WebError(405, "usa POST")
            action = str(body.get("action") or "catalog")
            if action not in ("catalog", "library"):
                raise WebError(400, "acción no válida")
            try:
                result = people.add_person_credits(
                    db,
                    app.config,
                    tmdb_id,
                    media_scope=str(body.get("media_scope") or "both"),
                    role_scope=str(body.get("role_scope") or "all"),
                    action=action,
                    selected=body.get("items") if isinstance(body.get("items"), list) else None,
                )
            except Exception as exc:
                raise WebError(400, "no se pudieron añadir títulos", str(exc)[:200]) from exc
            app.audit(
                "web.person_add",
                payload={
                    "tmdb_id": tmdb_id,
                    "action": action,
                    "imported": result.get("imported", 0),
                    "existing": result.get("existing", 0),
                    "filtered": len(result.get("filtered") or []),
                },
            )
            return 200, result

    return None
