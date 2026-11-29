import json

from catalogo.version_match import DeviceCapabilities, match_release, select_version


def _release(**overrides):
    row = {
        "id": 1,
        "title": "Pelicula 2160p HEVC DoVi",
        "quality": "2160p",
        "codec": "hevc",
        "hdr": "dolby vision",
        "audio": "castellano",
        "audio_codec": "eac3",
        "size_bytes": 20 * 1024**3,
        "seeders": 12,
        "health": "alive",
    }
    row.update(overrides)
    return row


def _caps(**overrides):
    data = {
        "max_width": 3840,
        "video_codecs": ["h264", "hevc", "av1"],
        "supports_4k": True,
        "supports_dv": True,
        "supports_hdr10": True,
        "audio_codecs": ["aac", "eac3", "ac3"],
        "audio_passthrough": "off",
        "preferred_audio": ["castellano"],
        "max_bitrate_bps": 120_000_000,
    }
    data.update(overrides)
    return DeviceCapabilities.from_params({"device": json.dumps(data)})


def test_device_profile_is_parsed_and_legacy_params_degrade():
    caps = _caps()
    assert caps.profile_received is True
    assert caps.max_width == 3840
    assert "hevc" in caps.video_codecs
    assert caps.preferred_audio == ("castellano",)

    legacy = DeviceCapabilities.from_params(
        {"max_width": "1340", "supports_4k": "false", "supports_dv": "false"}
    )
    assert legacy.profile_received is False
    assert legacy.supports_4k is False
    assert legacy.video_codecs == frozenset()


def test_4k_rejected_on_1080p_device_and_hevc_rejected_without_codec():
    four_k = _release()
    result = match_release(four_k, _caps(max_width=1920, supports_4k=False))
    assert result.compatible is False
    assert "4k_unsupported" in result.reasons or "resolution_unsupported" in result.reasons

    result = match_release(four_k, _caps(video_codecs=["h264"]))
    assert result.compatible is False
    assert "video_codec_unsupported" in result.reasons


def test_legacy_max_width_does_not_reject_1080p():
    hd = _release(
        title="Pelicula 1080p H264", quality="1080p", codec="h264",
        hdr="", size_bytes=4 * 1024**3,
    )
    legacy = DeviceCapabilities.from_params(
        {"max_width": "1340", "supports_4k": "false", "supports_dv": "false"}
    )
    assert match_release(hd, legacy).compatible is True


def test_preferred_audio_and_dolby_vision_affect_score():
    spanish = _release()
    latino = _release(
        audio="latino", audio_codec="aac", title="Pelicula 1080p H264",
        quality="1080p", hdr="",
    )
    caps = _caps(preferred_audio=["latino"], max_width=1920, supports_4k=False)
    assert match_release(latino, caps).score > match_release(spanish, caps).score
    dv = match_release(_release(), _caps(supports_dv=True))
    assert "dolby_vision_supported" in dv.reasons


def test_select_version_prefers_best_available_compatible():
    versions = [
        {
            "release_id": 1, "title": "4K DV HEVC", "quality": "2160p",
            "codec": "hevc", "hdr": "dolby vision", "audio": "latino",
            "size_bytes": 20 * 1024**3, "seeders": 2, "health": "alive",
            "available": True, "compatible": True,
        },
        {
            "release_id": 2, "title": "1080p H264 Cast", "quality": "1080p",
            "codec": "h264", "hdr": "", "audio": "castellano",
            "size_bytes": 4 * 1024**3, "seeders": 20, "health": "alive",
            "available": True, "compatible": True,
        },
    ]
    caps = _caps(
        max_width=1920, supports_4k=False, video_codecs=["h264"],
        preferred_audio=["castellano"],
    )
    selection = select_version(versions, caps)
    assert selection["matched_release_id"] == 2
    assert selection["reason"] == "device_match"
    assert {item["release_id"] for item in selection["score_breakdown"]} == {1, 2}
