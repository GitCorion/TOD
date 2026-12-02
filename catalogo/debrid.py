"""Cliente mínimo de Real-Debrid.

Se usa solo cuando ``real_debrid_enabled`` está activo y hay
``real_debrid_api_key``. El token no se guarda, no se registra y no se
devuelve nunca al navegador.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import Config

API_BASE = "https://api.real-debrid.com/rest/1.0"
DEFAULT_TIMEOUT = 20.0

ERROR_MESSAGES = {
    22: "Real-Debrid no permite descargar desde esta IP.",
    23: "La cuenta de Real-Debrid no tiene tráfico disponible.",
    24: "El fichero no está disponible en Real-Debrid.",
    35: "Real-Debrid ha bloqueado este fichero.",
    401: "La API key de Real-Debrid no es válida.",
    403: "Real-Debrid rechaza la petición (cuenta o enlace).",
    429: "Real-Debrid está limitando las peticiones.",
}


class DebridError(RuntimeError):
    """Error de Real-Debrid con el código opcional de la API."""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        kind: str = "debrid",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.kind = kind


def enabled(config: Config | None) -> bool:
    """Real-Debrid solo se usa si el interruptor y la key están activos."""
    return bool(
        config is not None
        and getattr(config, "real_debrid_enabled", False)
        and getattr(config, "real_debrid_api_key", None)
    )


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _token(config: Config) -> str:
    token = str(getattr(config, "real_debrid_api_key", None) or "").strip()
    if not token:
        raise DebridError("sin API key de Real-Debrid", kind="auth")
    return token


def _call(
    config: Config,
    method: str,
    path: str,
    *,
    data: dict[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    url = f"{API_BASE}{path}"
    body = None
    headers = {
        "Authorization": f"Bearer {_token(config)}",
        "User-Agent": "TOD/1.0 (+real-debrid)",
    }
    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(
        url, data=body, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            try:
                payload = json.load(response)
            except (ValueError, OSError):
                raise DebridError(
                    "Real-Debrid devolvió una respuesta no válida",
                    kind="http",
                ) from None
            if not isinstance(payload, dict):
                raise DebridError(
                    "Real-Debrid devolvió una respuesta no válida",
                    kind="http",
                )
            return payload
    except urllib.error.HTTPError as exc:
        payload: dict[str, Any] = {}
        try:
            payload = json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:
            payload = {}
        code = _as_int(payload.get("error_code") or exc.code)
        message = (
            ERROR_MESSAGES.get(code)
            or ERROR_MESSAGES.get(exc.code)
            or f"Real-Debrid respondió HTTP {exc.code}"
        )
        raise DebridError(message, code=code, kind="http") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise DebridError(
            f"no se pudo conectar con Real-Debrid: {exc}",
            kind="network",
        ) from None


def unrestrict(
    config: Config, link: str, *, timeout: float = DEFAULT_TIMEOUT
) -> dict[str, Any]:
    """Canjea una URL pública por un enlace de descarga directa."""
    payload = _call(
        config,
        "POST",
        "/unrestrict/link",
        data={"link": link, "remote": 0},
        timeout=timeout,
    )
    if payload.get("error"):
        code = _as_int(payload.get("error_code"))
        raise DebridError(
            ERROR_MESSAGES.get(code) or str(payload["error"]),
            code=code,
        )
    download = str(payload.get("download") or "").strip()
    if not download:
        raise DebridError("Real-Debrid no devolvió enlace de descarga")
    return {
        "download": download,
        "filesize": int(payload.get("filesize") or 0),
        "filename": str(payload.get("filename") or ""),
        "host": str(payload.get("host") or ""),
    }


def check(
    config: Config, *, timeout: float = DEFAULT_TIMEOUT
) -> dict[str, Any]:
    """Estado de la cuenta, sin identidad ni datos personales."""
    payload = _call(config, "GET", "/user", timeout=timeout)
    expiration = payload.get("expiration")
    return {
        "premium": bool(payload.get("premium")),
        "expiration": str(expiration)[:10] if expiration else None,
        "points": payload.get("points"),
    }
