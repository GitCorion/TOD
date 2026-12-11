"""Reproducción de ficheros remotos a través de Real-Debrid.

Flujo, solo cuando ``real_debrid_enabled`` está activo y el fichero vive bajo
un montaje ``fuse.rclone``:

    ruta del montaje
        -> rclone link            (URL pública del host)
        -> RD /unrestrict/link    (URL directa)
        -> detectar cabecera      (¿rclone crypt?)
        -> descifrar por bloques  (solo si hace falta)

Cualquier fallo devuelve ``False`` y TOD sirve el fichero desde el montaje,
como hacía antes. Nunca se registra el token ni la URL firmada.
"""

from __future__ import annotations

import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import crypt, debrid, rclone_links
from .config import Config, media_type
from .log import get_logger
from .ranges import parse_range

LOG = get_logger(__name__)

FETCH_TIMEOUT = 25.0
FIRST_CHUNK = crypt.BLOCK_SIZE
STREAM_CHUNK = 8 * 1024 * 1024
READ_CHUNK = 256 * 1024
MAX_STREAM_RETRIES = 3
SOURCE_TTL = 15 * 60
USER_AGENT = "TOD/1.0 (+rclone-debrid)"


class StreamError(RuntimeError):
    """No se pudo preparar el flujo remoto."""


def _check_content_range(header: str | None, offset: int) -> None:
    """Evita servir datos desplazados si el host ignora el offset."""
    if not header:
        return
    try:
        start = int(header.split()[1].split("-", 1)[0])
    except (IndexError, ValueError):
        return
    if start != offset:
        raise StreamError(
            f"el servidor devolvió otro rango (pedido {offset}, recibido {start})"
        )


@dataclass
class Source:
    remote: "RemoteFile"
    size: int
    enc_size: int
    encrypted: bool
    reader: crypt.CryptReader | None = None

    @property
    def etag(self) -> str:
        return self.remote.etag


