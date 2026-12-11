"""HTTP mínimo y correcto para el gateway.

- /resolve?key=...  -> puntero actual (sin rutas ni secretos)
- /play?key=...     -> 200/206/304/416 si es local; 403 si es un torrent frío
- /play?key=...&download=1 -> permite arrancar la descarga de un torrent frío
- /sources?key=...  -> versiones disponibles, sin arrancar nada
- /status?key=...   -> progreso, velocidad, ETA y si se puede reproducir
- /catalog/lookup?path=... -> detecta un .strm y devuelve su estado
- /healthz          -> ok

Por defecto /play es solo lectura: un .strm de Jellyfin nunca inicia una
descarga. La app debe pedir `download=1` de forma explícita.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import threading
import time
import urllib.parse
from contextlib import closing
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import debrid, debrid_stream, language_settings, play_intents, stream_leases
from .config import media_type
from .db import connect
from .backend import BackendError, CapacityError, NoSource, ReleaseUnavailable
from .lookup import lookup_strm
from .log import get_logger
from .media_info import build_media_info
from .play_service import AdmissionDenied, EngineUnavailable, NoPeers, Warming
from .ranges import parse_range
from .resolver import Resolution, Resolver
from .status import (
    asset_status,
    asset_versions,
    is_release_compatible,
    local_ready_status,
)
from .stream import RangeNotSatisfiable, SeekNotReady, StreamTimeout
from .trackers import tracker_priority
from .version_match import DeviceCapabilities, match_release
from .torrent import DisabledBackend, TorrentBackend

CHUNK = 256 * 1024
LOG = get_logger(__name__)
# Espera máxima cuando Jellyfin arranca un prepare al darle a play. La
# primera fuente tiene margen para que el guardián decida (gracia 40 s +
# intervalo 5 s); las siguientes, menos, porque ya hay alternativa.
AUTO_PREPARE_WAIT = 55.0
AUTO_PREPARE_RETRY_WAIT = 25.0
AUTO_PREPARE_TOTAL_WAIT = 95.0
SOURCE_SEARCH_TTL = 300.0
# Al reintentar un release que acaba de fallar no esperamos los 5 min
# completos, pero tampoco machacamos al indexer en cada pulsación.
FORCED_SEARCH_TTL = 60.0
_SOURCE_SEARCH_LOCK = threading.Lock()
_SOURCE_SEARCH_AT: dict[str, float] = {}
_SOURCE_SEARCH_RESULT: dict[str, bool] = {}
# Los sondeos del overlay (1,5 s) y el panel llegan en ráfaga. Cachear el
# estado un segundo elimina consultas repetidas a qBittorrent sin ocultar
# cambios de buffer: cualquier poll posterior vuelve a leer datos vivos.
_STATUS_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_STATUS_CACHE_TTL = 1.0
_STATUS_CACHE_LOCK = threading.Lock()


class _NoProwlarr:
    """Stub para instalaciones que usan solo Jackett."""

    def indexers(self) -> list[dict]:
        return []

    def search(self, *args: Any, **kwargs: Any) -> list[dict]:
        return []

ADMISSION_MESSAGES = {
    "sin_espacio": "No hay espacio suficiente en disco para esta descarga.",
    "max_active": "Hay demasiadas descargas simultáneas en ese tracker.",
    "sin_peers": "La fuente no tiene peers disponibles.",
    "tracker_disabled": "Ese tracker está bloqueado.",
    "sin_politica": "No hay política de seed para ese tracker.",
    "sin_release": "No hay ninguna versión disponible.",
    "sin_tamano": "La fuente no tiene un tamaño válido.",
    "ya_en_curso": "Esa descarga ya está en curso.",
    "asset_not_found": "El título no existe en el catálogo.",
    "politica_sin_requisito": "La política del tracker no define seed mínimo.",
}


def error_message(error: str, reason: str | None = None) -> str:
    if error == "sin_fuente":
        return "No hay ninguna fuente reproducible para este título."
    if error == "admission_denied":
        if reason and reason.startswith("health_"):
            return "La fuente no está verificada como viva."
        return ADMISSION_MESSAGES.get(
            reason or "", "La descarga no cumple la política del tracker."
        )
    if error == "backend_disabled":
        return "El servicio de descargas no está activo."
    if error == "download_not_allowed":
        return "La descarga no está autorizada."
    if error == "warming":
        return "Conectando con la fuente; aún no hay datos."
    if error == "prepare_failed":
        return "No se pudo preparar la descarga."
    if error == "debrid_sin_enlace":
        return "La fuente de Debrid no tiene enlace disponible."
    return "No se pudo completar la operación."


class CatalogHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "catalogo/0.1"
    resolver: Resolver
    backend: TorrentBackend
    db_path: str
    play_intent_source: str = "range"
    play_service: Any | None = None

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_HEAD(self) -> None:
        self._serve(head=True)

    def do_GET(self) -> None:
        self._serve(head=False)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in ("/prepare", "/lease"):
            return self._text(405, "método no permitido", head=False)
        self._serve(head=False)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/lease":
            return self._text(405, "método no permitido", head=False)
        self._serve(head=False)

    @property
    def config(self) -> Any | None:
        app = getattr(self, "app", None)
        return getattr(app, "config", None)

    def _local_ready_status(self, key: str, status: dict) -> dict:
        """Aplica el rescate local al estado (ver ``local_ready_status``)."""
        return local_ready_status(self.resolver, key, status)

    def _is_compatible_release(
        self,
        release_id: int | None,
        fallback_name: str,
        capabilities: DeviceCapabilities,
        max_width: int | None,
        supports_4k: bool | None,
        supports_dv: bool | None,
    ) -> bool:
        release: Any = None
        if release_id is not None:
            try:
                with closing(connect(self.db_path)) as conn:
                    release = conn.execute(
                        "SELECT * FROM releases WHERE id = ?",
                        (int(release_id),),
                    ).fetchone()
            except Exception:
                release = None
        if release is None:
            release = {"quality": "", "title": fallback_name}
        try:
            return is_release_compatible(
                release,
                max_width=max_width,
                supports_4k=supports_4k,
                supports_dv=supports_dv,
            ) and match_release(release, capabilities).compatible
        except Exception:
            return True

    def _compatible_local_default(
        self,
        key: str,
        capabilities: DeviceCapabilities,
        max_width: int | None,
        supports_4k: bool | None,
        supports_dv: bool | None,
    ) -> Resolution | None:
        """Copia local/biblioteca que puede servir el .strm principal.

        ``Resolver.resolve`` ya prioriza ``library``/``local_seed`` sobre los
        torrents. El .strm principal debe respetar esa misma prioridad: si hay
        un fichero completo compatible, no tiene sentido elegir un release frío
        solo porque sea la única versión de la base de datos.
        """
        try:
            resolution = self.resolver.resolve(key)
        except Exception:
            return None
        if resolution.source not in ("library", "local_seed") or not resolution.path:
            return None
        compatible = self._is_compatible_release(
            resolution.release_id,
            Path(resolution.path).name,
            capabilities,
            max_width,
            supports_4k,
            supports_dv,
        )
        return resolution if compatible else None

    def _compatible_active_torrent_default(
        self,
        key: str,
        capabilities: DeviceCapabilities,
        max_width: int | None,
        supports_4k: bool | None,
        supports_dv: bool | None,
    ) -> int | None:
        """Respeta el torrent ya activo en descarga cuando es compatible con el cliente."""
        try:
            resolution = self.resolver.resolve(key)
        except Exception:
            return None
        if (
            resolution.source != "torrent"
            or resolution.reason != "active_file_torrent"
            or resolution.release_id is None
        ):
            return None
        rid = int(resolution.release_id)
        if self.play_service is not None and self.play_service.is_failed(rid):
            return None
        if not self._is_compatible_release(
            rid, "", capabilities, max_width, supports_4k, supports_dv
        ):
            return None
        return rid

    def _default_release_id(
        self,
        key: str,
        capabilities: DeviceCapabilities,
        max_width: int | None,
        supports_4k: bool | None,
        supports_dv: bool | None,
    ) -> int | None:
        """Versión por defecto del .strm multiversión: local/activo primero o menor válida."""
        if self._compatible_local_default(
            key, capabilities, max_width, supports_4k, supports_dv
        ) is not None:
            return None
        active_id = self._compatible_active_torrent_default(
            key, capabilities, max_width, supports_4k, supports_dv
        )
        if active_id is not None:
            return active_id
        try:
            _, best_id, _ = asset_versions(
                self.db_path,
                key,
                max_width=max_width,
                supports_4k=supports_4k,
                supports_dv=supports_dv,
                capabilities=capabilities,
                with_selection=True,
                prefer_smallest=True,
            )
        except Exception:
            return None
        return int(best_id) if best_id is not None else None

    def _alive_sources(self, key: str) -> int:
        with closing(connect(self.db_path)) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM releases r
                JOIN media_items m ON m.id = r.asset_id
                WHERE (m.key = ? OR m.media_id = ?)
                  AND r.health = 'alive'
                  AND COALESCE(r.seeders, 0) > 0
                """,
                (key, key),
            ).fetchone()
        return int(row["n"] if row is not None else 0)

    def _search_sources(self, key: str, *, force: bool = False) -> bool:
        """Busca fuentes al vuelo, una vez por título y ventana de tiempo.

        Permite un catálogo enorme: el `.strm` existe porque hay fuente, y
        si murió se reintenta en el momento de reproducir. Con ``force`` se
        salta la caché (salvo un margen corto) cuando el release fijado ha
        fallado al abrirlo.
        """
        config = self.config
        if config is None:
            return False
        now = time.monotonic()
        ttl = FORCED_SEARCH_TTL if force else SOURCE_SEARCH_TTL
        with _SOURCE_SEARCH_LOCK:
            last = _SOURCE_SEARCH_AT.get(key)
            if last is not None and now - last < ttl:
                return bool(_SOURCE_SEARCH_RESULT.get(key))
            _SOURCE_SEARCH_AT[key] = now
            _SOURCE_SEARCH_RESULT[key] = False

        with closing(connect(self.db_path)) as conn:
            row = conn.execute(
                "SELECT kind FROM media_items "
                "WHERE key = ? OR media_id = ? LIMIT 1",
                (key, key),
            ).fetchone()
        if row is None:
            return False
        kind = "series" if row["kind"] == "series" else "movie"

        try:
            from .bulk_sync import sync_sources
            from .jackett import JackettClient, JackettError
            from .prowlarr import ProwlarrClient, ProwlarrError

            try:
                prowlarr = ProwlarrClient.from_config(config)
            except ProwlarrError:
                prowlarr = _NoProwlarr()
            try:
                jackett = JackettClient.from_config(config)
            except JackettError:
                jackett = None
            report = sync_sources(
                self.db_path,
                prowlarr,
                jackett=jackett,
                limit=1,
                delay=0,
                min_seeders=1,
                key=key,
                kind=kind,
                recheck=True,
                parallel_queries=True,
                id_fallback=True,
            )
            found = bool(report.get("accepted"))
            print(
                f"source_search key={key} accepted={report.get('accepted', 0)} "
                f"errors={len(report.get('errors') or [])}",
                flush=True,
            )
        except Exception as exc:
            print(f"source_search key={key} failed: {str(exc)[:200]}", flush=True)
            found = False

        with _SOURCE_SEARCH_LOCK:
            _SOURCE_SEARCH_RESULT[key] = found
            _SOURCE_SEARCH_AT[key] = time.monotonic()
        return found

    def _search_sources_async(self, key: str) -> None:
        """Refresca fuentes en segundo plano sin bloquear el arranque del play."""
        if self.config is None:
            return
        now = time.monotonic()
        with _SOURCE_SEARCH_LOCK:
            last = _SOURCE_SEARCH_AT.get(key)
            if last is not None and now - last < SOURCE_SEARCH_TTL:
                return

        def _worker() -> None:
            try:
                self._search_sources(key)
            except Exception:
                pass

        threading.Thread(
            target=_worker,
            name=f"tod-source-refresh-{key}",
            daemon=True,
        ).start()

    def _serve(self, head: bool) -> None:
        parsed = urllib.parse.urlparse(self.path)
        params = {
            key: values[0]
            for key, values in urllib.parse.parse_qs(parsed.query).items()
        }
        if parsed.path == "/healthz":
            return self._json(200, {"status": "ok"}, head=head)
        if parsed.path not in (
            "/resolve", "/play", "/sources", "/status", "/media-info",
            "/catalog/lookup", "/prepare", "/lease",
        ):
            return self._text(404, "no encontrado", head=head)

        if parsed.path == "/catalog/lookup":
            path = (params.get("path") or "").strip()
            if not path:
                return self._text(400, "falta path", head=head)
            qbit = (
                self.play_service.qbit_write
                if self.play_service is not None
                else None
            )
            result = lookup_strm(
                self.db_path,
                path,
                qbit=qbit,
                resolver=self.resolver,
                allowed_roots=getattr(self, "strm_roots", None),
            )
            return self._json(200, result, head=head)

        key = (params.get("key") or "").strip()
        if not key:
            return self._text(400, "falta key", head=head)

        if parsed.path == "/lease":
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return self._json(
                    403, {"error": "lease_local_only"}, head=head
                )
            session_id = (params.get("session") or "medusa").strip()
            if self.command == "DELETE":
                removed = stream_leases.release(
                    self.db_path, key, session_id
                )
                return self._json(
                    200,
                    {
                        "released": bool(removed),
                        "key": key,
                        "session": session_id,
                    },
                    head=head,
                )
            if self.command != "POST":
                return self._text(405, "usa POST o DELETE", head=head)
            stream_leases.touch(
                self.db_path,
                key,
                session_id,
                client_ip=self.client_address[0],
                user_agent=self.headers.get("User-Agent"),
            )
            return self._json(
                200,
                {"leased": True, "key": key, "session": session_id},
                head=head,
            )

        if parsed.path == "/sources":
            return self._json(
                200, {"key": key, "sources": self.resolver.sources(key)},
                head=head,
            )

        release_id: int | None = None
        if params.get("release"):
            try:
                release_id = int(params["release"])
            except ValueError:
                return self._text(400, "release inválido", head=head)
        explicit_release = release_id is not None
        download_allowed = (params.get("download") or "").strip().lower() in (
            "1", "true", "yes", "on"
        )
        prefer_local = (params.get("prefer") or "").strip().lower() == "local"
        def _parse_bool_param(name: str) -> bool | None:
            raw = (params.get(name) or "").strip().lower()
            if raw in ("1", "true", "yes", "on"):
                return True
            if raw in ("0", "false", "no", "off"):
                return False
            return None

        max_width: int | None = None
        if params.get("max_width"):
            try:
                parsed_w = int(params["max_width"])
                if parsed_w > 0:
                    max_width = parsed_w
            except ValueError:
                pass
        supports_4k = _parse_bool_param("supports_4k")
        supports_dv = _parse_bool_param("supports_dv")
        capabilities = DeviceCapabilities.from_params(params)
        device_selection: dict[str, Any] | None = None
        if (
            parsed.path == "/prepare"
            and release_id is None
            and (
                max_width is not None
                or supports_4k is False
                or supports_dv is False
                or capabilities.profile_received
            )
        ):
            try:
                local_compat = False
                default_res = self.resolver.resolve(key)
                if default_res.source in ("library", "local_seed"):
                    rel_info: Any = None
                    if default_res.release_id is not None:
                        with closing(connect(self.db_path)) as conn:
                            rel_info = conn.execute(
                                "SELECT * FROM releases WHERE id = ?",
                                (int(default_res.release_id),),
                            ).fetchone()
                    if rel_info is None:
                        rel_info = {
                            "quality": "",
                            "title": Path(default_res.path or "").name,
                        }
                    local_compat = is_release_compatible(
                        rel_info,
                        max_width=max_width,
                        supports_4k=supports_4k,
                        supports_dv=supports_dv,
                    ) and match_release(rel_info, capabilities).compatible
                if not local_compat or capabilities.profile_received:
                    _, rec_id, device_selection = asset_versions(
                        self.db_path,
                        key,
                        max_width=max_width,
                        supports_4k=supports_4k,
                        supports_dv=supports_dv,
                        capabilities=capabilities,
                        with_selection=True,
                        prefer_smallest=True,
                    )
                    if rec_id is not None:
                        release_id = int(rec_id)
            except Exception:
                pass

        if parsed.path == "/prepare":
            if self.command != "POST":
                return self._text(405, "usa POST", head=head)
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return self._json(
                    403,
                    {"error": "prepare_local_only"},
                    head=head,
                )
            if self.play_service is None:
                return self._json(
                    503,
                    {"error": "backend_disabled", "key": key, "message": error_message("backend_disabled")},
                    head=head,
                )
            started = time.monotonic()
            runtime_raw = (params.get("runtime") or "").strip()
            if runtime_raw:
                try:
                    runtime_seconds = int(float(runtime_raw))
                except (TypeError, ValueError):
                    runtime_seconds = 0
                if 60 <= runtime_seconds <= 24 * 3600:
                    with closing(connect(self.db_path)) as conn:
                        conn.execute(
                            """
                            UPDATE media_items SET runtime_seconds = ?
                            WHERE key = ? OR media_id = ?
                            """,
                            (runtime_seconds, key, key),
                        )
                        conn.commit()

            def _prepared(status: int, payload: dict, **kwargs: Any) -> None:
                detail = payload.get("error") or payload.get("release_id")
                print(
                    f"prepare key={key} release={release_id} "
                    f"-> {status} {detail} "
                    f"in {time.monotonic() - started:.2f}s",
                    flush=True,
                )
                return self._json(status, payload, head=head, **kwargs)

            # Camino rápido: si ya está en local/archivo no hay que
            # admitir, descargar ni consultar qBittorrent. La app recibe 202
            # al instante y luego consulta /status.
            if release_id is not None:
                try:
                    pinned = self.resolver.resolve_release(key, release_id)
                except Exception:
                    pinned = None
                if pinned is not None and pinned.source in ("library", "local_seed"):
                    status = asset_status(
                        self.db_path, key,
                        release_id=pinned.release_id, qbit=None,
                        capabilities=capabilities,
                    )
                    if status is not None:
                        status = self._local_ready_status(key, status)
                    return _prepared(
                        202,
                        {
                            "prepared": True,
                            "already_available": True,
                            "key": key,
                            "release_id": pinned.release_id,
                            "info_hash": pinned.info_hash,
                            "status": status,
                        },
                    )
                if pinned is not None and (
                    pinned.source == "unavailable"
                    or pinned.health in ("dead", "stale")
                ):
                    # Una elección manual nunca se sustituye por otra versión
                    # "ya disponible": se anuncia el estado real y se ofrecen
                    # alternativas para que el cliente decida.
                    pinned_status = asset_status(
                        self.db_path, key, release_id=release_id, qbit=None,
                        capabilities=capabilities,
                    ) or {}
                    return _prepared(
                        503,
                        {
                            "error": "release_unavailable",
                            "message": (
                                "La versión elegida no está disponible; "
                                "elige otra de la lista."
                            ),
                            "key": key,
                            "release_id": release_id,
                            "reason": pinned.reason,
                            "versions": pinned_status.get("versions") or [],
                            "recommended_release_id": pinned_status.get(
                                "recommended_release_id"
                            ),
                            "selection": pinned_status.get("selection"),
                        },
                        extra_headers={"Retry-After": "30"},
                    )
            if release_id is None:
                resolution = self.resolver.resolve(key)
                if (
                    resolution.source == "unavailable"
                    or resolution.health in ("dead", "stale")
                ) and self._search_sources(key):
                    resolution = Resolver(self.db_path).resolve(key)
                if resolution.source in ("library", "local_seed"):
                    status = asset_status(
                        self.db_path, key,
                        release_id=resolution.release_id, qbit=None,
                        capabilities=capabilities,
                    )
                    if status is not None:
                        status = self._local_ready_status(key, status)
                    return _prepared(
                        202,
                        {
                            "prepared": True,
                            "already_available": True,
                            "key": key,
                            "release_id": resolution.release_id,
                            "info_hash": resolution.info_hash,
                            "status": status,
                        },
                    )
                if resolution.source == "unavailable":
                    return _prepared(
                        503,
                        {
                            "error": "sin_fuente",
                            "message": "No hay ninguna fuente reproducible para este título.",
                            "key": key,
                            "reason": resolution.reason,
                        },
                        extra_headers={"Retry-After": "30"},
                    )

            play_intents.create(
                self.db_path,
                key,
                source="manual",
                release_id=release_id,
                client_ip=self.client_address[0],
                user_agent=self.headers.get("User-Agent"),
            )
            stream_leases.touch(
                self.db_path,
                key,
                f"prepare:{self.client_address[0]}",
                release_id=release_id,
                client_ip=self.client_address[0],
                user_agent=self.headers.get("User-Agent"),
            )
            prepare_deadline = started + 28.0
            ensure_sig = inspect.signature(self.play_service.ensure).parameters
            ensure_extra: dict[str, Any] = {}
            if 'fetch_timeout' in ensure_sig or any(
                param.kind == inspect.Parameter.VAR_KEYWORD for param in ensure_sig.values()
            ):
                ensure_extra['fetch_timeout'] = 10.0
            if 'deadline' in ensure_sig or any(
                param.kind == inspect.Parameter.VAR_KEYWORD for param in ensure_sig.values()
            ):
                ensure_extra['deadline'] = prepare_deadline
            try:
                try:
                    handle = self.play_service.ensure(
                        key,
                        release_id=release_id,
                        force=True,
                        **ensure_extra,
                    )
                except (NoSource, ReleaseUnavailable) as exc:
                    if explicit_release:
                        # La versión elegida a mano no se cambia por otra en
                        # silencio: se ofrecen alternativas para que el cliente
                        # decida (contrato Medusa /status).
                        alt_status = asset_status(
                            self.db_path, key, release_id=release_id,
                            qbit=None, capabilities=capabilities,
                        ) or {}
                        return _prepared(
                            503,
                            {
                                "error": "release_unavailable",
                                "message": (
                                    "La versión elegida no está disponible; "
                                    "elige otra de la lista."
                                ),
                                "key": key,
                                "release_id": release_id,
                                "detail": str(exc)[:200],
                                "versions": alt_status.get("versions") or [],
                                "recommended_release_id": alt_status.get(
                                    "recommended_release_id"
                                ),
                                "selection": alt_status.get("selection"),
                            },
                            extra_headers={"Retry-After": "30"},
                        )
                    # Si no hubo elección manual y ya existe copia local,
                    # servirla al instante.
                    default_res = self.resolver.resolve(key)
                    if default_res.source in ("library", "local_seed"):
                        status = asset_status(
                            self.db_path, key,
                            release_id=default_res.release_id, qbit=None,
                            capabilities=capabilities,
                        )
                        if status is not None:
                            status = self._local_ready_status(key, status)
                        return _prepared(
                            202,
                            {
                                "prepared": True,
                                "already_available": True,
                                "key": key,
                                "release_id": default_res.release_id,
                                "info_hash": default_res.info_hash,
                                "status": status,
                            },
                        )
                    # El release principal puede estar muerto o sin pares
                    # aunque el tracker lo anuncie vivo. Buscamos alternativas
                    # una vez y reintentamos la mejor.
                    if time.monotonic() >= prepare_deadline:
                        raise
                    self._search_sources(key, force=True)
                    handle = self.play_service.ensure(
                        key,
                        release_id=None,
                        force=True,
                        **ensure_extra,
                    )
                    # Reflejar la fuente que realmente se ha elegido.
                    release_id = handle.get("release_id")
            except AdmissionDenied as exc:
                if exc.decision.get("reason") == "tracker_disabled":
                    tracker = None
                    if release_id is not None:
                        with closing(connect(self.db_path)) as conn:
                            row = conn.execute(
                                "SELECT tracker FROM releases WHERE id = ?",
                                (int(release_id),),
                            ).fetchone()
                        tracker = row["tracker"] if row is not None else None
                    return _prepared(
                        503,
                        {
                            "error": "tracker_blocked",
                            "message": (
                                f"El tracker {tracker} está bloqueado en TOD."
                                if tracker else
                                "El tracker está bloqueado en TOD."
                            ),
                            "key": key,
                            "release_id": release_id,
                            "tracker": tracker,
                        },
                        extra_headers={"Retry-After": "30"},
                    )
                return _prepared(
                    503,
                    {"error": "admission_denied", "message": error_message("admission_denied", exc.decision.get("reason")), **exc.decision},
                    extra_headers={"Retry-After": "30"},
                )
            except NoSource as exc:
                if exc.attempts and all(
                    str(attempt.get("reason") or "") == "tracker_disabled"
                    for attempt in exc.attempts
                ):
                    tracker = exc.attempts[0].get("tracker")
                    return _prepared(
                        503,
                        {
                            "error": "tracker_blocked",
                            "message": (
                                f"El tracker {tracker} está bloqueado en TOD."
                                if tracker else
                                "El tracker está bloqueado en TOD."
                            ),
                            "key": key,
                            "tracker": tracker,
                            "attempts": exc.attempts[:6],
                        },
                        extra_headers={"Retry-After": "30"},
                    )
                return _prepared(
                    503,
                    {
                        "error": "sin_fuente",
                        "message": "No hay ninguna fuente reproducible para este título.",
                        "key": key,
                        "detail": str(exc)[:200],
                        "attempts": exc.attempts[:6],
                    },
                    extra_headers={"Retry-After": "30"},
                )
            except CapacityError as exc:
                return _prepared(
                    503,
                    {
                        "error": "capacity",
                        "message": "Hay demasiadas descargas activas. Espera o cancela una.",
                        "key": key,
                        "detail": str(exc)[:200],
                    },
                    extra_headers={"Retry-After": "60"},
                )
            except ReleaseUnavailable as exc:
                return _prepared(
                    503,
                    {
                        "error": "sin_fuente",
                        "message": "No hay ninguna fuente reproducible para este título.",
                        "key": key,
                        "release_id": exc.release_id,
                        "tracker": exc.tracker,
                        "detail": str(exc)[:200],
                    },
                    extra_headers={"Retry-After": "30"},
                )
            except Exception as exc:
                return _prepared(
                    503,
                    {"error": "prepare_failed", "message": error_message("prepare_failed"), "detail": str(exc)[:200]},
                )
            # Sin qBittorrent: el estado vivo lo pide la app a /status.
            status = asset_status(
                self.db_path, key, release_id=release_id, qbit=None,
                capabilities=capabilities,
            )
            return _prepared(
                202,
                {
                    "prepared": True,
                    "device_selection": device_selection,
                    "key": key,
                    "release_id": release_id,
                    "info_hash": handle.get("info_hash"),
                    "status": status,
                },
            )

        if parsed.path == "/status":
            if release_id is None:
                release_id = self._default_release_id(
                    key, capabilities, max_width, supports_4k, supports_dv
                )
            qbit = (
                self.play_service.qbit_write
                if self.play_service is not None
                else None
            )
            cache_key = (
                str(self.db_path), key, release_id, max_width, supports_4k,
                supports_dv, params.get("device") or "", qbit is not None,
            )
            now_mono = time.monotonic()
            with _STATUS_CACHE_LOCK:
                cached = _STATUS_CACHE.get(cache_key)
            if cached is not None and now_mono - cached[0] < _STATUS_CACHE_TTL:
                status = cached[1]
            else:
                status = asset_status(
                    self.db_path,
                    key,
                    release_id=release_id,
                    qbit=qbit,
                    max_width=max_width,
                    supports_4k=supports_4k,
                    supports_dv=supports_dv,
                    capabilities=capabilities,
                )
                if status is not None:
                    with _STATUS_CACHE_LOCK:
                        if len(_STATUS_CACHE) > 512:
                            _STATUS_CACHE.clear()
                        _STATUS_CACHE[cache_key] = (now_mono, status)
            if status is None:
                return self._json(
                    404, {"error": "sin_estado", "key": key}, head=head
                )
            # El rescate local sólo aplica a la consulta sin release: si el
            # cliente pidió una versión concreta, hay que conservar su estado
            # real (por ejemplo UNAVAILABLE / stream_bad_swarm en cooldown)
            # para que el plugin pueda anunciarlo y ofrecer alternativas.
            if release_id is None:
                status = self._local_ready_status(key, status)
            if (
                not head
                and debrid.enabled(self.config)
                and status.get("stream_ready")
                and status.get("source") in ("library", "local_seed")
            ):
                try:
                    resolved = (
                        self.resolver.resolve_release(key, release_id)
                        if release_id is not None
                        else self.resolver.resolve(key)
                    )
                    if resolved.source in ("library", "local_seed") and resolved.path:
                        debrid_stream.prewarm(
                            self.config, resolved.path, size=resolved.size
                        )
                except Exception:
                    pass
            return self._json(200, status, head=head)

        if parsed.path == "/media-info":
            config = self.config
            if release_id is None:
                release_id = self._default_release_id(
                    key, capabilities, max_width, supports_4k, supports_dv
                )
            roots = None
            if config is not None and hasattr(config, "content_roots"):
                try:
                    roots = config.content_roots()
                except Exception:
                    roots = None
            info = build_media_info(
                self.db_path, key, release_id=release_id, roots=roots
            )
            if info is None:
                return self._json(
                    404, {"error": "sin_media_info", "key": key}, head=head
                )
            if not head and debrid.enabled(config):
                debrid_stream.prewarm(
                    config, info.get("local_path"), size=info.get("size_bytes")
                )
            # Con Real-Debrid el fichero se sirve desde /play: no se anuncia
            # local_path para que el plugin no reescriba el .strm al montaje.
            debrid_stream.hide_local_path(config, info)
            return self._json(200, info, head=head)

        # El .strm principal (sin release) resuelve dinámicamente en CADA
        # petición: por defecto gana la versión más pequeña que se puede
        # reproducir ya. NO se fija ningún pin persistente: mañana, con otro
        # dispositivo o con otra fuente local, puede salir otra.
        if prefer_local and release_id is None:
            # Variante individual de la copia local/biblioteca: no debe caer
            # al release ni al torrent si esa copia no está disponible.
            resolution = self.resolver.resolve(key)
            if (
                resolution.source not in ("library", "local_seed")
                or not resolution.path
            ):
                return self._json(
                    503,
                    {
                        "error": "local_not_available",
                        "message": (
                            "La copia local de esta versión no está disponible."
                        ),
                        "key": key,
                    },
                    head=head,
                    extra_headers={"Retry-After": "30"},
                )
        else:
            if parsed.path == "/play" and release_id is None:
                best_id = self._default_release_id(
                    key, capabilities, max_width, supports_4k, supports_dv
                )
                if best_id is not None:
                    release_id = int(best_id)

            resolution = (
                self.resolver.resolve_release(key, release_id)
                if release_id is not None
                else self.resolver.resolve(key)
            )
        if (
            parsed.path == "/play"
            and not head
            and (download_allowed or self.headers.get("Range"))
        ):
            needs_search = (
                resolution.source == "unavailable"
                or (
                    resolution.source == "torrent"
                    and self._alive_sources(key) == 0
                )
            )
            if needs_search and self._search_sources(key):
                resolution = (
                    self.resolver.resolve_release(key, release_id)
                    if release_id is not None
                    else self.resolver.resolve(key)
                )
            elif not needs_search and resolution.source == "torrent":
                self._search_sources_async(key)
        if parsed.path == "/play" and not head and self.headers.get("Range"):
            ua = self.headers.get("User-Agent") or ""
            session_id = (
                f"{self.client_address[0]}:"
                f"{hashlib.sha1(ua.encode()).hexdigest()[:10]}"
            )
            stream_leases.touch(
                self.db_path,
                resolution.key,
                session_id,
                release_id=release_id or resolution.release_id,
                client_ip=self.client_address[0],
                user_agent=ua or None,
            )
        if parsed.path == "/resolve":
            return self._json(200, resolution.public(), head=head)

        if resolution.source in ("library", "local_seed"):
            if not resolution.path:
                return self._text(503, "sin ruta local", head=head)
            # Rama opcional de Real-Debrid: solo si el interruptor está activo
            # y la ruta vive bajo un montaje fuse.rclone. Si algo falla,
            # try_serve devuelve False y se sirve el montaje como siempre.
            served = False
            if not head:
                try:
                    served = debrid_stream.try_serve(
                        self, self.config, resolution,
                        metric_key=resolution.key,
                        metric_release_id=release_id or resolution.release_id,
                    )
                except Exception:
                    # La reproducción nunca debe romperse por el camino extra:
                    # cualquier fallo inesperado cae al fichero local.
                    LOG.exception(
                        "debrid: fallo inesperado en %s", resolution.key
                    )
            if served:
                return
            try:
                return serve_local_file(
                    self, resolution.path, head=head,
                    metric_key=resolution.key,
                    metric_release_id=release_id or resolution.release_id,
                    metric_source=resolution.source,
                )
            except FileNotFoundError:
                return self._text(404, "fichero no disponible", head=head)

        if resolution.source == "arr":
            # Descarga en curso del *arr: se adopta para reproducir y se
            # fuerza para saltar la cola del cliente. El *arr sigue siendo
            # el dueño de la siembra y de la importación posterior.
            if not head and not download_allowed and not self.headers.get("Range"):
                # Un escaneo de Jellyfin no debe arrancar la descarga.
                return self._json(
                    503,
                    {"error": "arr_no_range", "key": resolution.key,
                     "message": "La descarga del arr está en cola."},
                    head=head,
                    extra_headers={"Retry-After": "10"},
                )
            if self.play_service is None:
                return self._json(
                    503,
                    {"error": "backend_disabled", "key": resolution.key,
                     "message": error_message("backend_disabled")},
                    head=head,
                )
            if not resolution.info_hash or resolution.file_index is None:
                return self._json(
                    503,
                    {"error": "arr_sin_fichero", "key": resolution.key,
                     "message": "La descarga del arr aún no tiene fichero."},
                    head=head,
                    extra_headers={"Retry-After": "10"},
                )
            intent = play_intents.create(
                self.db_path,
                resolution.key,
                source=self.play_intent_source,
                release_id=resolution.release_id,
                client_ip=self.client_address[0],
                user_agent=self.headers.get("User-Agent"),
            )
            write = self.play_service.qbit_write
            force = getattr(write, "set_force_start", None)
            if callable(force):
                try:
                    force(resolution.info_hash, True)
                except Exception:
                    pass
            resume = getattr(write, "resume", None)
            if callable(resume):
                try:
                    resume(resolution.info_hash)
                except Exception:
                    pass
            start, end = self._parse_play_range(resolution)
            if start is None:
                return self._json(
                    416, {"error": "range_invalid", "key": resolution.key},
                    head=head,
                )
            handle = {
                "media_id": resolution.key,
                "info_hash": resolution.info_hash,
                "file_index": resolution.file_index,
                "save_path": resolution.save_path,
                "release_id": None,
            }
            handle["media_id"] = resolution.key
            try:
                self.play_service.stream_prepared(
                    self, handle, start, end, intent_id=intent["id"]
                )
            except RangeNotSatisfiable:
                return self._json(
                    416, {"error": "range_invalid", "key": resolution.key},
                    head=head,
                )
            except StreamTimeout as exc:
                return self._json(
                    503,
                    {"error": "warming",
                     "message": "La descarga del arr está arrancando.",
                     "key": resolution.key,
                     "detail": str(exc)[:200]},
                    head=head,
                    extra_headers={"Retry-After": "5"},
                )
            return None

        if resolution.source == "torrent":
            prepared = self._torrent_prepared(resolution)
            auto_prepare = False
            if not prepared:
                if head:
                    return self._json(
                        503,
                        {"error": "cold_head", "key": resolution.key},
                        head=head,
                        extra_headers={"Retry-After": "5"},
                    )
                if not download_allowed:
                    # Jellyfin no llama a /prepare. Una petición con Range
                    # es un reproductor pidiendo vídeo, no un escaneo: se
                    # autoriza el arranque aunque no haya API key de Jellyfin.
                    # La sesión activa sigue siendo la señal preferente.
                    auto_prepare = self._auto_prepare_allowed(
                        resolution.key, resolution
                    )
                    if not auto_prepare and self.headers.get("Range"):
                        auto_prepare = True
                    if not auto_prepare:
                        return self._json(
                            403,
                            {
                                "error": "download_not_allowed",
                                "message": "La descarga no está autorizada.",
                                "key": resolution.key,
                                "reason": resolution.reason,
                                "release_id": resolution.release_id,
                            },
                            head=head,
                            extra_headers={"X-Catalogo-Download": "disabled"},
                        )
                if not self.headers.get("Range"):
                    return self._json(
                        503,
                        {"error": "cold_no_range", "key": resolution.key},
                        head=head,
                        extra_headers={"Retry-After": "5"},
                    )
            elif not head and self.headers.get("Range"):
                # Ya se pidió Prepare y el reproductor está pidiendo vídeo.
                # Si aún no hay buffer, esperar aquí evita que ffmpeg reciba
                # un 503 por una carrera de arranque y marque la fuente como
                # fallida durante cinco minutos.
                auto_prepare = True
            if self.play_service is None:
                intent = play_intents.create(
                    self.db_path,
                    resolution.key,
                    source=self.play_intent_source,
                    release_id=resolution.release_id,
                    client_ip=self.client_address[0],
                    user_agent=self.headers.get("User-Agent"),
                )
                return self._json(
                    503,
                    {
                        "error": "backend_disabled",
                        "message": "El servicio de descargas no está activo.",
                        "key": resolution.key,
                        "reason": resolution.reason,
                        "release_id": resolution.release_id,
                        "file_index": resolution.file_index,
                        "play_intent_id": intent["id"],
                    },
                    head=head,
                    extra_headers={"Retry-After": "5"},
                )
            if (
                resolution.source == "torrent"
                and resolution.release_id is not None
                and self.play_service is not None
                and self.play_service.is_failed(resolution.release_id)
                and self.play_service.has_progress(resolution.info_hash)
            ):
                # Un fallo transitorio de arranque no debe bloquear cinco
                # minutos una fuente que ya está descargando.
                self.play_service.clear_failed(resolution.release_id)
                print(
                    f"retry_failed_release key={resolution.key} "
                    f"release={resolution.release_id} reason=progress",
                    flush=True,
                )
            candidates = self._candidate_release_ids(
                resolution.key, release_id
            )
            if not candidates and release_id is not None:
                failed = (
                    self.play_service is not None
                    and self.play_service.is_failed(release_id)
                )
                if not failed:
                    candidates = [release_id]
            errors: list[dict[str, Any]] = []
            warming_error: dict[str, Any] | None = None
            seek_error: dict[str, Any] | None = None
            engine_error: dict[str, Any] | None = None
            prepare_waiting: dict[str, Any] | None = None
            prepare_deadline = (
                time.monotonic() + AUTO_PREPARE_TOTAL_WAIT
                if auto_prepare
                else None
            )
            for candidate_id in candidates:
                try:
                    candidate = self.resolver.resolve_release(
                        resolution.key, candidate_id
                    )
                except Exception as exc:
                    errors.append(
                        {"release_id": candidate_id, "error": str(exc)[:200]}
                    )
                    continue
                if candidate.source in ("library", "local_seed"):
                    if not candidate.path:
                        errors.append(
                            {"release_id": candidate_id,
                             "error": "sin_ruta_local"}
                        )
                        continue
                    try:
                        return serve_local_file(
                            self, candidate.path, head=head,
                            metric_key=candidate.key,
                            metric_release_id=candidate_id,
                            metric_source=candidate.source,
                        )
                    except FileNotFoundError:
                        errors.append(
                            {"release_id": candidate_id,
                             "error": "fichero_no_disponible"}
                        )
                        continue
                if candidate.source != "torrent":
                    errors.append(
                        {"release_id": candidate_id,
                         "error": f"source_{candidate.source}"}
                    )
                    continue
                start, end = self._parse_play_range(candidate)
                if start is None:
                    errors.append(
                        {"release_id": candidate_id,
                         "error": "range_invalid"}
                    )
                    continue
                intent = play_intents.create(
                    self.db_path,
                    resolution.key,
                    source=self.play_intent_source,
                    release_id=candidate_id,
                    client_ip=self.client_address[0],
                    user_agent=self.headers.get("User-Agent"),
                )
                handle = None
                try:
                    handle = self.play_service.ensure(
                        resolution.key, release_id=candidate_id
                    )
                    if auto_prepare:
                        print(
                            f"auto_prepare key={resolution.key} "
                            f"release={candidate_id}",
                            flush=True,
                        )
                        remaining = (
                            prepare_deadline - time.monotonic()
                            if prepare_deadline is not None
                            else AUTO_PREPARE_WAIT
                        )
                        if remaining <= 0:
                            prepare_waiting = prepare_waiting or {
                                "error": "auto_prepare_waiting",
                                "message": (
                                    "Preparando la fuente; vuelve a "
                                    "intentarlo en unos segundos."
                                ),
                                "key": resolution.key,
                                "release_id": candidate_id,
                            }
                            break
                        wait_timeout = min(
                            AUTO_PREPARE_WAIT
                            if not errors
                            else AUTO_PREPARE_RETRY_WAIT,
                            remaining,
                        )
                        if not self.play_service.wait_stream_ready(
                            handle, timeout=wait_timeout
                        ):
                            # Esta fuente no llegó a buffer en su ventana:
                            # se libera y se prueba la siguiente sin
                            # devolver un 503 que obligue a Jellyfin a
                            # repetir toda la petición.
                            self.play_service.discard_failed(handle)
                            prepare_waiting = prepare_waiting or {
                                "error": "auto_prepare_waiting",
                                "message": (
                                    "Preparando la fuente; vuelve a "
                                    "intentarlo en unos segundos."
                                ),
                                "key": resolution.key,
                                "release_id": candidate_id,
                            }
                            errors.append(
                                {
                                    "release_id": candidate_id,
                                    "error": "auto_prepare_timeout",
                                    "waited_s": round(wait_timeout, 1),
                                }
                            )
                            continue
                    else:
                        self.play_service.preflight(handle)
                    print(
                        f"stream key={resolution.key} release={candidate_id} "
                        f"range={start}-{end} source=torrent "
                        f"auto_prepare={auto_prepare}",
                        flush=True,
                    )
                    handle["media_id"] = resolution.key
                    self.play_service.stream_prepared(
                        self, handle, start, end, intent_id=intent["id"]
                    )
                    return None
                except RangeNotSatisfiable:
                    errors.append(
                        {"release_id": candidate_id,
                         "error": "range_invalid"}
                    )
                except AdmissionDenied as exc:
                    errors.append(
                        {"release_id": candidate_id,
                         "error": "admission_denied",
                         **exc.decision}
                    )
                except Warming as exc:
                    # Tiene pares pero aún no hay datos: no se pausa. Se
                    # apunta y se prueba otro candidato ya disponible.
                    warming_error = warming_error or {
                        "error": "warming",
                        "message": "Conectando con la fuente; aún no hay datos.",
                        "key": resolution.key,
                        "release_id": candidate_id,
                        "detail": str(exc)[:200],
                    }
                    errors.append(
                        {
                            "release_id": candidate_id,
                            "error": "warming",
                            "detail": str(exc)[:200],
                        }
                    )
                    continue
                except SeekNotReady as exc:
                    # qBittorrent descarga en orden y no puede priorizar
                    # una pieza suelta: no se bloquea al reproductor.
                    seek_error = seek_error or {
                        "error": "seek_not_ready",
                        "message": (
                            "La fuente todavía no llega a ese punto; "
                            "se está descargando en orden."
                        ),
                        "key": resolution.key,
                        "release_id": candidate_id,
                        "position": exc.position,
                        "available": exc.available,
                    }
                    errors.append(
                        {
                            "release_id": candidate_id,
                            "error": "seek_not_ready",
                            "position": exc.position,
                            "available": exc.available,
                        }
                    )
                    continue
                except StreamTimeout as exc:
                    warming_error = warming_error or {
                        "error": "warming",
                        "message": "Conectando con la fuente; aún no hay datos.",
                        "key": resolution.key,
                        "release_id": candidate_id,
                        "detail": str(exc)[:200],
                    }
                    errors.append(
                        {
                            "release_id": candidate_id,
                            "error": "stream_timeout",
                            "detail": str(exc)[:200],
                        }
                    )
                    continue
                except EngineUnavailable as exc:
                    # qBittorrent caído o reiniciándose: ninguna fuente
                    # puede arrancar ahora mismo. Se responde 503 corto.
                    engine_error = engine_error or {
                        "error": "engine_unavailable",
                        "message": (
                            "El motor de descargas no responde; "
                            "se reintentará solo."
                        ),
                        "key": resolution.key,
                        "detail": str(exc)[:200],
                    }
                    errors.append(
                        {
                            "release_id": candidate_id,
                            "error": "engine_unavailable",
                            "detail": str(exc)[:200],
                        }
                    )
                    continue
                except (NoPeers, BackendError) as exc:
                    if handle is not None:
                        self.play_service.discard_failed(handle)
                    errors.append(
                        {
                            "release_id": candidate_id,
                            "error": type(exc).__name__,
                            "detail": str(exc)[:200],
                        }
                    )
            if warming_error is not None:
                return self._json(
                    503,
                    warming_error,
                    head=head,
                    extra_headers={"Retry-After": "5"},
                )
            if prepare_waiting is not None:
                return self._json(
                    503,
                    {**prepare_waiting, "attempts": errors[:6]},
                    head=head,
                    extra_headers={"Retry-After": "10"},
                )
            if seek_error is not None:
                return self._json(
                    503,
                    {**seek_error, "attempts": errors[:6]},
                    head=head,
                    extra_headers={
                        "Retry-After": "15",
                        "X-Catalogo-Seek": "pending",
                    },
                )
            if engine_error is not None:
                return self._json(
                    503,
                    {**engine_error, "attempts": errors[:6]},
                    head=head,
                    extra_headers={"Retry-After": "20"},
                )
            if errors and all(
                str(error.get("reason") or "") == "tracker_disabled"
                for error in errors
            ):
                return self._json(
                    503,
                    {
                        "error": "tracker_blocked",
                        "message": (
                            "Todas las fuentes son de trackers bloqueados."
                        ),
                        "key": resolution.key,
                        "attempts": errors[:6],
                    },
                    head=head,
                    extra_headers={"Retry-After": "30"},
                )
            if errors and all(
                str(error.get("error") or "").lower() == "capacityerror"
                or str(error.get("reason") or "") == "max_active"
                for error in errors
            ):
                return self._json(
                    503,
                    {
                        "error": "capacity",
                        "message": (
                            "Hay demasiadas descargas activas. "
                            "Espera o cancela una."
                        ),
                        "key": resolution.key,
                        "attempts": errors[:6],
                    },
                    head=head,
                    extra_headers={"Retry-After": "60"},
                )
            return self._json(
                503,
                {
                    "error": "sin_fuente",
                    "message": "No hay ninguna fuente reproducible para este título.",
                    "key": resolution.key,
                    "reason": "all_sources_failed",
                    "attempts": errors[:6],
                },
                head=head,
                extra_headers={"Retry-After": "30"},
            )

        return self._json(
            404,
            {"error": "sin_fuente", "message": "No hay ninguna fuente reproducible para este título.",
             "key": resolution.key, "reason": resolution.reason},
            head=head,
        )

    def _candidate_release_ids(
        self, key: str, requested: int | None
    ) -> list[int]:
        try:
            sources = self.resolver.sources(key)
        except Exception:
            sources = []
        preference = language_settings.load(self.db_path)
        requested_source = next(
            (
                source for source in sources
                if int(source.get("release_id") or 0) == requested
            ),
            None,
        )

        def availability(release_id: int) -> int:
            try:
                resolution = self.resolver.resolve_release(key, release_id)
            except Exception:
                return 2
            if resolution.source in ("library", "local_seed"):
                return 0
            if resolution.source == "torrent":
                return 1
            return 2

        available_cache: dict[int, int] = {}

        def rank(source: dict) -> tuple:
            release_id = int(source.get("release_id") or 0)
            if release_id not in available_cache:
                available_cache[release_id] = availability(release_id)
            same_audio = 0 if (
                requested_source
                and source.get("audio") == requested_source.get("audio")
            ) else 1
            health = {"alive": 0, "unknown": 1, "stale": 2}.get(
                source.get("health"), 3
            )
            # Fuente ya probada: 0 arrancó bien, 1 sin datos, 2 falló antes.
            if source.get("swarm_started_ok"):
                swarm = 0
            elif int(source.get("swarm_failures") or 0) > 0:
                swarm = 2
            else:
                swarm = 1
            audio = language_settings.rank(
                source.get("audio"),
                preference,
                source.get("original_language"),
                source.get("original_country"),
            )
            return (
                # La elección manual manda incluso si otra versión ya está en
                # local: cambiarla por detrás era la causa de que Medusa
                # reprodujera una versión distinta de la seleccionada.
                0 if (requested is not None and release_id == requested) else 1,
                # Después, lo que ya se puede servir sin esperar descarga.
                available_cache[release_id],
                audio if audio is not None else 9,
                tracker_priority(source.get("tracker")),
                health,
                swarm,
                -int(source.get("seeders") or 0),
                -int(source.get("swarm_speed_bps") or 0),
                int(source.get("size_bytes") or 0),
                same_audio,
            )

        ordered: list[int] = []
        for source in sorted(sources, key=rank):
            release_id = source.get("release_id")
            if release_id is None:
                continue
            release_id = int(release_id)
            if release_id in ordered:
                continue
            if self.play_service is not None and self.play_service.is_failed(
                release_id
            ):
                continue
            ordered.append(release_id)
        if requested is not None:
            failed = (
                self.play_service is not None
                and self.play_service.is_failed(requested)
            )
            if (
                not failed
                and int(requested) not in ordered
                and availability(int(requested)) < 2
            ):
                ordered.insert(0, int(requested))

        return ordered[:4]

    def _auto_prepare_allowed(
        self, key: str, resolution: Resolution
    ) -> bool:
        """¿Esta petición viene de una reproducción real en Jellyfin?

        Por defecto no: el servicio base no conoce Jellyfin. La web lo
        sobrescribe consultando las sesiones activas.
        """
        return False

    def _torrent_prepared(self, resolution: Resolution) -> bool:
        """¿La app ya pidió Prepare para este título?

        Un `.strm` frío sin prepare sigue devolviendo 403. Si ya hay un
        compromiso/torrent (o un lease reciente), se permite streaming
        progresivo aunque la URL diga `download=0`.
        """
        if resolution.asset_id is None:
            return False
        try:
            with closing(connect(self.db_path)) as conn:
                row = conn.execute(
                    """
                    SELECT 1 FROM seed_commitments
                    WHERE asset_id = ?
                      AND state IN ('approved','active','seeding')
                      AND (
                          ? IS NULL OR release_id IS NULL OR release_id = ?
                      )
                    LIMIT 1
                    """,
                    (
                        int(resolution.asset_id),
                        resolution.release_id,
                        resolution.release_id,
                    ),
                ).fetchone()
                if row is not None:
                    return True
                row = conn.execute(
                    """
                    SELECT 1
                    FROM torrents t
                    JOIN releases r ON r.id = t.release_id
                    WHERE r.asset_id = ? AND t.category = 'ondemand'
                    LIMIT 1
                    """,
                    (int(resolution.asset_id),),
                ).fetchone()
                return row is not None
        except Exception:
            return False

    def _parse_play_range(
        self, resolution: Resolution
    ) -> tuple[int | None, int | None]:
        header = self.headers.get("Range")
        if not header:
            return 0, None
        size = resolution.size or 0
        if size > 0:
            result = parse_range(header, size)
            if result.status == 416:
                return None, None
            if result.status == 206:
                return result.start or 0, result.end
            return 0, None
        match = re.match(r"bytes=(\d*)-(\d*)", header)
        if not match or (not match.group(1) and not match.group(2)):
            return None, None
        start = int(match.group(1)) if match.group(1) else None
        end = int(match.group(2)) if match.group(2) else None
        if start is None:
            return None, None
        return start, end

    def _text(self, status: int, message: str, *, head: bool) -> None:
        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if not head:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(
        self,
        status: int,
        obj: Any,
        *,
        head: bool,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if not head:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # La app cerró la conexión tras su timeout; no es un fallo
                # del proxy, solo un cliente que ya no escucha.
                pass


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    values = [value.strip() for value in header.split(",")]
    return "*" in values or etag in values or etag.strip('"') in [
        value.strip('"') for value in values
    ]


def serve_local_file(handler: BaseHTTPRequestHandler, path: str, *,
                     head: bool = False, metric_key: str | None = None,
                     metric_release_id: int | None = None,
                     metric_source: str = "local") -> None:
    file_path = Path(path)
    stat = file_path.stat()
    size = stat.st_size
    etag = f'"{size:x}-{stat.st_mtime_ns:x}"'
    last_modified = formatdate(stat.st_mtime, usegmt=True)
    mime = media_type(str(file_path))

    if _etag_matches(handler.headers.get("If-None-Match"), etag):
        handler.send_response(304)
        handler.send_header("ETag", etag)
        handler.send_header("Last-Modified", last_modified)
        handler.send_header("Cache-Control", "private, max-age=0, must-revalidate")
        handler.end_headers()
        return

    result = parse_range(handler.headers.get("Range"), size)
    if result.status == 416:
        handler.send_response(416)
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Range", result.content_range or f"bytes */{size}")
        handler.send_header("Content-Length", "0")
        handler.send_header("ETag", etag)
        handler.send_header("Last-Modified", last_modified)
        handler.end_headers()
        return

    start = result.start or 0
    end = size - 1 if result.end is None else result.end
    length = max(0, end - start + 1) if size else 0

    handler.send_response(result.status)
    handler.send_header("Content-Type", mime)
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(length))
    if result.status == 206:
        handler.send_header("Content-Range", result.content_range or "")
    handler.send_header("ETag", etag)
    handler.send_header("Last-Modified", last_modified)
    handler.send_header("Cache-Control", "private, max-age=0, must-revalidate")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()

    if head or length == 0:
        return

    started_at = time.monotonic()
    sent = 0
    with file_path.open("rb") as fh:
        fh.seek(start)
        remaining = length
        while remaining > 0:
            data = fh.read(min(CHUNK, remaining))
            if not data:
                break
            try:
                handler.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                break
            sent += len(data)
            remaining -= len(data)

    if metric_key:
        try:
            from . import stream_metrics

            stream_metrics.record(
                key=metric_key,
                release_id=metric_release_id,
                start=start,
                end=end,
                bytes_sent=sent,
                duration_ms=(time.monotonic() - started_at) * 1000,
                piece_wait_ms=0,
                source=metric_source,
                qbit_calls=0,
                # Un cliente puede cerrar un rango grande antes de terminarlo
                # (ffmpeg lee solo lo que necesita): eso no es un corte.
                stall=sent == 0,
            )
        except Exception:
            pass


def make_server(
    host: str,
    port: int,
    db_path: str | os.PathLike[str],
    *,
    backend: TorrentBackend | None = None,
    play_service: Any | None = None,
) -> ThreadingHTTPServer:
    handler = type(
        "BoundCatalogHandler",
        (CatalogHandler,),
        {
            "resolver": Resolver(db_path),
            "backend": backend or DisabledBackend(),
            "db_path": str(db_path),
            "play_service": play_service,
        },
    )
    class Server(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 128

    return Server((host, port), handler)

