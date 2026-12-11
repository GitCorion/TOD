"""Puente entre TOD y rclone.

TOD solo usa rclone para tres cosas, y siempre en la rama de Real-Debrid:

1. Traducir una ruta del montaje FUSE a ``remoto:ruta``.
2. Obtener la URL pública del fichero (``rclone link``).
3. Leer la contraseña del remoto ``crypt`` desde ``rclone.conf``.

Si no hay montaje ``fuse.rclone``, estas funciones no se llaman y TOD sirve el
fichero como siempre (disco nativo o ruta local).
"""

from __future__ import annotations

import configparser
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .config import Config

DEFAULT_CONFIG_NAME = Path("rclone") / "rclone.conf"
MOUNTS_FILE = Path("/proc/mounts")
RCLONE_TIMEOUT = 25.0
LINK_TIMEOUT = 30.0
DISCOVER_TIMEOUT = 5.0
LINK_TTL = 2 * 60 * 60
_URL_RE = re.compile(r"https?://\S+")
_ESCAPES = {
    "040": " ",
    "011": "\t",
    "012": "\n",
    "134": "\\",
}


class RcloneError(RuntimeError):
    """rclone falló o el montaje no permite resolver la ruta."""

    def __init__(self, message: str, *, timed_out: bool = False) -> None:
        super().__init__(message)
        self.timed_out = timed_out


@dataclass(frozen=True)
class Mount:
    source: str
    mountpoint: str
    fstype: str

    @property
    def is_rclone(self) -> bool:
        return self.fstype in ("fuse.rclone", "rclone")