class RemoteFile:
    """Acceso por rangos a la URL directa de Real-Debrid."""

    def __init__(self, url: str, *, timeout: float = FETCH_TIMEOUT) -> None:
        self.url = url
        self.timeout = timeout
        self.initial_bytes: bytes | None = None
        self.size = self._probe()
        self.etag = f'"rd-{self.size:x}"'

    def _request(self, start: int, length: int) -> urllib.request.Request:
        end = start + length - 1
        return urllib.request.Request(
            self.url,
            headers={
                "Range": f"bytes={start}-{end}",
                "User-Agent": USER_AGENT,
                "Accept": "*/*",
            },
        )

    def _probe(self) -> int:
        # Una sola petición Range obtiene el tamaño total (Content-Range) y la
        # cabecera de rclone crypt (32 bytes), evitando 2-3 idas y vueltas.
        try:
            with urllib.request.urlopen(
                self._request(0, crypt.HEADER_SIZE), timeout=self.timeout
            ) as response:
                status = getattr(response, "status", 200)
                body = response.read(crypt.HEADER_SIZE)
                content_range = response.headers.get("Content-Range") or ""
                if status == 206 and "/" in content_range:
                    total = content_range.rsplit("/", 1)[1].strip()
                    if total.isdigit() and int(total) > 0:
                        self.initial_bytes = body
                        return int(total)
                if status == 200:
                    length = int(response.headers.get("Content-Length") or 0)
                    if 0 < length <= crypt.HEADER_SIZE and len(body) == length:
                        self.initial_bytes = body
                        return length
                    if body:
                        self.initial_bytes = body
        except urllib.error.HTTPError:
            pass
        except (urllib.error.URLError, OSError) as exc:
            raise StreamError(f"no se pudo consultar el enlace: {exc}") from None

        request = urllib.request.Request(
            self.url, method="HEAD", headers={"User-Agent": USER_AGENT}
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                size = int(response.headers.get("Content-Length") or 0)
                if size > 0:
                    return size
        except urllib.error.HTTPError as exc:
            raise StreamError(f"no se pudo consultar el enlace: HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise StreamError(f"no se pudo consultar el enlace: {exc}") from None
        raise StreamError("no se pudo consultar el enlace: tamaño desconocido")

    def _open_response(self, offset: int, length: int) -> Any:
        last_exc: StreamError | None = None
        for attempt in (1, 2):
            try:
                response = urllib.request.urlopen(
                    self._request(offset, length), timeout=self.timeout
                )
                status = getattr(response, "status", 200)
                if status == 200 and (offset != 0 or length < self.size):
                    response.close()
                    raise StreamError("el servidor ignoró el Range")
                if status == 206:
                    _check_content_range(
                        response.headers.get("Content-Range"), offset
                    )
                return response
            except urllib.error.HTTPError as exc:
                last_exc = StreamError(f"HTTP {exc.code} al leer el enlace")
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                    raise last_exc from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = StreamError(f"fallo de red al leer el enlace: {exc}")
                if attempt == 2:
                    raise last_exc from None
            time.sleep(0.15)
        assert last_exc is not None
        raise last_exc

    def open_stream(self, offset: int, length: int) -> Any:
        """Abre un flujo continuo para leer ``length`` bytes desde ``offset``."""
        if length <= 0:
            raise ValueError("length debe ser positivo")
        return self._open_response(offset, length)

    def fetch(self, offset: int, length: int) -> bytes:
        if length <= 0:
            return b""
        last_exc: StreamError | None = None
        for attempt in (1, 2):
            try:
                with self._open_response(offset, length) as response:
                    return response.read(length)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = StreamError(f"fallo de red al leer el enlace: {exc}")
                if attempt == 2:
                    raise last_exc from None
            time.sleep(0.15)
        assert last_exc is not None
        raise last_exc


def applicable(config: Config | None, path: str | None) -> bool:
    """¿TOD debe intentar Real-Debrid para esta ruta?"""
    if not debrid.enabled(config) or not path:
        return False
    return rclone_links.remote_for_path(path) is not None


def hide_local_path(config: Config | None, info: dict[str, Any]) -> None:
    """Evita que el plugin reescriba el .strm a una ruta del montaje.

    Si TOD va a servir el fichero por Real-Debrid, el cliente debe seguir
    pidiendo ``/play``; con ``local_path`` Jellyfin leería el montaje FUSE.
    """
    local_path = info.get("local_path")
    if not applicable(config, local_path):
        return
    info.pop("local_path", None)
    info.pop("source_kind", None)


def _plain_size(reported: int | None, enc_size: int) -> int:
    if reported and reported > 0 and crypt.encrypted_size(reported) == enc_size:
        return int(reported)
    return crypt.plain_size(enc_size)


def _open_source(
    config: Config, remote_path: str, reported_size: int | None
) -> Source:
    remote_name = remote_path.split(":", 1)[0]
    link = rclone_links.public_link(remote_path, config)
    direct = debrid.unrestrict(config, link)
    remote = RemoteFile(direct["download"])
    head = getattr(remote, "initial_bytes", None)
    if head is None or len(head) < len(crypt.MAGIC):
        head = remote.fetch(0, len(crypt.MAGIC))
    if crypt.is_crypt(head):
        key = rclone_links.crypt_key(remote_name, config)
        size = _plain_size(reported_size, remote.size)
        header = head[:crypt.HEADER_SIZE] if len(head) >= crypt.HEADER_SIZE else None
        reader = crypt.CryptReader(
            remote.fetch, size, key.password, key.salt, header=header
        )
        return Source(
            remote=remote,
            size=size,
            enc_size=remote.size,
            encrypted=True,
            reader=reader,
        )
    return Source(
        remote=remote,
        size=remote.size,
        enc_size=remote.size,
        encrypted=False,
    )


def _source_key(
    config: Config, remote_path: str, reported_size: int | None
) -> tuple[str, str, int]:
    return (
        str(rclone_links.config_path(config)),
        remote_path,
        int(reported_size or 0),
    )


_SOURCE_CACHE: dict[tuple[str, str, int], tuple[float, Source]] = {}
_SOURCE_LOCK = threading.Lock()
_OPEN_LOCKS: dict[tuple[str, str, int], threading.Lock] = {}
_PREWARM_INFLIGHT: set[tuple[str, str, int]] = set()


def _open_lock(key: tuple[str, str, int]) -> threading.Lock:
    with _SOURCE_LOCK:
        lock = _OPEN_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _OPEN_LOCKS[key] = lock
        return lock


def _cached_source(key: tuple[str, str, int]) -> Source | None:
    now = time.monotonic()
    with _SOURCE_LOCK:
        entry = _SOURCE_CACHE.get(key)
    if entry is None or entry[0] <= now:
        return None
    return entry[1]


def _store_source(key: tuple[str, str, int], source: Source) -> None:
    with _SOURCE_LOCK:
        if len(_SOURCE_CACHE) >= 64:
            for stale in list(_SOURCE_CACHE)[:16]:
                _SOURCE_CACHE.pop(stale, None)
        _SOURCE_CACHE[key] = (time.monotonic() + SOURCE_TTL, source)


def _drop_source(key: tuple[str, str, int]) -> None:
    with _SOURCE_LOCK:
        _SOURCE_CACHE.pop(key, None)


def clear_caches() -> None:
    """Solo para tests: vacía la caché de fuentes."""
    with _SOURCE_LOCK:
        _SOURCE_CACHE.clear()
        _PREWARM_INFLIGHT.clear()


def prewarm(
    config: Config | None, path: str | None, *, size: int | None = None
) -> bool:
    """Precalienta rclone + Real-Debrid en segundo plano sin bloquear la petición."""
    if not applicable(config, path):
        return False
    assert config is not None and path is not None
    remote_path = rclone_links.remote_for_path(path)
    if remote_path is None:
        return False
    key = _source_key(config, remote_path, size)
    if _cached_source(key) is not None:
        return False
    with _SOURCE_LOCK:
        if key in _PREWARM_INFLIGHT:
            return False
        _PREWARM_INFLIGHT.add(key)

    def _run() -> None:
        try:
            with _open_lock(key):
                if _cached_source(key) is None:
                    source = _open_source(config, remote_path, size)
                    _store_source(key, source)
        except Exception:
            pass
        finally:
            with _SOURCE_LOCK:
                _PREWARM_INFLIGHT.discard(key)

    threading.Thread(target=_run, name="debrid-prewarm", daemon=True).start()
    return True


def _read(source: Source, position: int, length: int) -> bytes:
    if source.reader is not None:
        return source.reader.read(position, length)
    return source.remote.fetch(position, length)


def _refresh_needed(exc: Exception) -> bool:
    """¿Merece la pena pedir otra URL pública y reintentar?"""
    if isinstance(exc, rclone_links.RcloneError):
        return not getattr(exc, "timed_out", False)
    if isinstance(exc, debrid.DebridError):
        # 24: fichero no disponible, 35: bloqueado. El resto (tráfico, IP,
        # token) no se arregla regenerando el enlace público.
        return exc.code in (24, 35)
    if isinstance(exc, StreamError):
        return any(
            f"HTTP {code}" in str(exc) for code in (403, 404, 410)
        )
    return False


def try_serve(
    handler: Any,
    config: Config | None,
    resolution: Any,
    *,
    metric_key: str | None = None,
    metric_release_id: int | None = None,
) -> bool:
    """Sirve el fichero por Real-Debrid. ``False`` = usar el montaje."""
    path = getattr(resolution, "path", None)
    if not applicable(config, path):
        return False
    assert config is not None and path is not None
    remote_path = rclone_links.remote_for_path(path)
    if remote_path is None:  # pragma: no cover - ya comprobado arriba
        return False

    key = _source_key(config, remote_path, resolution.size)
    source = _cached_source(key)
    last_error: Exception | None = None

    for attempt in (1, 2):
        if source is None:
            try:
                with _open_lock(key):
                    source = _cached_source(key)
                    if source is None:
                        source = _open_source(config, remote_path, resolution.size)
                        _store_source(key, source)
            except crypt.CryptError as exc:
                last_error = exc
                break
            except (
                debrid.DebridError,
                rclone_links.RcloneError,
                StreamError,
            ) as exc:
                last_error = exc
                if attempt == 2 or not _refresh_needed(exc):
                    break
                # La URL pública cambia al re-subir el fichero: si el canje
                # falla por un enlace caducado, se invalida y se reintenta.
                rclone_links.invalidate_link(remote_path, config)
                continue
        if _send(
            handler,
            source,
            path,
            resolution,
            metric_key=metric_key,
            metric_release_id=metric_release_id,
        ):
            return True
        # No se pudo leer ni el primer bloque: el enlace directo ya no sirve.
        last_error = StreamError("no se pudo leer el primer bloque")
        _drop_source(key)
        source = None
        rclone_links.invalidate_link(remote_path, config)

    LOG.warning(
        "debrid: se usa el montaje para %s (%s: %s)",
        resolution.key,
        type(last_error).__name__,
        str(last_error)[:160],
    )
    return False


def _send_headers(
    handler: Any, result: Any, path: str, source: Source, length: int
) -> None:
    handler.send_response(result.status)
    handler.send_header("Content-Type", media_type(str(Path(path))))
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(length))
    if result.status == 206:
        handler.send_header("Content-Range", result.content_range or "")
    handler.send_header("ETag", source.etag)
    handler.send_header("Cache-Control", "private, max-age=0, must-revalidate")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()


def _write_client(handler: Any, data: bytes) -> bool:
    if not data:
        return True
    try:
        handler.wfile.write(data)
        return True
    except (BrokenPipeError, ConnectionResetError):
        return False


def _read_exact_stream(stream: Any, length: int) -> bytes:
    if length <= 0:
        return b""
    parts: list[bytes] = []
    got = 0
    while got < length:
        try:
            chunk = stream.read(length - got)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise StreamError(f"fallo de red al leer el enlace: {exc}") from None
        if not chunk:
            break
        parts.append(chunk)
        got += len(chunk)
    data = b"".join(parts)
    if len(data) != length:
        raise StreamError(
            f"respuesta incompleta: se esperaban {length} bytes y llegaron "
            f"{len(data)}"
        )
    return data


def _stream_plain(
    handler: Any,
    source: Source,
    result: Any,
    path: str,
    start: int,
    length: int,
) -> tuple[int, float] | None:
    started_at = time.monotonic()
    position = start
    remaining = length
    sent = 0
    headers_sent = False
    first_wait_ms = 0.0
    retries = 0
    while remaining > 0:
        try:
            stream_ctx = source.remote.open_stream(position, remaining)
        except StreamError as exc:
            if not headers_sent:
                LOG.info("debrid: primer bloque no disponible (%s)", type(exc).__name__)
                return None
            if retries >= MAX_STREAM_RETRIES:
                break
            retries += 1
            time.sleep(0.15)
            continue
        with stream_ctx as stream:
            if not headers_sent:
                try:
                    first = stream.read(min(FIRST_CHUNK, remaining))
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    LOG.info("debrid: primer bloque no disponible (%s)", type(exc).__name__)
                    return None
                if not first:
                    return None
                first_wait_ms = (time.monotonic() - started_at) * 1000
                _send_headers(handler, result, path, source, length)
                headers_sent = True
                if not _write_client(handler, first):
                    return sent, first_wait_ms
                sent += len(first)
                position += len(first)
                remaining -= len(first)
                retries = 0
            while remaining > 0:
                try:
                    chunk = stream.read(min(READ_CHUNK, remaining))
                except (urllib.error.URLError, TimeoutError, OSError):
                    chunk = b""
                if not chunk:
                    if retries >= MAX_STREAM_RETRIES:
                        return sent, first_wait_ms
                    retries += 1
                    time.sleep(0.15)
                    break
                if not _write_client(handler, chunk):
                    return sent, first_wait_ms
                sent += len(chunk)
                position += len(chunk)
                remaining -= len(chunk)
                retries = 0
    return sent, first_wait_ms


def _stream_encrypted(
    handler: Any,
    source: Source,
    result: Any,
    path: str,
    start: int,
    length: int,
) -> tuple[int, float] | None:
    reader = source.reader
    assert reader is not None
    started_at = time.monotonic()
    end = start + length
    first_block = start // crypt.BLOCK_SIZE
    last_block = (end - 1) // crypt.BLOCK_SIZE
    current_block = first_block
    sent = 0
    headers_sent = False
    first_wait_ms = 0.0
    retries = 0
    last_plain_len = min(crypt.BLOCK_SIZE, source.size - last_block * crypt.BLOCK_SIZE)
    enc_end = (
        crypt.HEADER_SIZE
        + last_block * crypt.BLOCK_ENC
        + last_plain_len
        + crypt.MAC_SIZE
        - 1
    )
    while current_block <= last_block:
        enc_offset = crypt.HEADER_SIZE + current_block * crypt.BLOCK_ENC
        enc_length = enc_end - enc_offset + 1
        try:
            stream_ctx = source.remote.open_stream(enc_offset, enc_length)
        except StreamError as exc:
            if not headers_sent:
                LOG.info("debrid: primer bloque no disponible (%s)", type(exc).__name__)
                return None
            if retries >= MAX_STREAM_RETRIES:
                break
            retries += 1
            time.sleep(0.15)
            continue
        with stream_ctx as stream:
            for index in range(current_block, last_block + 1):
                plain_len = min(crypt.BLOCK_SIZE, source.size - index * crypt.BLOCK_SIZE)
                enc_len = plain_len + crypt.MAC_SIZE
                try:
                    cipher_chunk = _read_exact_stream(stream, enc_len)
                    block = reader.decrypt_block(index, cipher_chunk)
                except (StreamError, crypt.CryptError) as exc:
                    if not headers_sent:
                        LOG.info(
                            "debrid: primer bloque no disponible (%s)",
                            type(exc).__name__,
                        )
                        return None
                    if isinstance(exc, crypt.CryptError) or retries >= MAX_STREAM_RETRIES:
                        return sent, first_wait_ms
                    retries += 1
                    time.sleep(0.15)
                    break
                block_start = index * crypt.BLOCK_SIZE
                low = max(start, block_start) - block_start
                high = min(end, block_start + len(block)) - block_start
                plain_slice = block[low:high]
                if not headers_sent:
                    first_wait_ms = (time.monotonic() - started_at) * 1000
                    _send_headers(handler, result, path, source, length)
                    headers_sent = True
                if not _write_client(handler, plain_slice):
                    return sent, first_wait_ms
                sent += len(plain_slice)
                current_block = index + 1
                retries = 0
    return sent, first_wait_ms


def _send_buffered(
    handler: Any,
    source: Source,
    result: Any,
    path: str,
    start: int,
    length: int,
) -> tuple[int, float] | None:
    started_at = time.monotonic()
    want = min(FIRST_CHUNK, length)
    try:
        first = _read(source, start, want)
    except (StreamError, crypt.CryptError) as exc:
        LOG.info("debrid: primer bloque no disponible (%s)", type(exc).__name__)
        return None
    if not first:
        return None
    first_wait_ms = (time.monotonic() - started_at) * 1000
    _send_headers(handler, result, path, source, length)

    sent = 0
    position = start
    remaining = length
    data = first
    while data:
        if not _write_client(handler, data):
            break
        sent += len(data)
        position += len(data)
        remaining -= len(data)
        if remaining <= 0:
            break
        want = min(STREAM_CHUNK, remaining)
        try:
            data = _read(source, position, want)
        except (StreamError, crypt.CryptError):
            break
    return sent, first_wait_ms


def _send(
    handler: Any,
    source: Source,
    path: str,
    resolution: Any,
    *,
    metric_key: str | None,
    metric_release_id: int | None,
) -> bool:
    size = source.size
    result = parse_range(handler.headers.get("Range"), size)
    if result.status == 416:
        handler.send_response(416)
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header(
            "Content-Range", result.content_range or f"bytes */{size}"
        )
        handler.send_header("Content-Length", "0")
        handler.send_header("ETag", source.etag)
        handler.end_headers()
        return True

    start = result.start or 0
    end = size - 1 if result.end is None else result.end
    length = max(0, end - start + 1) if size else 0
    if length == 0:
        handler.send_response(result.status)
        handler.send_header("Content-Type", media_type(str(Path(path))))
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Length", "0")
        handler.send_header("ETag", source.etag)
        handler.end_headers()
        return True

    started_at = time.monotonic()
    if hasattr(source.remote, "open_stream"):
        outcome = (
            _stream_encrypted(handler, source, result, path, start, length)
            if source.encrypted and source.reader is not None
            else _stream_plain(handler, source, result, path, start, length)
        )
    else:
        outcome = _send_buffered(handler, source, result, path, start, length)
    if outcome is None:
        return False
    sent, first_wait_ms = outcome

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
                piece_wait_ms=first_wait_ms,
                source="debrid",
                qbit_calls=0,
                stall=sent == 0,
            )
        except Exception:
            pass
    return True
