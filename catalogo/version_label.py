"""Etiquetas normalizadas de versiones.

El nombre crudo de un release mezcla grupo, tracker, idioma y sufijos
(``[HDO]``, ``SPANiSH``, ``Cast.``...). Aquí se construye una etiqueta corta
solo con lo que ayuda a elegir: resolución, códec de vídeo, HDR, audio y peso.
El idioma solo se muestra cuando es VOSE; el castellano se da por hecho.
"""

from __future__ import annotations

import re
from typing import Any

SEPARATOR = " · "
_GB = 1024**3
_TB = 1024**4
_MB = 1024**2

_RESOLUTIONS = {
    "4k": "4K",
    "2160p": "4K",
    "2160": "4K",
    "uhd": "4K",
    "1080p": "1080p",
    "1080": "1080p",
    "fhd": "1080p",
    "720p": "720p",
    "720": "720p",
    "576p": "576p",
    "480p": "480p",
    "360p": "360p",
}

_VIDEO_CODECS = {
    "h264": "H.264",
    "h.264": "H.264",
    "avc": "H.264",
    "x264": "H.264",
    "hevc": "HEVC",
    "h265": "HEVC",
    "h.265": "HEVC",
    "x265": "HEVC",
    "av1": "AV1",
    "vp9": "VP9",
    "xvid": "XviD",
    "divx": "DivX",
}

_AUDIO_CODECS = {
    "eac3": "EAC3",
    "dd+": "EAC3",
    "ddplus": "EAC3",
    "dd+ atmos": "EAC3 Atmos",
    "eac3 atmos": "EAC3 Atmos",
    "ac3": "AC3",
    "dd": "AC3",
    "truehd": "TrueHD",
    "truehd atmos": "TrueHD Atmos",
    "dts-hd ma": "DTS-HD MA",
    "dts-hd": "DTS-HD",
    "dts:x": "DTS:X",
    "dts": "DTS",
    "aac": "AAC",
    "flac": "FLAC",
    "opus": "Opus",
    "atmos": "Atmos",
}

_HDR = {
    "dv": "DV",
    "dovi": "DV",
    "dolby vision": "DV",
    "dv-hdr": "DV",
    "dv-hdr10": "DV+HDR10",
    "dv-hdr10+": "DV+HDR10+",
    "hdr10": "HDR10",
    "hdr10+": "HDR10+",
    "hlg": "HLG",
    "hdr": "HDR",
}

_VIDEO_FALLBACK = (
    (r"\bhevc\b|\bh\.?265\b|\bx265\b", "HEVC"),
    (r"\bav1\b", "AV1"),
    (r"\bvp9\b", "VP9"),
    (r"\bh\.?264\b|\bavc\b|\bx264\b", "H.264"),
    (r"\bxvid\b|\bdivx\b", "XviD"),
)

_AUDIO_FALLBACK = (
    (r"truehd", "TrueHD"),
    (r"dts[\s._-]*hd[\s._-]*ma", "DTS-HD MA"),
    (r"dts[\s._-]*hd", "DTS-HD"),
    (r"dts[\s._-]*x", "DTS:X"),
    (r"\bdts\b", "DTS"),
    (r"dd\+|eac3", "EAC3"),
    (r"\bdd\b|\bac3\b", "AC3"),
    (r"\baac\b", "AAC"),
    (r"\bflac\b", "FLAC"),
    (r"\bopus\b", "Opus"),
)

_CHANNELS_RE = re.compile(r"\b([1-8])\s*[._]\s*([01])\b")


def _value(release: Any, name: str) -> Any:
    if release is None:
        return None
    if isinstance(release, dict):
        return release.get(name)
    keys = getattr(release, "keys", None)
    if callable(keys):
        try:
            if name in keys():
                return release[name]
        except Exception:
            pass
    return getattr(release, name, None)


