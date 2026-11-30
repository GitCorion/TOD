"""Streaming HTTP desde un fichero parcial de qBittorrent.

- Comprueba piezas globales del torrent (incluye offset de packs).
- Seek corto: espera piezas hasta timeout; seek lejano: 503 antes de headers.
- Busca el fichero en temp, save y archivo.
"""

from __future__ import annotations

import os
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Callable, Protocol

from .config import media_type

CHUNK = 1024 * 1024
BUFFER = 4 * 1024 * 1024
DEFAULT_TIMEOUT = 20.0
STREAM_CHUNK_TIMEOUT = 60.0
PIECE_READY = 2
# Margen para no rechazar un seek que está a punto de llegar.
SEEK_TOLERANCE = 8 * 1024 * 1024

STREAM_ROOTS = [
    "/mnt/cache/tmp/ondemand",
    "/mnt/cache/tmp",
    "/mnt/descargas/ondemand",
    "/mnt/descargas/catalogo",
    "/mnt/descargas/radarr",
    "/mnt/descargas/tv-sonarr",
    "/mnt/library/archive",
]


class StreamTimeout(RuntimeError):
    pass


class SeekNotReady(StreamTimeout):
    """El rango pedido queda lejos del frente de descarga.

    qBittorrent descarga en orden y no permite priorizar una pieza suelta:
    bloquear la petición solo alarga la espera del reproductor. Se informa
    de la posición real para que el cliente reintente más tarde.
    """

    def __init__(self, position: int, available: int):
        super().__init__(
            f"seek pendiente: posición {position}, disponible {available}"
        )
        self.position = int(position)
        self.available = int(available)


class RangeNotSatisfiable(RuntimeError):
    pass


class QbitRead(Protocol):
    def files(self, info_hash: str) -> list[dict]: ...
    def properties(self, info_hash: str) -> dict: ...
    def piece_states(self, info_hash: str) -> list[int]: ...


def file_entry(files: list[dict], file_index: int) -> dict:
    for item in files:
        if int(item.get("index") or 0) == int(file_index):
            return item
    raise StreamTimeout(f"file_index {file_index} no existe en el torrent")


def file_offset(files: list[dict], file_index: int) -> int:
    ordered = sorted(files, key=lambda item: int(item.get("index") or 0))
    offset = 0
    for item in ordered:
        if int(item.get("index") or 0) == int(file_index):
            return offset
        offset += int(item.get("size") or 0)
    raise StreamTimeout(f"file_index {file_index} no existe")


def find_file(rel_path: str, roots: list[str] | None = None) -> Path | None:
    normalized = rel_path.replace("\\", "/")
    for root in roots or STREAM_ROOTS:
        candidate = Path(root) / normalized
        if candidate.is_file():
            return candidate
    return None


