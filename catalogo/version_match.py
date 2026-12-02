"""Elección de versión según las capacidades del dispositivo.

Medusa envía un perfil de dispositivo (ancho máximo, códecs de vídeo/audio,
Dolby Vision, idioma preferido, bitrate) y TOD puntúa cada versión disponible.
Los parámetros antiguos (``max_width``, ``supports_4k``, ``supports_dv``)
siguen funcionando: se convierten a un perfil parcial sin gates de códec.

La elección manual (``?release=``) manda siempre: este módulo solo produce
una recomendación para el cliente, no sustituye la versión pedida.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping

MAX_DEVICE_JSON = 4096

_AUDIO_ALIASES = {
    "castellano": "castellano",
    "espanol": "castellano",
    "español": "castellano",
    "esp": "castellano",
    "es": "castellano",
    "latino": "latino",
    "lat": "latino",
    "vose": "vo",
    "vo": "vo",
    "english": "vo",
    "eng": "vo",
    "unknown": "unknown",
}

_CODEC_ALIASES = {
    "h264": "h264",
    "avc": "h264",
    "x264": "h264",
    "mpeg4": "mpeg4",
    "xvid": "mpeg4",
    "hevc": "hevc",
    "h265": "hevc",
    "x265": "hevc",
    "av1": "av1",
    "vp9": "vp9",
}

_AUDIO_CODEC_ALIASES = {
    "eac3": "eac3",
    "dd+": "eac3",
    "ddp": "eac3",
    "ac3": "ac3",
    "dd": "ac3",
    "dts": "dts",
    "dts-hd": "dts",
    "truehd": "truehd",
    "aac": "aac",
    "flac": "flac",
    "mp3": "mp3",
    "opus": "opus",
}


def _bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _strings(value: Any) -> frozenset[str]:
    if isinstance(value, str):
        return frozenset({value.strip().lower()})
    if isinstance(value, (list, tuple, set)):
        return frozenset(
            str(item).strip().lower() for item in value if str(item).strip()
        )
    return frozenset()


def _audio_langs(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple)):
        values = [str(item) for item in value]
    else:
        return ()
    result: list[str] = []
    for item in values:
        canonical = _AUDIO_ALIASES.get(str(item).strip().lower())
        if canonical and canonical not in result:
            result.append(canonical)
    return tuple(result)


@dataclass(frozen=True)
class DeviceCapabilities:
    max_width: int | None = None
    video_codecs: frozenset[str] = field(default_factory=frozenset)
    supports_4k: bool | None = None
    supports_dv: bool | None = None
    supports_hdr10: bool | None = None
    audio_codecs: frozenset[str] = field(default_factory=frozenset)
    audio_passthrough: str | None = None
    preferred_audio: tuple[str, ...] = ()
    max_bitrate_bps: int | None = None
    # False con los parámetros heredados: solo se aplican ancho/4K/DV.
    profile_received: bool = False

    @classmethod
    def from_params(
        cls, params: Mapping[str, Any] | None = None
    ) -> "DeviceCapabilities":
        params = params or {}
        raw = params.get("device")
        data: dict[str, Any] = {}
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw[:MAX_DEVICE_JSON])
                if isinstance(parsed, dict):
                    data = parsed
            except (ValueError, TypeError):
                data = {}
        width = _int(data.get("max_width"))
        if width is None:
            width = _int(params.get("max_width"))
        if width is not None and width <= 0:
            width = None
        supports_4k = _bool(data.get("supports_4k"))
        if supports_4k is None:
            supports_4k = _bool(params.get("supports_4k"))
        supports_dv = _bool(data.get("supports_dv"))
        if supports_dv is None:
            supports_dv = _bool(params.get("supports_dv"))
        bitrate = _int(data.get("max_bitrate_bps"))
        if bitrate is not None and bitrate <= 0:
            bitrate = None
        passthrough = data.get("audio_passthrough")
        passthrough = (
            str(passthrough).strip().lower()
            if passthrough is not None else None
        )
        if passthrough not in ("off", "auto", "direct"):
            passthrough = None
        return cls(
            max_width=width,
            video_codecs=_strings(data.get("video_codecs")),
            supports_4k=supports_4k,
            supports_dv=supports_dv,
            supports_hdr10=_bool(data.get("supports_hdr10")),
            audio_codecs=_strings(data.get("audio_codecs")),
            audio_passthrough=passthrough,
            preferred_audio=_audio_langs(data.get("preferred_audio")),
            max_bitrate_bps=bitrate,
            profile_received=bool(data),
        )

    def public(self) -> dict[str, Any]:
        return {
            "max_width": self.max_width,
            "video_codecs": sorted(self.video_codecs),
            "supports_4k": self.supports_4k,
            "supports_dv": self.supports_dv,
            "supports_hdr10": self.supports_hdr10,
            "audio_codecs": sorted(self.audio_codecs),
            "audio_passthrough": self.audio_passthrough,
            "preferred_audio": list(self.preferred_audio),
            "max_bitrate_bps": self.max_bitrate_bps,
        }


def _release_value(release: Any, name: str) -> Any:
    if release is None:
        return None
    if isinstance(release, Mapping):
        return release.get(name)
    keys = getattr(release, "keys", None)
    if callable(keys) and name in keys():
        return release[name]
    return getattr(release, name, None)


def _text(release: Any, *names: str) -> str:
    values = []
    for name in names:
        value = _release_value(release, name)
        if value:
            values.append(str(value))
    return " ".join(values).casefold()


def release_traits(release: Any) -> dict[str, Any]:
    """Características reproducibles deducidas del release (sin ffprobe)."""
    text = _text(
        release, "title", "quality", "codec", "hdr", "parsed_flags", "edition"
    )
    quality = str(_release_value(release, "quality") or "").casefold()
    is_4k = "2160" in text or "4k" in quality or "uhd" in quality
    is_720 = "720" in text or "720" in quality
    width = 3840 if is_4k else (1280 if is_720 else 1920)
    video_codec = None
    for needle, codec in (
        ("av1", "av1"), ("vp9", "vp9"), ("hevc", "hevc"),
        ("h265", "hevc"), ("x265", "hevc"), ("h264", "h264"),
        ("avc", "h264"), ("x264", "h264"),
    ):
        if needle in text:
            video_codec = codec
            break
    if video_codec is None:
        raw_codec = str(_release_value(release, "codec") or "").casefold()
        video_codec = _CODEC_ALIASES.get(raw_codec)
    audio_codec = None
    raw_audio_codec = str(
        _release_value(release, "audio_codec") or ""
    ).casefold()
    if raw_audio_codec:
        audio_codec = _AUDIO_CODEC_ALIASES.get(
            raw_audio_codec, raw_audio_codec
        )
    if audio_codec is None:
        for needle, codec in (
            ("truehd", "truehd"), ("dts-hd", "dts"), ("dts", "dts"),
            ("eac3", "eac3"), ("dd+", "eac3"), ("ac3", "ac3"),
            ("aac", "aac"), ("flac", "flac"),
        ):
            if needle in text:
                audio_codec = codec
                break
    audio_raw = str(_release_value(release, "audio") or "").casefold()
    audio_lang = _AUDIO_ALIASES.get(audio_raw, "unknown")
    if audio_lang == "unknown" and audio_codec == "aac":
        # Un AAC sin etiqueta de idioma suele ser VO; no lo promocionamos.
        audio_lang = "unknown"
    try:
        size = int(_release_value(release, "size_bytes") or 0)
    except (TypeError, ValueError):
        size = 0
    try:
        seeders = int(_release_value(release, "seeders") or 0)
    except (TypeError, ValueError):
        seeders = 0
    health = str(_release_value(release, "health") or "unknown").casefold()
    return {
        "width": width,
        "is_4k": is_4k,
        "video_codec": video_codec,
        "is_dv": any(
            needle in text for needle in ("dolby vision", "dovi", "dvhe", "dvh1")
        ),
        "hdr10": "hdr10" in text or ("hdr" in text and "dolby" not in text),
        "ten_bit": "10bit" in text or "10-bit" in text,
        "audio_codec": audio_codec,
        "audio_lang": audio_lang,
        "size": size,
        "seeders": seeders,
        "health": health,
    }


@dataclass(frozen=True)
class MatchResult:
    compatible: bool
    score: float
    reasons: tuple[str, ...]


def match_release(
    release: Any,
    caps: DeviceCapabilities,
    *,
    runtime_seconds: int | None = None,
) -> MatchResult:
    """Puntúa un release. ``score`` está en 0..100; mayor es mejor."""
    traits = release_traits(release)
    reasons: list[str] = []
    score = 60.0
    width = traits["width"]
    # Con el perfil completo, ``max_width`` es un límite real del dispositivo.
    # Con los parámetros heredados solo se usaba para detectar 4K, así que no
    # debemos descartar un 1080p por un max_width=1340 heredado.
    if (
        caps.profile_received
        and caps.max_width is not None
        and width > caps.max_width
    ):
        return MatchResult(False, 0.0, ("resolution_unsupported",))
    if width >= 3840:
        if caps.supports_4k is True:
            score += 10
            reasons.append("4k_supported")
        elif caps.supports_4k is False:
            return MatchResult(False, 0.0, ("4k_unsupported",))
        elif caps.max_width is not None and caps.max_width < 3840:
            return MatchResult(False, 0.0, ("4k_unsupported",))
    elif width <= 1280:
        score += 1
    if caps.profile_received and caps.video_codecs:
        codec = traits["video_codec"]
        if codec and codec not in caps.video_codecs:
            return MatchResult(False, 0.0, ("video_codec_unsupported",))
        if codec in ("hevc", "av1", "vp9"):
            score += 4
            reasons.append(f"{codec}_supported")
    if traits["is_dv"]:
        if caps.supports_dv is False:
            return MatchResult(False, 0.0, ("dolby_vision_unsupported",))
        if caps.supports_dv is True:
            score += 9
            reasons.append("dolby_vision_supported")
    if traits["hdr10"]:
        if caps.supports_hdr10 is True:
            score += 4
            reasons.append("hdr10_supported")
        elif caps.supports_hdr10 is False:
            score -= 2
            reasons.append("hdr10_may_transcode")
    audio_codec = traits["audio_codec"]
    if caps.profile_received and caps.audio_codecs and audio_codec:
        if audio_codec not in caps.audio_codecs:
            if caps.audio_passthrough in (None, "off"):
                score -= 12
                reasons.append("audio_will_transcode")
            else:
                score -= 3
                reasons.append("audio_passthrough")
        else:
            score += 3
            reasons.append("audio_supported")
    if caps.preferred_audio:
        lang = traits["audio_lang"]
        if lang in caps.preferred_audio:
            position = caps.preferred_audio.index(lang)
            bonus = (12, 8, 5, 3, 2)[min(position, 4)]
            score += bonus
            reasons.append(f"audio_{lang}_preferred")
        elif lang == "unknown":
            score -= 2
    if caps.max_bitrate_bps and runtime_seconds and traits["size"]:
        if traits["size"] > caps.max_bitrate_bps * runtime_seconds * 1.2:
            score -= 8
            reasons.append("bitrate_high")
    health = traits["health"]
    if health == "alive":
        score += 8
        reasons.append("alive")
    elif health == "unknown":
        score += 3
    elif health in ("dead", "stale", "blocked"):
        score -= 10
        reasons.append(f"health_{health}")
    if traits["seeders"] > 0:
        score += min(6, traits["seeders"] / 20.0)
    return MatchResult(
        bool(compatible_score(score)),
        round(max(0.0, min(100.0, score)), 2),
        tuple(reasons),
    )


def compatible_score(score: float) -> bool:
    return score > 0


def select_version(
    versions: list[dict[str, Any]],
    caps: DeviceCapabilities,
    *,
    runtime_seconds: int | None = None,
    reason: str = "device_match",
    prefer_smallest: bool = False,
) -> dict[str, Any]:
    """Devuelve la recomendación y el desglose para la respuesta de TOD.

    Con ``prefer_smallest`` el orden por defecto es: primero lo que se puede
    reproducir ahora, después episodios sueltos antes que packs y, dentro de
    cada grupo, el fichero más pequeño. Así el ``.strm`` multiversión elige
    algo que arranca rápido en vez del 4K más grande.
    """
    scored: list[dict[str, Any]] = []
    for version in versions:
        rid = version.get("release_id")
        result = match_release(version, caps, runtime_seconds=runtime_seconds)
        row = dict(version)
        row["compatible"] = bool(version.get("compatible")) and result.compatible
        row["match_score"] = result.score
        row["match_reasons"] = list(result.reasons)
        scored.append(row)

    if prefer_smallest:
        def size_key(item: dict[str, Any]) -> int:
            value = item.get("sort_size") or item.get("size_bytes") or 0
            return int(value) or 999999999999

        scored.sort(
            key=lambda item: (
                0 if (item.get("compatible") and item.get("available")) else
                (1 if item.get("available") else
                 (2 if item.get("compatible") else 3)),
                1 if item.get("is_pack") else 0,
                size_key(item),
                int(item.get("release_id") or 0),
            )
        )
    else:
        scored.sort(
            key=lambda item: (
                0 if (item.get("compatible") and item.get("available")) else 1,
                -float(item.get("match_score") or 0),
                int(item.get("size_bytes") or 0),
                int(item.get("release_id") or 0),
            )
        )
    best = next(
        (item for item in scored if item.get("compatible") and item.get("available")),
        None,
    )
    if best is None:
        best = next((item for item in scored if item.get("compatible")), None)
    if best is None:
        best = next((item for item in scored if item.get("available")), None)
    breakdown = [
        {
            "release_id": item.get("release_id"),
            "score": item.get("match_score"),
            "compatible": bool(item.get("compatible")),
            "available": bool(item.get("available")),
            "reasons": item.get("match_reasons", []),
        }
        for item in scored
    ]
    return {
        "matched_release_id": best.get("release_id") if best else None,
        "reason": reason if best is not None else "none",
        "score_breakdown": breakdown,
        "device": caps.public() if caps.profile_received else None,
    }
