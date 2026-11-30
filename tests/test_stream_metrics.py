import time

from catalogo import stream_metrics


def test_samples_are_filtered_by_key_and_expose_waits(monkeypatch):
    stream_metrics.clear()
    now = time.time()
    stream_metrics.record(
        key="movie:tmdb:1", release_id=42, start=0, end=1048575,
        bytes_sent=1048576, duration_ms=250, piece_wait_ms=1500,
        source="torrent", qbit_calls=2,
    )
    stream_metrics.record(key="movie:tmdb:2", bytes_sent=10)

    samples = stream_metrics.recent("movie:tmdb:1")
    assert len(samples) == 1
    assert samples[0]["release_id"] == 42
    assert samples[0]["stall"] is True
    assert samples[0]["qbit_calls"] == 2
    monkeypatch.setattr(stream_metrics.time, "time", lambda: now + 120)
    assert stream_metrics.recent("movie:tmdb:1") == []


def test_position_stats_detects_stalls_and_rate():
    stream_metrics.clear()
    stream_metrics.record_position("session-a", 0, False)
    stream_metrics.record_position("session-a", 10_000_000, False)
    info = stream_metrics.position_stats("session-a")
    assert info["rate"] > 0
    assert info["samples"] == 2

    stream_metrics.record_position("session-b", 0, False)
    stream_metrics.record_position("session-b", 0, True)
    paused = stream_metrics.position_stats("session-b")
    assert paused["stalls"] == 0  # pausado no cuenta como tirón