def wait_for_file(
    rel_path: str,
    roots: list[str] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> Path:
    deadline = time.time() + timeout
    while time.time() < deadline:
        path = find_file(rel_path, roots)
        if path is not None:
            return path
        time.sleep(0.5)
    raise StreamTimeout(f"fichero no creado: {rel_path}")


# Un mismo torrent recibe varias peticiones Range (ffmpeg sondea el final y
# luego lee desde el principio, Jellyfin usa media-info paralelo). Compartir
# el array de piezas entre peticiones evita un viaje completo a qBittorrent
# por cada una. La referencia débil evita reutilizar la caché de un cliente
# ya descartado.
_SHARED_PIECES: dict[
    tuple[int, str], tuple[float, Any, list[int]]
] = {}
_SHARED_PIECES_TTL = 1.0
_SHARED_PIECES_LOCK = threading.Lock()


def _shared_piece_states(qbit: QbitRead, info_hash: str) -> list[int]:
    key = (id(qbit), str(info_hash).lower())
    now = time.monotonic()
    with _SHARED_PIECES_LOCK:
        cached = _SHARED_PIECES.get(key)
        if (
            cached is not None
            and cached[1]() is qbit
            and now - cached[0] < _SHARED_PIECES_TTL
        ):
            return cached[2]
    states = qbit.piece_states(info_hash)
    with _SHARED_PIECES_LOCK:
        if len(_SHARED_PIECES) > 512:
            for old_key, value in list(_SHARED_PIECES.items()):
                if now - value[0] > 30 or value[1]() is None:
                    _SHARED_PIECES.pop(old_key, None)
        _SHARED_PIECES[key] = (now, weakref.ref(qbit), states)
    return states


def _piece_range(first_byte: int, length: int, piece_size: int) -> tuple[int, int]:
    if piece_size <= 0:
        piece_size = 512 * 1024
    start_piece = max(0, int(first_byte) // piece_size)
    end_piece = max(
        start_piece,
        (int(first_byte) + max(1, int(length)) - 1) // piece_size,
    )
    return start_piece, end_piece


class PieceStateCache:
    """Estado de piezas cacheado durante una reproducción.

    `piece_states` devuelve un array con todas las piezas del torrent (miles
    en un remux 4K) y cada llamada cuesta decenas de milisegundos. Preguntar
    por cada bloque de 256 KB Ahogaba a qBittorrent y al reproductor aunque
    el fichero ya estuviera descargado. Una pieza lista no vuelve a estar
    pendiente, así que basta refrescar mientras se espera el frente de
    descarga.
    """

    def __init__(
        self, qbit: QbitRead, info_hash: str, *, refresh_interval: float = 0.5
    ):
        self.qbit = qbit
        self.info_hash = info_hash
        self.refresh_interval = refresh_interval
        self.states: list[int] = []
        self.updated_at = 0.0
        self.calls = 0

    def refresh(self) -> list[int]:
        # Contamos las consultas reales al cliente: la caché compartida puede
        # devolver el array sin llamar a qBittorrent.
        before = getattr(self.qbit, "calls", None)
        self.states = _shared_piece_states(self.qbit, self.info_hash)
        after = getattr(self.qbit, "calls", None)
        if isinstance(before, int) and isinstance(after, int):
            self.calls += max(0, after - before)
        else:
            self.calls += 1
        self.updated_at = time.monotonic()
        return self.states

    def ready(self, first_byte: int, length: int, piece_size: int) -> bool:
        start_piece, end_piece = _piece_range(first_byte, length, piece_size)
        if len(self.states) <= end_piece:
            return False
        return all(
            self.states[piece] == PIECE_READY
            for piece in range(start_piece, end_piece + 1)
        )

    def wait(
        self,
        first_byte: int,
        length: int,
        piece_size: int,
        *,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.ready(first_byte, length, piece_size):
                return True
            now = time.monotonic()
            if not self.states or now - self.updated_at >= self.refresh_interval:
                self.refresh()
                if self.ready(first_byte, length, piece_size):
                    return True
            time.sleep(min(0.5, max(0.0, deadline - time.time())))
        return self.ready(first_byte, length, piece_size)


def wait_pieces(
    qbit: QbitRead,
    info_hash: str,
    first_byte: int,
    length: int,
    piece_size: int,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> bool:
    cache = PieceStateCache(qbit, info_hash)
    cache.refresh()
    return cache.wait(first_byte, length, piece_size, timeout=timeout)


def stream_torrent_file(
    handler: Any,
    qbit: QbitRead,
    info_hash: str,
    file_index: int,
    start: int,
    end: int | None,
    *,
    roots: list[str] | None = None,
    head: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    buffer_bytes: int = BUFFER,
    on_first_byte: Callable[[], None] | None = None,
    metric_key: str | None = None,
    metric_release_id: int | None = None,
    metric_source: str = "torrent",
) -> None:
    files = qbit.files(info_hash)
    item = file_entry(files, file_index)
    size = int(item.get("size") or 0)
    if size <= 0:
        raise StreamTimeout("fichero sin tamaño")
    if start >= size:
        raise RangeNotSatisfiable("range fuera de tamaño")
    end = size - 1 if end is None else min(int(end), size - 1)
    if end < start:
        raise RangeNotSatisfiable("range inválido")
    length = end - start + 1

    props = qbit.properties(info_hash)
    piece_size = int(props.get("piece_size") or 0) or 512 * 1024
    offset = file_offset(files, file_index)
    rel_path = item.get("name") or ""
    path = wait_for_file(rel_path, roots, timeout=timeout)

    initial = min(buffer_bytes, length)
    cache = PieceStateCache(qbit, info_hash)
    states = cache.refresh()
    start_piece = max(0, int(offset + start) // piece_size)
    end_piece = max(
        start_piece,
        (int(offset + start) + max(1, initial) - 1) // piece_size,
    )
    ready_now = (
        len(states) > end_piece
        and all(
            states[piece] == PIECE_READY
            for piece in range(start_piece, end_piece + 1)
        )
    )
    if not ready_now and len(states) > end_piece:
        file_start_piece = max(0, int(offset) // piece_size)
        file_end_piece = max(
            file_start_piece,
            (int(offset) + max(1, size) - 1) // piece_size,
        )
        is_tail_seek = (
            start_piece >= max(file_start_piece, file_end_piece - 2)
            or (size > 100 * 1024 * 1024 and start >= size - 8 * 1024 * 1024)
        )
        if not is_tail_seek:
            frontier_piece = file_start_piece
            for piece in range(file_start_piece, min(len(states), file_end_piece + 1)):
                if states[piece] != PIECE_READY:
                    break
                frontier_piece = piece + 1
            available = max(0, frontier_piece * piece_size - int(offset))
            if start > available + SEEK_TOLERANCE:
                raise SeekNotReady(start, min(size, available))
    is_speculative_eof = (
        not ready_now
        and len(states) > end_piece
        and size > 100 * 1024 * 1024
        and start >= size - 8 * 1024 * 1024
    )
    wait_timeout = min(timeout, 4.0) if is_speculative_eof else timeout
    if not cache.wait(
        offset + start, initial, piece_size, timeout=wait_timeout
    ):
        print(
            f"stream_wait hash={info_hash[:12]} start={start} "
            f"length={initial} offset={offset} timeout={timeout}s",
            flush=True,
        )
        raise StreamTimeout("piezas iniciales no disponibles")

    mime = media_type(str(path))
    file_start_piece = max(0, int(offset) // piece_size)
    file_end_piece = max(
        file_start_piece,
        (int(offset) + max(1, size) - 1) // piece_size,
    )
    is_complete = all(
        states[p] == PIECE_READY
        for p in range(file_start_piece, min(len(states), file_end_piece + 1))
    )
    is_mkv = path.suffix.lower() == ".mkv"
    has_range_header = bool(getattr(handler, "headers", None) and handler.headers.get("Range"))

    if not is_complete and is_mkv and start == 0 and end == size - 1 and not has_range_header:
        # Modo secuencial puro mientras descarga: mientras el progreso sea menor al 100%
        # y el contenedor sea MKV, sirve como stream secuencial (200 OK con Accept-Ranges: none).
        # Al no anunciar rangos, ffprobe y ffmpeg leen SegmentInfo y Tracks al principio sin
        # saltar al final a buscar Cues, arrancando en segundos.
        handler.send_response(200)
        handler.send_header("Content-Type", mime)
        handler.send_header("Accept-Ranges", "none")
        handler.send_header("Content-Length", str(size))
        handler.send_header("ETag", f'"{info_hash[:20]}-{file_index}"')
        handler.send_header("X-Catalogo-Complete", "0")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
    else:
        handler.send_response(206 if (has_range_header or start > 0 or end < size - 1) else 200)
        handler.send_header("Content-Type", mime)
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Length", str(length))
        if has_range_header or start > 0 or end < size - 1:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        handler.send_header("ETag", f'"{info_hash[:20]}-{file_index}"')
        handler.send_header("X-Catalogo-Complete", "1" if is_complete else "0")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
    if head:
        return

    first_byte_sent = False
    chunk_timeout = max(timeout, STREAM_CHUNK_TIMEOUT) if timeout >= DEFAULT_TIMEOUT else timeout
    started_at = time.monotonic()
    waited_ms = 0.0
    sent = 0
    with path.open("rb") as fh:
        pos = start
        while pos <= end:
            # Sin consulta por pieza: la caché solo se refresca al llegar al
            # frente de descarga. Bloques de 1 MB aunque las piezas sean más
            # pequeñas; `cache.wait` cubre todas las piezas del bloque.
            chunk = min(CHUNK, end - pos + 1)
            wait_started = time.monotonic()
            ready = cache.wait(
                offset + pos, chunk, piece_size, timeout=chunk_timeout,
            )
            waited_ms += (time.monotonic() - wait_started) * 1000
            if not ready:
                # Ya se enviaron headers: cortamos para no mentir.
                break
            fh.seek(pos)
            data = fh.read(chunk)
            if not data:
                break
            try:
                handler.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                break
            if not first_byte_sent:
                first_byte_sent = True
                if on_first_byte is not None:
                    try:
                        on_first_byte()
                    except Exception:
                        pass
            sent += len(data)
            pos += len(data)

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
                piece_wait_ms=waited_ms,
                source=metric_source,
                qbit_calls=getattr(cache, "calls", 0),
                stall=sent == 0 or waited_ms > 1000,
            )
        except Exception:
            pass