def _unescape(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        code = match.group(1)
        return _ESCAPES.get(code, "\\" + code)

    return re.sub(r"\\([0-7]{3})", replace, value)


def read_mounts(path: Path | str = MOUNTS_FILE) -> list[Mount]:
    """Lee ``/proc/mounts`` sin depender de la herramienta ``mount``."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    mounts: list[Mount] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mounts.append(
            Mount(
                source=_unescape(parts[0]),
                mountpoint=_unescape(parts[1]),
                fstype=parts[2],
            )
        )
    return mounts


def _under(path: str, mountpoint: str) -> bool:
    if mountpoint == "/":
        return path.startswith("/")
    return path == mountpoint or path.startswith(mountpoint.rstrip("/") + "/")


def remote_for_path(
    path: str | Path,
    mounts: Iterable[Mount] | None = None,
) -> str | None:
    """Devuelve ``remoto:ruta`` si ``path`` está bajo un montaje rclone."""
    target = os.path.normpath(str(path))
    candidates = list(mounts) if mounts is not None else read_mounts()
    best: Mount | None = None
    for mount in candidates:
        if not mount.is_rclone or ":" not in mount.source:
            continue
        if not _under(target, mount.mountpoint):
            continue
        if best is None or len(mount.mountpoint) > len(best.mountpoint):
            best = mount
    if best is None:
        return None
    name, _, root = best.source.partition(":")
    root = root.strip("/")
    if target == best.mountpoint:
        relative = ""
    else:
        relative = target[len(best.mountpoint):].lstrip("/")
    parts = [part for part in (root, relative) if part]
    if not parts:
        return f"{name}:"
    return f"{name}:{'/'.join(parts)}"


def default_config() -> Path:
    """Ruta estándar de rclone según su entorno (sin ejecutar rclone)."""
    explicit = os.environ.get("RCLONE_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        return Path(base).expanduser() / DEFAULT_CONFIG_NAME
    return Path.home() / ".config" / DEFAULT_CONFIG_NAME


_DISCOVERED: Path | None = None
_DISCOVER_TRIED = False
_DISCOVER_LOCK = threading.Lock()


def discover_config() -> Path | None:
    """Pregunta a rclone dónde está su configuración («rclone config file»)."""
    global _DISCOVERED, _DISCOVER_TRIED
    with _DISCOVER_LOCK:
        if _DISCOVER_TRIED:
            return _DISCOVERED
        _DISCOVER_TRIED = True
        try:
            proc = subprocess.run(
                ["rclone", "config", "file"],
                capture_output=True,
                text=True,
                timeout=DISCOVER_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        for line in reversed(proc.stdout.splitlines()):
            text = line.strip()
            if not text:
                continue
            candidate = Path(text).expanduser()
            if candidate.is_file():
                _DISCOVERED = candidate
                break
        return _DISCOVERED


def config_path(config: Config | None) -> Path:
    """rclone.conf: ajuste explícito, RCLONE_CONFIG, XDG o ruta estándar."""
    raw = getattr(config, "rclone_config", None) if config is not None else None
    if raw:
        return Path(raw).expanduser()
    return discover_config() or default_config()


def _rclone(
    args: list[str],
    *,
    config_file: Path,
    timeout: float = RCLONE_TIMEOUT,
) -> str:
    env = dict(os.environ)
    env["RCLONE_CONFIG"] = str(config_file)
    try:
        proc = subprocess.run(
            ["rclone", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except FileNotFoundError as exc:
        raise RcloneError("rclone no está instalado") from exc
    except subprocess.TimeoutExpired as exc:
        raise RcloneError("rclone no respondió a tiempo", timed_out=True) from exc
    if proc.returncode != 0:
        raise RcloneError(_clean_error(proc.stderr or proc.stdout))
    return proc.stdout.strip()


def _clean_error(text: str) -> str:
    """Mensaje corto y sin URLs para logs o para la web."""
    message = " ".join(str(text or "").split())
    message = _URL_RE.sub("<url>", message)
    return message[:300] or "rclone falló"


def _sections(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        with path.open(encoding="utf-8") as handle:
            parser.read_file(handle)
    except OSError as exc:
        raise RcloneError(f"no se puede leer {path}: {exc}") from exc
    except configparser.Error as exc:
        raise RcloneError(f"rclone.conf no es válido: {exc}") from exc
    return parser


def _section(parser: configparser.ConfigParser, remote: str) -> dict[str, str]:
    if not parser.has_section(remote):
        raise RcloneError(f"el remoto {remote} no está en rclone.conf")
    return {key: value for key, value in parser.items(remote)}


def reveal(obscured: str, *, config_file: Path) -> str:
    """Revela un valor ofuscado de rclone.conf con ``rclone reveal``."""
    value = str(obscured or "").strip()
    if not value:
        return ""
    return _rclone(["reveal", "--", value], config_file=config_file)


@dataclass(frozen=True)
class CryptKey:
    password: str
    salt: bytes | None


_KEY_CACHE: dict[tuple[str, str, str], CryptKey] = {}
_KEY_LOCK = threading.Lock()
_KEY_INFLIGHT: dict[tuple[str, str, str], threading.Lock] = {}


def _inflight_lock(
    mapping: dict[Any, threading.Lock], guard: threading.Lock, key: Any
) -> threading.Lock:
    """Devuelve un lock dedicado por clave para evitar llamadas duplicadas."""
    with guard:
        lock = mapping.get(key)
        if lock is None:
            lock = threading.Lock()
            mapping[key] = lock
        return lock


def crypt_key(remote: str, config: Config | None = None) -> CryptKey:
    """Contraseña y sal del remoto ``crypt``, con caché por configuración."""
    path = config_path(config)
    parser = _sections(path)
    values = _section(parser, remote)
    if values.get("type", "").strip().lower() != "crypt":
        raise RcloneError(f"el remoto {remote} no es de tipo crypt")
    obscured = values.get("password", "")
    if not obscured:
        raise RcloneError(f"el remoto {remote} no tiene contraseña")
    key = (str(path), remote, obscured)
    with _KEY_LOCK:
        cached = _KEY_CACHE.get(key)
    if cached is not None:
        return cached
    with _inflight_lock(_KEY_INFLIGHT, _KEY_LOCK, key):
        with _KEY_LOCK:
            cached = _KEY_CACHE.get(key)
        if cached is not None:
            return cached
        password = reveal(obscured, config_file=path)
        if not password:
            raise RcloneError(f"no se pudo revelar la contraseña de {remote}")
        salt_text = values.get("password2", "")
        salt = (
            reveal(salt_text, config_file=path).encode("utf-8")
            if salt_text
            else None
        )
        result = CryptKey(password=password, salt=salt)
        with _KEY_LOCK:
            _KEY_CACHE[key] = result
        return result


_LINK_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_LINK_LOCK = threading.Lock()
_LINK_INFLIGHT: dict[tuple[str, str], threading.Lock] = {}


def public_link(
    remote_path: str,
    config: Config | None = None,
    *,
    refresh: bool = False,
    ttl: float = LINK_TTL,
) -> str:
    """URL pública del fichero, con caché para no repetir ``rclone link``."""
    path = config_path(config)
    key = (str(path), remote_path)
    now = time.monotonic()
    if not refresh:
        with _LINK_LOCK:
            cached = _LINK_CACHE.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
    with _inflight_lock(_LINK_INFLIGHT, _LINK_LOCK, key):
        now = time.monotonic()
        if not refresh:
            with _LINK_LOCK:
                cached = _LINK_CACHE.get(key)
            if cached is not None and cached[0] > now:
                return cached[1]
        url = _rclone(
            ["link", remote_path], config_file=path, timeout=LINK_TIMEOUT
        )
        url = url.splitlines()[-1].strip() if url else ""
        if not url.startswith(("http://", "https://")):
            raise RcloneError("rclone link no devolvió una URL")
        with _LINK_LOCK:
            _LINK_CACHE[key] = (time.monotonic() + ttl, url)
        return url


def invalidate_link(remote_path: str, config: Config | None = None) -> None:
    key = (str(config_path(config)), remote_path)
    with _LINK_LOCK:
        _LINK_CACHE.pop(key, None)


def clear_caches() -> None:
    """Solo para tests: vacía las cachés de proceso."""
    with _LINK_LOCK:
        _LINK_CACHE.clear()
    with _KEY_LOCK:
        _KEY_CACHE.clear()
