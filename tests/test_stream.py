import io
import time
from pathlib import Path

import pytest

from catalogo.stream import (
    RangeNotSatisfiable,
    SeekNotReady,
    StreamTimeout,
    file_offset,
    find_file,
    stream_torrent_file,
    wait_pieces,
)

MB = 1024 * 1024


class FakeHandler:
    def __init__(self):
        self.status = None
        self.headers = {}
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.headers[name] = value

    def end_headers(self):
        pass


class FakeQbit:
    def __init__(self, files, states, piece_size=MB):
        self._files = files
        self._states = states
        self._piece_size = piece_size
        self.calls = 0

    def files(self, info_hash):
        return list(self._files)

    def properties(self, info_hash):
        return {"piece_size": self._piece_size}

    def piece_states(self, info_hash):
        self.calls += 1
        return list(self._states)


def make_files(tmp_path):
    first = tmp_path / "first.mkv"
    second = tmp_path / "second.mkv"
    first.write_bytes(b"A" * MB)
    second.write_bytes(b"B" * (2 * MB))
    files = [
        {"index": 0, "name": "first.mkv", "size": MB},
        {"index": 1, "name": "second.mkv", "size": 2 * MB},
    ]
    return files, first, second


def test_file_offset_and_find(tmp_path):
    files, _first, second = make_files(tmp_path)
    assert file_offset(files, 0) == 0
    assert file_offset(files, 1) == MB
    assert find_file("second.mkv", [str(tmp_path)]) == second


def test_stream_second_file_uses_global_offset_and_range(tmp_path):
    files, _first, second = make_files(tmp_path)
    qbit = FakeQbit(files, [2, 2, 2, 2])
    handler = FakeHandler()
    stream_torrent_file(
        handler, qbit, "hash", 1, 0, MB - 1,
        roots=[str(tmp_path)], timeout=1,
    )
    assert handler.status == 206
    assert handler.headers["Content-Range"] == f"bytes 0-{MB-1}/{2*MB}"
    assert handler.headers["Content-Length"] == str(MB)
    assert handler.wfile.getvalue() == b"B" * MB


def test_stream_head_has_no_body(tmp_path):
    files, _first, _second = make_files(tmp_path)
    qbit = FakeQbit(files, [2, 2, 2, 2])
    handler = FakeHandler()
    stream_torrent_file(
        handler, qbit, "hash", 0, 0, 99,
        roots=[str(tmp_path)], timeout=1, head=True,
    )
    assert handler.status == 206
    assert handler.wfile.getvalue() == b""


def test_far_seek_times_out_before_headers(tmp_path):
    files, _first, _second = make_files(tmp_path)
    qbit = FakeQbit(files, [2, 0, 0, 0])
    handler = FakeHandler()
    with pytest.raises(StreamTimeout):
        stream_torrent_file(
            handler, qbit, "hash", 1, 0, MB - 1,
            roots=[str(tmp_path)], timeout=0.01,
        )
    assert handler.status is None


def test_range_out_of_bounds():
    files = [{"index": 0, "name": "x.mkv", "size": 10}]
    qbit = FakeQbit(files, [2])
    handler = FakeHandler()
    with pytest.raises(RangeNotSatisfiable):
        stream_torrent_file(
            handler, qbit, "hash", 0, 10, 20, roots=["/tmp"], timeout=0.01
        )


