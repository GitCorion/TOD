"""Vista de reproducción: qué se está viendo y cómo arrancó.

Solo lectura. Reúne leases, intenciones, eventos y el estado que ya publica
`status.asset_status` sin iniciar descargas ni escribir en la base de datos.
La web usa este módulo para el resumen de Inicio y la vista de detalle.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any

from . import stream_metrics
from .db import connect
from .status import asset_status

LEASE_GRACE_SECONDS = 120
INTENT_WINDOW_HOURS = 6
LEASE_DETAIL_WINDOW_SECONDS = 3600
MAX_ITEMS = 8

_RANK = {"playing": 0, "preparing": 1, "past": 2}


class _SnapshotQbit:
    """Cachea qBittorrent durante una agregación.

    `asset_status` puede consultar el cliente una vez por clave; sin esta
    instantánea el resumen de Inicio haría varias peticiones HTTP por
    reproducción en cada sondeo de cinco segundos.
    """

    def __init__(self, client: Any):
        self._client = client
        self._all: list[dict[str, Any]] | None = None
        self._categories: dict[str | None, list[dict[str, Any]]] = {}
        self._files: dict[str, list[dict[str, Any]]] = {}

    def torrents(self, category: str | None = None) -> list[dict[str, Any]]:
        if category is None:
            if self._all is None:
                try:
                    self._all = list(self._client.torrents() or [])
                except Exception:
                    self._all = []
            return self._all
        if category not in self._categories:
            try:
                self._categories[category] = list(
                    self._client.torrents(category) or []
                )
            except Exception:
                self._categories[category] = []
        return self._categories[category]

    def torrent(self, info_hash: str) -> dict[str, Any] | None:
        direct = getattr(self._client, "torrent", None)
        if callable(direct):
            try:
                found = direct(info_hash)
            except Exception:
                found = None
            if found is not None:
                return found
        wanted = str(info_hash or "").lower()
        return next(
            (
                row for row in self.torrents()
                if str(row.get("hash") or "").lower() == wanted
            ),
            None,
        )

    def files(self, info_hash: str) -> list[dict[str, Any]]:
        key = str(info_hash or "").lower()
        if key not in self._files:
            try:
                self._files[key] = list(self._client.files(info_hash) or [])
            except Exception:
                self._files[key] = []
        return self._files[key]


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


def _timestamp(value: Any) -> float:
    parsed = _parse_ts(value)
    return parsed.timestamp() if parsed is not None else 0.0


def _intent_brief(intent: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": intent.get("id"),
        "source": intent.get("source"),
        "release_id": intent.get("release_id"),
        "client_ip": intent.get("client_ip"),
        "user_agent": intent.get("user_agent"),
        "created_at": intent.get("created_at"),
        "expires_at": intent.get("expires_at"),
        "consumed_at": intent.get("consumed_at"),
        "ready_at": intent.get("ready_at"),
        "first_byte_at": intent.get("first_byte_at"),
        "prepare_ms": _elapsed_ms(intent.get("created_at"), intent.get("ready_at")),
        "first_byte_ms": _elapsed_ms(intent.get("created_at"), intent.get("first_byte_at")),
    }


def _elapsed_ms(start: Any, end: Any) -> int | None:
    first, last = _parse_ts(start), _parse_ts(end)
    if first is None or last is None:
        return None
    return max(0, int((last - first).total_seconds() * 1000))


def _is_active(intent: dict[str, Any], current: datetime) -> bool:
    if intent.get("consumed_at"):
        return False
    expires = _parse_ts(intent.get("expires_at"))
    return expires is None or expires > current


def _lease_kind(session_id: Any) -> str:
    """`prepare:` no es reproducción: lo crea el botón Preparar de la ficha."""
    value = str(session_id or "")
    if value.startswith("jellyfin:"):
        return "jellyfin"
    if value.startswith("prepare:"):
        return "prepare"
    return "range"


def _lease_is_recent(lease: dict[str, Any], now: datetime) -> bool:
    seen = _parse_ts(lease.get("last_seen"))
    return seen is not None and (now - seen).total_seconds() <= LEASE_GRACE_SECONDS


def classify(
    leases: list[dict[str, Any]],
    intents: list[dict[str, Any]],
    *,
    in_jellyfin: bool,
    now: datetime,
) -> dict[str, Any]:
    """Estado honesto: quién reproduce ahora y qué pasó en el pasado.

    Solo una sesión de Jellyfin o un `Range` reciente a `/play` acreditan
    reproducción. Un lease `prepare:` o una intención indican preparación.
    El pasado se informa con la evidencia real: primer byte, preparación
    lista, fallo antes de preparar o ausencia de datos.
    """
    in_jellyfin = in_jellyfin or any(
        _lease_kind(lease.get("session_id")) == "jellyfin"
        and _lease_is_recent(lease, now)
        for lease in leases
    )
    by_range = any(
        _lease_kind(lease.get("session_id")) == "range"
        and _lease_is_recent(lease, now)
        for lease in leases
    )
    if in_jellyfin or by_range:
        return {
            "activity": "playing",
            "playing_via": "jellyfin" if in_jellyfin else "range",
            "outcome": "playing",
        }
    preparing = any(_is_active(intent, now) for intent in intents) or any(
        _lease_kind(lease.get("session_id")) == "prepare"
        and _lease_is_recent(lease, now)
        for lease in leases
    )
    if preparing:
        return {"activity": "preparing", "playing_via": None, "outcome": "preparing"}
    if any(intent.get("first_byte_at") for intent in intents):
        outcome = "played"
    elif any(intent.get("ready_at") for intent in intents):
        outcome = "prepared"
    elif intents:
        outcome = "failed"
    elif leases:
        outcome = "unknown"
    else:
        outcome = "none"
    return {"activity": "past", "playing_via": None, "outcome": outcome}


def _collect(
    db_path: str,
    *,
    jellyfin_keys: set[str] | frozenset[str],
    now: datetime,
) -> dict[str, dict[str, Any]]:
    """Agrupa leases e intenciones recientes por clave del catálogo."""
    lease_since = (now - timedelta(seconds=LEASE_GRACE_SECONDS)).isoformat()
    intent_since = (now - timedelta(hours=INTENT_WINDOW_HOURS)).isoformat()
    with closing(connect(db_path)) as conn:
        lease_rows = conn.execute(
            "SELECT media_id, session_id, client_ip, user_agent, release_id, "
            "last_seen FROM stream_leases WHERE last_seen >= ? "
            "ORDER BY last_seen DESC LIMIT 200",
            (lease_since,),
        ).fetchall()
        intent_rows = conn.execute(
            "SELECT * FROM play_intents WHERE created_at >= ? "
            "ORDER BY id DESC LIMIT 300",
            (intent_since,),
        ).fetchall()

    grouped: dict[str, dict[str, Any]] = {}

    def entry_for(key: str) -> dict[str, Any]:
        entry = grouped.get(key)
        if entry is None:
            entry = {"leases": [], "intents": [], "since": 0.0}
            grouped[key] = entry
        return entry

    for row in lease_rows:
        lease = dict(row)
        entry = entry_for(str(lease["media_id"] or ""))
        entry["leases"].append(
            {
                "session_id": lease.get("session_id"),
                "release_id": lease.get("release_id"),
                "kind": _lease_kind(lease.get("session_id")),
                "client_ip": lease.get("client_ip"),
                "user_agent": lease.get("user_agent"),
                "last_seen": lease.get("last_seen"),
            }
        )
        entry["since"] = max(entry["since"], _timestamp(lease.get("last_seen")))

    for row in intent_rows:
        intent = dict(row)
        key = str(intent.get("media_id") or "")
        if not key:
            continue
        entry = entry_for(key)
        entry["intents"].append(_intent_brief(intent))
        entry["since"] = max(entry["since"], _timestamp(intent.get("created_at")))

    keys = frozenset(jellyfin_keys or ())
    for key, entry in grouped.items():
        entry.update(
            classify(
                entry["leases"],
                entry["intents"],
                in_jellyfin=key in keys,
                now=now,
            )
        )
    return grouped


def _asset_identity(conn: Any, key: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, key, kind, title, year, season, episode, poster_path, status "
        "FROM media_items WHERE key = ? OR media_id = ? LIMIT 1",
        (key, key),
    ).fetchone()
    if row is None:
        return None
    return {
        "asset_id": int(row["id"]),
        "key": row["key"],
        "kind": row["kind"],
        "title": row["title"],
        "year": row["year"],
        "season": row["season"],
        "episode": row["episode"],
        "poster_path": row["poster_path"],
        "catalog_status": row["status"],
    }


def _status_for(
    db_path: str,
    key: str,
    qbit: Any | None,
    release_id: int | None = None,
) -> dict[str, Any]:
    try:
        return asset_status(
            db_path, key, release_id=release_id, qbit=qbit
        ) or {"error": "sin_estado"}
    except Exception as exc:
        return {"error": str(exc)[:200]}


def now_payload(
    db_path: str,
    *,
    qbit: Any | None = None,
    jellyfin_keys: Any = (),
    limit: int = MAX_ITEMS,
    include_recent: bool = True,
    live: bool = True,
    now: datetime | None = None,
    jellyfin_error: str | None = None,
    jellyfin_detection: bool = False,
    qbit_error: str | None = None,
) -> dict[str, Any]:
    """Resumen de Inicio: reproducciones activas, en preparación y recientes."""
    current = now or _now()
    try:
        cap = max(1, min(int(limit), 30))
    except (TypeError, ValueError):
        cap = MAX_ITEMS
    grouped = _collect(db_path, jellyfin_keys=frozenset(jellyfin_keys or ()), now=current)
    entries = [
        (key, item) for key, item in grouped.items()
        if include_recent or item["activity"] != "past"
    ]
    entries.sort(
        key=lambda pair: (_RANK.get(pair[1]["activity"], 9), -pair[1]["since"])
    )

    items: list[dict[str, Any]] = []
    counts = {"playing": 0, "preparing": 0, "played": 0, "unconfirmed": 0}
    client = _SnapshotQbit(qbit) if live and qbit is not None else None
    with closing(connect(db_path)) as conn:
        for key, entry in entries[:cap]:
            identity = _asset_identity(conn, key)
            if identity is None:
                continue
            activity = entry["activity"]
            outcome = entry["outcome"]
            counts["playing" if activity == "playing"
                   else "preparing" if activity == "preparing"
                   else "played" if outcome == "played"
                   else "unconfirmed"] += 1
            status = _status_for(db_path, key, client)
            items.append(
                {
                    **identity,
                    "activity": activity,
                    "outcome": outcome,
                    "playing_via": entry.get("playing_via"),
                    "since": datetime.fromtimestamp(
                        entry["since"], tz=timezone.utc
                    ).isoformat() if entry["since"] else None,
                    "in_jellyfin": key in frozenset(jellyfin_keys or ()),
                    "leases": entry["leases"],
                    "intents": entry["intents"][:5],
                    "status": status,
                }
            )
    return {
        "items": items,
        "counts": counts,
        "generated_at": current.isoformat(),
        "jellyfin_error": jellyfin_error,
        "jellyfin_detection": bool(jellyfin_detection),
        "qbit_error": qbit_error,
    }


def _session_briefs(
    sessions: list[dict[str, Any]] | None,
    key: str,
    db_path: str,
) -> list[dict[str, Any]]:
    if not sessions:
        return []
    from .jellyfin_leases import key_from_strm
    from .strm import direct_path_map

    try:
        path_map = direct_path_map(db_path)
    except Exception:
        path_map = None
    briefs: list[dict[str, Any]] = []
    for session in sessions:
        item = session.get("NowPlayingItem") or {}
        try:
            session_key = key_from_strm(item.get("Path"), db_path=db_path, path_map=path_map)
        except Exception:
            session_key = None
        if session_key != key:
            continue
        play_state = session.get("PlayState") or {}
        session_id = str(
            session.get("Id") or session.get("DeviceId") or ""
        )
        position_ticks = int(play_state.get("PositionTicks") or 0)
        paused = bool(play_state.get("IsPaused"))
        if session_id:
            stream_metrics.record_position(session_id, position_ticks, paused)
        briefs.append(
            {
                "session_id": session_id,
                "user": (session.get("User") or {}).get("Username"),
                "client": session.get("Client"),
                "device": session.get("DeviceName"),
                "remote": session.get("RemoteEndPoint"),
                "item_name": item.get("Name"),
                "position_ticks": position_ticks,
                "is_paused": paused,
                "last_activity": session.get("LastActivityDate"),
                "position": stream_metrics.position_stats(session_id),
            }
        )
    return briefs


def _timeline(status: dict[str, Any], intents: list[dict[str, Any]]) -> dict[str, Any]:
    intent_id = status.get("intent_id")
    intent = None
    if intent_id is not None:
        intent = next(
            (row for row in intents if str(row.get("id")) == str(intent_id)),
            None,
        )
    from_history = False
    if intent is None and intents:
        # Sin sesión activa: analizar la última intención conocida tiene más
        # valor que dejar todos los pasos en «sin alcanzar».
        intent = intents[0]
        intent_id = intent.get("id")
        from_history = True
    steps = [
        {
            "label": "Petición de reproducción",
            "at": intent.get("created_at") if intent else None,
            "detail": intent.get("source") if intent else None,
        },
        {
            "label": "Preparación lista",
            "at": intent.get("ready_at") if intent else None,
            "detail": None,
        },
        {
            "label": "Primer byte enviado",
            "at": intent.get("first_byte_at") if intent else None,
            "detail": None,
        },
        {
            "label": "Intención consumida",
            "at": intent.get("consumed_at") if intent else None,
            "detail": None,
        },
        {
            "label": "Cambio de fuente",
            "at": status.get("stream_switched_at"),
            "detail": status.get("stream_switch_reason"),
        },
    ]
    return {
        "steps": steps,
        "intent_id": intent_id,
        "from_history": from_history,
        "prepare_ms": status.get("prepare_ms") if not from_history else intent.get("prepare_ms"),
        "first_byte_ms": status.get("first_byte_ms") if not from_history else intent.get("first_byte_ms"),
    }


def detail_payload(
    db_path: str,
    key: str,
    *,
    qbit: Any | None = None,
    jellyfin_sessions: list[dict[str, Any]] | None = None,
    jellyfin_keys: Any = (),
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Detalle completo y auditable de una reproducción."""
    current = now or _now()
    with closing(connect(db_path)) as conn:
        identity = _asset_identity(conn, key)
        if identity is None:
            return None
        asset_id = identity["asset_id"]
        lease_since = (
            current - timedelta(seconds=LEASE_DETAIL_WINDOW_SECONDS)
        ).isoformat()
        lease_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT media_id, session_id, client_ip, user_agent, "
                "release_id, last_seen FROM stream_leases "
                "WHERE media_id = ? AND last_seen >= ? "
                "ORDER BY last_seen DESC LIMIT 30",
                (key, lease_since),
            ).fetchall()
        ]
        leases = [
            {
                **row,
                "kind": _lease_kind(row.get("session_id")),
            }
            for row in lease_rows
        ]
        intents = [
            _intent_brief(dict(row))
            for row in conn.execute(
                "SELECT * FROM play_intents WHERE media_id = ? "
                "ORDER BY id DESC LIMIT 10",
                (key,),
            ).fetchall()
        ]
        window_start = current - timedelta(hours=INTENT_WINDOW_HOURS)
        recent_intents = [
            intent for intent in intents
            if (parsed := _parse_ts(intent.get("created_at"))) is not None
            and parsed >= window_start
        ]
        session_state = classify(
            leases,
            recent_intents,
            in_jellyfin=key in frozenset(jellyfin_keys or ()),
            now=current,
        )
        events = [
            dict(row)
            for row in conn.execute(
                "SELECT id, ts, kind, payload FROM events WHERE asset_id = ? "
                "ORDER BY id DESC LIMIT 30",
                (asset_id,),
            ).fetchall()
        ]
        failures = [
            dict(row)
            for row in conn.execute(
                "SELECT release_id, reason, created_at, until FROM stream_failures "
                "WHERE asset_id = ? ORDER BY created_at DESC LIMIT 20",
                (asset_id,),
            ).fetchall()
        ]

    # La versión realmente servida la saben el lease y la intención, no el
    # puntero por defecto. Sin esto el panel podía mostrar el buffer de otra
    # versión distinta de la que estaba viendo Medusa.
    selected_release_id = next(
        (
            int(row["release_id"]) for row in lease_rows
            if row.get("release_id") is not None
        ),
        None,
    )
    if selected_release_id is None:
        selected_release_id = next(
            (
                int(intent["release_id"]) for intent in intents
                if intent.get("release_id") is not None
            ),
            None,
        )
    status = _status_for(
        db_path, key,
        _SnapshotQbit(qbit) if qbit is not None else None,
        release_id=selected_release_id,
    )
    samples = stream_metrics.recent(key, seconds=60)
    if samples:
        playback_route = "proxy_tod"
    elif session_state["activity"] == "playing" and status.get("source") in (
        "library", "local_seed"
    ):
        playback_route = "direct_local_o_transcode"
    else:
        playback_route = "desconocida"
    playback_file = None
    file_id = status.get("file_id")
    if file_id:
        with closing(connect(db_path)) as conn:
            row = conn.execute(
                "SELECT rel_path, local_path, library_path, size_bytes, state, "
                "storage_location FROM torrent_files WHERE id = ?",
                (int(file_id),),
            ).fetchone()
        if row is not None:
            playback_file = {
                "path": row["local_path"] or row["library_path"],
                "name": row["rel_path"],
                "size_bytes": row["size_bytes"],
                "state": row["state"],
                "storage": row["storage_location"],
            }
    note = None
    if session_state["activity"] == "playing" and status.get("source") in (
        "library", "local_seed"
    ) and not any(intent.get("first_byte_at") for intent in intents):
        note = (
            "Jellyfin abre el fichero directamente: TOD confirma la sesión por "
            "actividad, sin métricas de preparación ni primer byte."
        )
    return {
        **identity,
        **session_state,
        "playback_file": playback_file,
        "playback_note": note,
        "selected_release_id": selected_release_id,
        "playback_route": playback_route,
        "stream_samples": samples,
        "status": status,
        "timeline": _timeline(status, intents),
        "leases": leases,
        "intents": intents,
        "jellyfin_sessions": _session_briefs(jellyfin_sessions, key, db_path),
        "events": events,
        "stream_failures": failures,
        "generated_at": current.isoformat(),
    }
