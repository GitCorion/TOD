from catalogo import version_label as vl

GB = 1024**3
MB = 1024**2
TB = 1024**4


def test_label_from_structured_fields():
    release = {
        "quality": "4K",
        "codec": "HEVC",
        "hdr": "DV-HDR10",
        "audio_codec": "TrueHD Atmos",
        "audio_channels": "7.1",
        "audio": "castellano",
        "size_bytes": int(43.4 * GB),
    }
    label = vl.version_label(release)
    assert label == "4K · HEVC · DV+HDR10 · TrueHD Atmos 7.1 · 43,4 GB"
    assert "SDR" not in label
    assert "Cast" not in label


def test_label_vose_and_no_sdr():
    release = {
        "quality": "1080p",
        "codec": "H264",
        "hdr": None,
        "audio_codec": "DD+ Atmos",
        "audio_channels": "5.1",
        "audio": "vose",
        "size_bytes": int(8.8 * GB),
    }
    label = vl.version_label(release)
    assert label == "1080p · H.264 · EAC3 Atmos 5.1 · 8,8 GB · VOSE"
    assert "SDR" not in label


def test_language_only_vose():
    base = {
        "quality": "1080p", "codec": "H264", "audio_codec": "AAC",
        "audio_channels": "2.0", "size_bytes": 2 * GB,
    }
    assert "VOSE" not in vl.version_label({**base, "audio": "castellano"})
    assert "VOSE" not in vl.version_label({**base, "audio": "latino"})
    assert "VOSE" in vl.version_label({**base, "audio": "vose"})


def test_label_falls_back_to_title_without_noise():
    release = {
        "title": "Movie.2024.1080p.WEB-DL.AVC.DD+5.1.Castellano.HDO.mkv SPANiSH",
        "size_bytes": int(2.1 * GB),
    }
    label = vl.version_label(release)
    assert label == "1080p · H.264 · EAC3 5.1 · 2,1 GB"
    for noise in ("HDO", "SPANiSH", "Cast", "SUBS", "DUAL", "MULTI"):
        assert noise not in label


def test_structured_fields_win_over_title():
    release = {
        "title": "Movie.2024.1080p.H264-GROUP",
        "quality": "4K",
        "codec": "HEVC",
        "hdr": "HDR10",
        "audio_codec": "EAC3",
        "audio_channels": "5.1",
        "size_bytes": 10 * GB,
    }
    label = vl.version_label(release)
    assert label.startswith("4K · HEVC · HDR10 · EAC3 5.1")


def test_hdr_combinations_and_hdrip_is_not_hdr():
    assert vl.hdr({"hdr": "DV-HDR10+"}) == "DV+HDR10+"
    assert vl.hdr({"hdr": "HDR10"}) == "HDR10"
    assert vl.hdr({"title": "Movie.2024.1080p.HLG"}) == "HLG"
    assert vl.hdr({"title": "Movie.2024.1080p.HDRip"}) is None


def test_audio_fallback_from_title():
    release = {"title": "Movie.2024.1080p.TrueHD.Atmos.7.1", "size_bytes": GB}
    assert vl.audio_codec(release) == "TrueHD Atmos 7.1"
    assert "TrueHD Atmos 7.1" in vl.version_label(release)


def test_size_format():
    assert vl.format_size(850 * MB) == "850 MB"
    assert vl.format_size(8 * GB) == "8 GB"
    assert vl.format_size(int(1.2 * TB)) == "1,2 TB"
    assert vl.format_size(0) is None
    assert vl.format_size(None) is None


def test_size_override_for_episode():
    release = {
        "quality": "1080p", "codec": "H264", "audio_codec": "AAC",
        "audio_channels": "2.0", "size_bytes": 20 * GB,
    }
    assert vl.version_label(release, size=800 * MB).endswith("800 MB")


def test_unknown_fields_are_omitted():
    assert vl.version_label({}) == ""
    assert vl.version_label({"size_bytes": GB}) == "1 GB"


def test_describe_fields():
    release = {
        "quality": "4K", "codec": "HEVC", "hdr": "HDR10",
        "audio_codec": "EAC3", "audio_channels": "5.1",
        "audio": "vose", "size_bytes": int(4.5 * GB),
    }
    data = vl.describe(release)
    assert data == {
        "label": "4K · HEVC · HDR10 · EAC3 5.1 · 4,5 GB · VOSE",
        "resolution": "4K",
        "video_codec": "HEVC",
        "hdr_label": "HDR10",
        "audio_label": "EAC3 5.1",
        "size_label": "4,5 GB",
        "language": "VOSE",
    }