def _text(release: Any) -> str:
    parts = []
    for name in (
        "title", "quality", "codec", "hdr", "parsed_flags",
        "edition", "audio_codec", "audio_channels",
    ):
        value = _value(release, name)
        if value:
            parts.append(str(value))
    return " ".join(parts).casefold()


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def resolution(release: Any) -> str | None:
    raw = str(_value(release, "quality") or "").strip().casefold()
    found = _RESOLUTIONS.get(raw)
    if found:
        return found
    text = _text(release)
    for needle, label in (
        ("2160p", "4K"), ("2160", "4K"), ("4k", "4K"), ("uhd", "4K"),
        ("1080p", "1080p"), ("1080", "1080p"),
        ("720p", "720p"), ("720", "720p"),
        ("576p", "576p"), ("480p", "480p"),
    ):
        if needle in text:
            return label
    width = _int(_value(release, "width"))
    if width >= 3800:
        return "4K"
    if width >= 1900:
        return "1080p"
    if width >= 1200:
        return "720p"
    return None


def video_codec(release: Any) -> str | None:
    raw = str(_value(release, "codec") or "").strip().casefold()
    found = _VIDEO_CODECS.get(raw)
    if found:
        return found
    text = _text(release)
    for pattern, label in _VIDEO_FALLBACK:
        if re.search(pattern, text):
            return label
    return None


def hdr(release: Any) -> str | None:
    raw = str(_value(release, "hdr") or "").strip().casefold()
    found = _HDR.get(raw)
    if found:
        return found
    text = _text(release)
    has_dv = bool(re.search(
        r"dolby[\s._-]*vision|\bdovi\b|\bdvhe\b|\bdvh1\b|\bdv\b", text
    ))
    has_10_plus = "hdr10+" in text or "hdr10 plus" in text
    has_10 = "hdr10" in text
    has_hlg = "hlg" in text
    if has_dv and has_10_plus:
        return "DV+HDR10+"
    if has_dv and has_10:
        return "DV+HDR10"
    if has_dv:
        return "DV"
    if has_10_plus:
        return "HDR10+"
    if has_10:
        return "HDR10"
    if has_hlg:
        return "HLG"
    if "uhdremux" in text or "uhd remux" in text:
        return "HDR10"
    if re.search(r"\bhdr\b", text):
        return "HDR"
    return None


def audio_codec(release: Any) -> str | None:
    raw = str(_value(release, "audio_codec") or "").strip().casefold()
    codec = _AUDIO_CODECS.get(raw)
    text = _text(release)
    if codec is None:
        for pattern, label in _AUDIO_FALLBACK:
            if re.search(pattern, text):
                codec = label
                break
        if codec in ("TrueHD", "EAC3") and "atmos" in text:
            codec = f"{codec} Atmos"
    if codec is None:
        return None
    channels = str(_value(release, "audio_channels") or "").strip()
    if not channels:
        match = _CHANNELS_RE.search(text)
        if match:
            channels = f"{match.group(1)}.{match.group(2)}"
    if channels and not codec.endswith(f" {channels}"):
        return f"{codec} {channels}"
    return codec


def language(release: Any) -> str | None:
    raw = str(_value(release, "audio") or "").strip().casefold()
    return "VOSE" if raw in ("vose", "vo", "v.o.", "v.o.s.e.") else None


def format_size(size_bytes: Any) -> str | None:
    size = _int(size_bytes)
    if size <= 0:
        return None
    if size >= _TB:
        value, unit = size / _TB, "TB"
    elif size >= _GB:
        value, unit = size / _GB, "GB"
    elif size >= _MB:
        value, unit = size / _MB, "MB"
    else:
        value, unit = size / 1024, "KB"
    if unit in ("TB", "GB", "MB"):
        text = f"{value:.1f}".rstrip("0").rstrip(".").replace(".", ",")
    else:
        text = f"{value:.0f}"
    return f"{text} {unit}"


def describe(release: Any, *, size: Any = None) -> dict[str, str | None]:
    """Campos normalizados para API/UI."""
    size_value = _value(release, "size_bytes") if size is None else size
    parts = [
        resolution(release),
        video_codec(release),
        hdr(release),
        audio_codec(release),
        format_size(size_value),
        language(release),
    ]
    return {
        "label": SEPARATOR.join(part for part in parts if part),
        "resolution": parts[0],
        "video_codec": parts[1],
        "hdr_label": parts[2],
        "audio_label": parts[3],
        "size_label": parts[4],
        "language": parts[5],
    }


def version_label(release: Any, *, size: Any = None) -> str:
    return describe(release, size=size)["label"]