def test_stream_reuses_piece_states_for_ready_chunks(tmp_path):
    movie = tmp_path / "movie.mkv"
    movie.write_bytes(b"S" * (8 * MB))
    files = [{"index": 0, "name": "movie.mkv", "size": 8 * MB}]
    piece = 256 * 1024
    qbit = FakeQbit(files, [2] * (8 * MB // piece), piece_size=piece)
    handler = FakeHandler()
    stream_torrent_file(
        handler, qbit, "hash", 0, 0, 8 * MB - 1,
        roots=[str(tmp_path)], timeout=1,
    )
    assert len(handler.wfile.getvalue()) == 8 * MB
    # Una sola consulta: las 32 piezas ya estaban listas y se sirven en 8 bloques.
    assert qbit.calls == 1


def test_stream_only_refreshes_while_waiting_at_download_frontier(tmp_path):
    movie = tmp_path / "movie.mkv"
    movie.write_bytes(b"F" * (4 * MB))
    files = [{"index": 0, "name": "movie.mkv", "size": 4 * MB}]

    class FlipQbit(FakeQbit):
        def piece_states(self, info_hash):
            super().piece_states(info_hash)
            if self.calls >= 3:
                return [2, 2, 2, 2]
            return list(self._states)

    qbit = FlipQbit(files, [2, 2, 0, 0])
    handler = FakeHandler()
    stream_torrent_file(
        handler, qbit, "hash", 0, 0, 4 * MB - 1,
        roots=[str(tmp_path)], timeout=5, buffer_bytes=2 * MB,
    )
    assert handler.wfile.getvalue() == b"F" * (4 * MB)
    assert 1 < qbit.calls <= 4


def test_wait_pieces_checks_global_range():
    class Q:
        def __init__(self):
            self.calls = 0

        def piece_states(self, info_hash):
            self.calls += 1
            return [2, 2, 2, 2, 2]

    q = Q()
    assert wait_pieces(q, "hash", MB, MB, MB, timeout=0.1)
    assert q.calls == 1
    assert wait_pieces(q, "hash", 0, 6 * MB, MB, timeout=0.01) is False


def test_on_first_byte_fires_once_per_response(tmp_path):
    files, _first, _second = make_files(tmp_path)
    qbit = FakeQbit(files, [2, 2, 2, 2])
    handler = FakeHandler()
    calls = []
    stream_torrent_file(
        handler, qbit, "hash", 1, 0, 2 * MB - 1,
        roots=[str(tmp_path)], timeout=1,
        on_first_byte=lambda: calls.append(1),
    )
    assert handler.wfile.getvalue() == b"B" * (2 * MB)
    assert calls == [1]


def test_far_seek_fails_fast_with_real_position(tmp_path):
    big = tmp_path / "big.mkv"
    big.write_bytes(b"C" * (20 * MB))
    files = [{"index": 0, "name": "big.mkv", "size": 20 * MB}]
    states = [2, 2] + [0] * 18
    qbit = FakeQbit(files, states)
    handler = FakeHandler()
    started = time.monotonic()
    with pytest.raises(SeekNotReady) as caught:
        stream_torrent_file(
            handler, qbit, "hash", 0, 15 * MB, 16 * MB - 1,
            roots=[str(tmp_path)], timeout=5,
        )
    assert caught.value.available == 2 * MB
    assert caught.value.position == 15 * MB
    assert handler.status is None
    assert time.monotonic() - started < 1


def test_multifile_pack_seek_and_start(tmp_path):
    # Episodio 1: 10 MB, Episodio 2: 20 MB (offset 10 MB)
    ep1 = tmp_path / "ep1.mkv"
    ep1.write_bytes(b"1" * (10 * MB))
    ep2 = tmp_path / "ep2.mkv"
    ep2.write_bytes(b"2" * (20 * MB))
    files = [
        {"index": 0, "name": "ep1.mkv", "size": 10 * MB},
        {"index": 1, "name": "ep2.mkv", "size": 20 * MB},
    ]
    # Piezas de 1 MB:
    # 0..9 son ep1 (no descargadas, states=0)
    # 10..13 son las primeras 4 piezas de ep2 (descargadas, states=2)
    # 14..29 son el resto de ep2 (no descargadas, states=0)
    states = [0] * 10 + [2, 2, 2, 2] + [0] * 16
    qbit = FakeQbit(files, states)

    # 1. Reproducir desde el inicio (start=0) de ep2 NO debe fallar con SeekNotReady
    handler1 = FakeHandler()
    stream_torrent_file(
        handler1, qbit, "hash", 1, 0, 2 * MB - 1,
        roots=[str(tmp_path)], timeout=5, buffer_bytes=2 * MB
    )
    assert handler1.status == 206
    assert len(handler1.wfile.getvalue()) == 2 * MB

    # 2. Seek lejano (start=15 MB) en ep2 SÍ debe fallar con SeekNotReady relativo a ep2
    handler2 = FakeHandler()
    with pytest.raises(SeekNotReady) as caught:
        stream_torrent_file(
            handler2, qbit, "hash", 1, 15 * MB, 16 * MB - 1,
            roots=[str(tmp_path)], timeout=5,
        )
    assert caught.value.available == 4 * MB
    assert caught.value.position == 15 * MB


def test_mkv_downloading_serves_sequential_stream_without_ranges(tmp_path):
    movie = tmp_path / "movie.mkv"
    movie.write_bytes(b"M" * (10 * MB))
    files = [{"index": 0, "name": "movie.mkv", "size": 10 * MB}]
    # Incomplete torrent: only first 3 MB ready
    states = [2, 2, 2] + [0] * 7
    qbit = FakeQbit(files, states)

    handler = FakeHandler()
    stream_torrent_file(
        handler, qbit, "hash", 0, 0, 10 * MB - 1,
        roots=[str(tmp_path)], timeout=1, buffer_bytes=2 * MB
    )
    # Serves 200 OK with Accept-Ranges: none to prevent ffprobe/ffmpeg jumping to Cues at the end
    assert handler.status == 200
    assert handler.headers["Accept-Ranges"] == "none"
    assert handler.headers["X-Catalogo-Complete"] == "0"
    assert handler.headers["Content-Length"] == str(10 * MB)
    assert "Content-Range" not in handler.headers


def test_mkv_complete_serves_range_with_bytes_accepted(tmp_path):
    movie = tmp_path / "movie.mkv"
    movie.write_bytes(b"M" * (10 * MB))
    files = [{"index": 0, "name": "movie.mkv", "size": 10 * MB}]
    # Complete torrent: all pieces ready
    states = [2] * 10
    qbit = FakeQbit(files, states)

    handler = FakeHandler()
    handler.headers["Range"] = f"bytes=0-{10 * MB - 1}"
    stream_torrent_file(
        handler, qbit, "hash", 0, 0, 10 * MB - 1,
        roots=[str(tmp_path)], timeout=1, buffer_bytes=2 * MB
    )
    assert handler.status == 206
    assert handler.headers["Accept-Ranges"] == "bytes"
    assert handler.headers["X-Catalogo-Complete"] == "1"
    assert handler.headers["Content-Range"] == f"bytes 0-{10 * MB - 1}/{10 * MB}"


def test_tail_seek_waits_and_serves_partial_content(tmp_path):
    movie = tmp_path / "movie.mkv"
    movie.write_bytes(b"M" * (20 * MB))
    files = [{"index": 0, "name": "movie.mkv", "size": 20 * MB}]
    # Incomplete torrent: first 2 pieces ready and tail piece ready
    states = [2, 2] + [0] * 17 + [2]
    qbit = FakeQbit(files, states)

    handler = FakeHandler()
    handler.headers["Range"] = f"bytes={20 * MB - 1000}-{20 * MB - 1}"
    # Tail seek (last 1000 bytes) must NOT raise SeekNotReady
    stream_torrent_file(
        handler, qbit, "hash", 0, 20 * MB - 1000, 20 * MB - 1,
        roots=[str(tmp_path)], timeout=1, buffer_bytes=2 * MB
    )
    assert handler.status == 206
    assert handler.headers["Accept-Ranges"] == "bytes"
    assert handler.headers["Content-Range"] == f"bytes {20 * MB - 1000}-{20 * MB - 1}/{20 * MB}"
    assert len(handler.wfile.getvalue()) == 1000


def test_mkv_downloading_with_range_header_serves_206(tmp_path):
    movie = tmp_path / "movie.mkv"
    movie.write_bytes(b"M" * (10 * MB))
    files = [{"index": 0, "name": "movie.mkv", "size": 10 * MB}]
    # Incomplete torrent: only first 3 MB ready
    states = [2, 2, 2] + [0] * 7
    qbit = FakeQbit(files, states)

    handler = FakeHandler()
    handler.headers["Range"] = f"bytes=0-{10 * MB - 1}"
    stream_torrent_file(
        handler, qbit, "hash", 0, 0, 10 * MB - 1,
        roots=[str(tmp_path)], timeout=1, buffer_bytes=2 * MB
    )
    assert handler.status == 206
    assert handler.headers["Accept-Ranges"] == "bytes"
    assert handler.headers["Content-Range"] == f"bytes 0-{10 * MB - 1}/{10 * MB}"




def test_stream_records_sample_with_metric_key(tmp_path):
    from catalogo import stream_metrics

    stream_metrics.clear()
    movie = tmp_path / "movie.mkv"
    movie.write_bytes(b"M" * (2 * MB))
    files = [{"index": 0, "name": "movie.mkv", "size": 2 * MB}]
    qbit = FakeQbit(files, [2, 2], piece_size=MB)
    handler = FakeHandler()
    stream_torrent_file(
        handler, qbit, "hash", 0, 0, MB - 1,
        roots=[str(tmp_path)], timeout=1,
        metric_key="movie:tmdb:7", metric_release_id=77,
    )
    samples = stream_metrics.recent("movie:tmdb:7")
    assert len(samples) == 1
    assert samples[0]["release_id"] == 77
    assert samples[0]["bytes_sent"] == MB
    assert samples[0]["qbit_calls"] >= 1
