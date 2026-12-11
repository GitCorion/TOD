"""Lectura de ficheros cifrados con ``rclone crypt``.

El backend ``crypt`` de rclone no cifra el fichero entero de una vez: escribe
una cabecera y luego bloques independientes de 64 KiB. Eso permite descifrar
solo los bloques que cubren el ``Range`` que pide el reproductor, sin bajar el
fichero completo.

Formato (verificado contra rclone 1.7x):

    "RCLONE\\0\\0" (8) + nonce inicial (24) + bloques

Cada bloque es ``XSalsa20-Poly1305`` de hasta 65536 bytes en claro, más 16
bytes de autenticación. El nonce de un bloque es el nonce inicial más su
índice, tratado como un entero de 192 bits en little-endian.

La clave sale de ``scrypt`` con la contraseña del remoto y su sal
(``password2`` o la sal fija de rclone).
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from typing import Callable

BLOCK_SIZE = 65536
MAC_SIZE = 16
HEADER_SIZE = 32
BLOCK_ENC = BLOCK_SIZE + MAC_SIZE
MAGIC = b"RCLONE\x00\x00"
# Sal que usa rclone cuando el remoto no define `password2`.
DEFAULT_SALT = bytes.fromhex("A80DF43A8FBD0308A7CAB83E581F86B1")
NONCE_SIZE = 24
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1

Fetch = Callable[[int, int], bytes]


class CryptError(RuntimeError):
    """El contenido no se puede descifrar con la clave configurada."""


def is_crypt(head: bytes) -> bool:
    """``True`` si los primeros bytes son la cabecera de rclone crypt."""
    return len(head) >= len(MAGIC) and head[: len(MAGIC)] == MAGIC


def encrypted_size(plain_size: int) -> int:
    """Tamaño del objeto cifrado a partir del tamaño en claro."""
    if plain_size <= 0:
        return HEADER_SIZE
    blocks = (plain_size + BLOCK_SIZE - 1) // BLOCK_SIZE
    return HEADER_SIZE + plain_size + MAC_SIZE * blocks


def plain_size(enc_size: int) -> int:
    """Tamaño en claro a partir del tamaño cifrado (sin metadatos externos)."""
    if enc_size <= HEADER_SIZE:
        return 0
    blocks = max(1, (enc_size - HEADER_SIZE + BLOCK_ENC - 1) // BLOCK_ENC)
    for candidate in (blocks - 1, blocks, blocks + 1):
        if candidate < 1:
            continue
        plain = enc_size - HEADER_SIZE - MAC_SIZE * candidate
        if plain < 0:
            continue
        if plain <= candidate * BLOCK_SIZE and (
            candidate == 1 or plain > (candidate - 1) * BLOCK_SIZE
        ):
            return plain
    return max(0, enc_size - HEADER_SIZE)


def derive_key(password: str, salt: bytes | None = None) -> bytes:
    """Deriva la clave de 32 bytes que usa rclone crypt."""
    if not password:
        raise CryptError("falta la contraseña del remoto crypt")
    raw_salt = salt or DEFAULT_SALT
    try:
        return hashlib.scrypt(
            password.encode("utf-8"),
            salt=raw_salt,
            n=SCRYPT_N,
            r=SCRYPT_R,
            p=SCRYPT_P,
            dklen=32,
        )
    except (ValueError, MemoryError) as exc:  # pragma: no cover - entorno raro
        raise CryptError(f"no se pudo derivar la clave: {exc}") from None


def _secretbox(key: bytes):
    try:
        from nacl.secret import SecretBox
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise CryptError(
            "falta PyNaCl para descifrar rclone crypt (pip install pynacl)"
        ) from exc
    return SecretBox(key)


class CryptReader:
    """Descifra por rangos usando ``fetch(offset, length)`` sobre el cifrado."""

    def __init__(
        self,
        fetch: Fetch,
        size: int,
        password: str,
        salt: bytes | None = None,
        *,
        cache_blocks: int = 8,
        header: bytes | None = None,
    ) -> None:
        if size < 0:
            raise CryptError("tamaño en claro inválido")
        self._fetch = fetch
        self.size = int(size)
        self._key = derive_key(password, salt)
        self._box = _secretbox(self._key)
        raw_header = (
            header[:HEADER_SIZE]
            if header is not None and len(header) >= HEADER_SIZE
            else _read_exact(fetch, 0, HEADER_SIZE)
        )
        if not is_crypt(raw_header):
            raise CryptError("el contenido no tiene cabecera de rclone crypt")
        self._nonce = int.from_bytes(raw_header[8:HEADER_SIZE], "little")
        self._cache: OrderedDict[int, bytes] = OrderedDict()
        self._cache_blocks = max(1, int(cache_blocks))
        self._lock = threading.Lock()

    def _nonce_for(self, index: int) -> bytes:
        value = (self._nonce + index) % (1 << (NONCE_SIZE * 8))
        return value.to_bytes(NONCE_SIZE, "little")

    def decrypt_block(self, index: int, chunk: bytes) -> bytes:
        """Descifra un único bloque ``rclone crypt`` ya leído."""
        try:
            return self._box.decrypt(chunk, self._nonce_for(index))
        except Exception as exc:
            raise CryptError(
                "no se pudo descifrar el bloque "
                f"{index}: ¿contraseña o sal incorrectas?"
            ) from exc

    def _decrypt_span(self, first: int, last: int) -> dict[int, bytes]:
        """Descifra un tramo contiguo de bloques con una sola petición."""
        offset = HEADER_SIZE + first * BLOCK_ENC
        last_length = min(BLOCK_SIZE, self.size - last * BLOCK_SIZE)
        total = (last - first) * BLOCK_ENC + last_length + MAC_SIZE
        payload = _read_exact(self._fetch, offset, total)
        blocks: dict[int, bytes] = {}
        position = 0
        for index in range(first, last + 1):
            length = min(BLOCK_SIZE, self.size - index * BLOCK_SIZE)
            chunk = payload[position:position + length + MAC_SIZE]
            position += length + MAC_SIZE
            blocks[index] = self.decrypt_block(index, chunk)
        return blocks

    def _read_block(self, index: int) -> bytes:
        start = index * BLOCK_SIZE
        if start >= self.size:
            return b""
        return self._decrypt_span(index, index)[index]

    def block(self, index: int) -> bytes:
        with self._lock:
            cached = self._cache.get(index)
            if cached is not None:
                self._cache.move_to_end(index)
                return cached
        data = self._read_block(index)
        with self._lock:
            self._cache[index] = data
            self._cache.move_to_end(index)
            while len(self._cache) > self._cache_blocks:
                self._cache.popitem(last=False)
        return data

    def _blocks(self, first: int, last: int) -> dict[int, bytes]:
        """Devuelve los bloques pedidos, agrupando lo que falte en una petición."""
        with self._lock:
            present = {
                index: self._cache[index]
                for index in range(first, last + 1)
                if index in self._cache
            }
            for index in present:
                self._cache.move_to_end(index)
        missing = [
            index for index in range(first, last + 1)
            if index not in present
        ]
        if missing:
            fetched = self._decrypt_span(missing[0], missing[-1])
            present.update(fetched)
            with self._lock:
                for index, data in fetched.items():
                    self._cache[index] = data
                    self._cache.move_to_end(index)
                while len(self._cache) > self._cache_blocks:
                    self._cache.popitem(last=False)
        return present

    def read(self, start: int, length: int) -> bytes:
        """Devuelve ``length`` bytes en claro desde ``start``."""
        if length <= 0 or start >= self.size:
            return b""
        start = max(0, int(start))
        end = min(self.size, start + int(length))
        first = start // BLOCK_SIZE
        last = (end - 1) // BLOCK_SIZE
        blocks = self._blocks(first, last)
        chunks: list[bytes] = []
        for index in range(first, last + 1):
            block = blocks[index]
            block_start = index * BLOCK_SIZE
            low = max(start, block_start) - block_start
            high = min(end, block_start + len(block)) - block_start
            if high > low:
                chunks.append(block[low:high])
        return b"".join(chunks)


def _read_exact(fetch: Fetch, offset: int, length: int) -> bytes:
    """Pide exactamente ``length`` bytes, tolerando respuestas cortas."""
    if length <= 0:
        return b""
    parts: list[bytes] = []
    got = 0
    while got < length:
        chunk = fetch(offset + got, length - got)
        if not chunk:
            break
        parts.append(chunk)
        got += len(chunk)
    data = b"".join(parts)
    if len(data) != length:
        raise CryptError(
            f"respuesta incompleta: se esperaban {length} bytes y llegaron "
            f"{len(data)}"
        )
    return data
