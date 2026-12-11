import io
import json
import os
import urllib.error
from pathlib import Path

import pytest

from catalogo import (
    app_settings,
    crypt,
    debrid,
    debrid_stream,
    integrations,
    rclone_links,
)
from catalogo.config import Config
from catalogo.db import init_db
from catalogo.rclone_links import Mount

MIGRATIONS = Path(__file__).resolve().parents[1] / "catalogo" / "migrations"
TOKEN = "test-token-not-real"


def _config(tmp_path, **overrides):
    dirs = {}
    for name in ("catalogo", "library", "descargas"):
        path = tmp_path / name
        path.mkdir(parents=True, exist_ok=True)
        dirs[name] = path
    values = dict(
        db_path=tmp_path / "catalogo.db",
        legacy_db=tmp_path / "assets.db",
        library_root=dirs["library"],
        seed_root=dirs["descargas"],
        migrations_dir=MIGRATIONS,
        prowlarr_url="http://127.0.0.1:9696/api/v1",
        prowlarr_api_key=None,
        qbittorrent_url="http://127.0.0.1:1340",
        qbittorrent_user="qbittorrent",
        qbittorrent_pass=None,
        jackett_url="http://127.0.0.1:9117/api/v2.0",
        jackett_api_key=None,
        max_stream_bytes=0,
        tmdb_api_key=None,
        catalog_library=dirs["catalogo"],
    )
    values.update(overrides)
    return Config(**values)


def _encrypt(plain: bytes, password: str, salt: bytes | None = None) -> bytes:
    from nacl.secret import SecretBox

    key = crypt.derive_key(password, salt)
    nonce = os.urandom(crypt.NONCE_SIZE)
    nonce_value = int.from_bytes(nonce, "little")
    out = bytearray(crypt.MAGIC + nonce)
    for index in range(max(1, (len(plain) + crypt.BLOCK_SIZE - 1) // crypt.BLOCK_SIZE)):
        block = plain[index * crypt.BLOCK_SIZE:(index + 1) * crypt.BLOCK_SIZE]
        if not block and index > 0:
            break
        block_nonce = ((nonce_value + index) % (1 << 192)).to_bytes(
            crypt.NONCE_SIZE, "little"
        )
        out += SecretBox(key).encrypt(block, block_nonce).ciphertext
    return bytes(out)


def _fetch(blob: bytes):
    return lambda offset, length: blob[offset:offset + length]


# --- crypt ---------------------------------------------------------------


def test_sizes_roundtrip():
    for size in (0, 1, 100, crypt.BLOCK_SIZE, crypt.BLOCK_SIZE + 1, 200000):
        assert crypt.plain_size(crypt.encrypted_size(size)) == size


def test_crypt_reader_ranges():
    plain = bytes(range(256)) * 800  # 204800 bytes
    blob = _encrypt(plain, "test-pass")
    reader = crypt.CryptReader(_fetch(blob), len(plain), "test-pass")
    assert reader.read(0, 8) == plain[:8]
    assert reader.read(65530, 20) == plain[65530:65550]
    assert reader.read(0, len(plain)) == plain
    assert reader.read(len(plain) - 10, 10) == plain[-10:]
    assert reader.read(len(plain), 10) == b""


def test_crypt_reader_wrong_password():
    plain = b"x" * 1000
    blob = _encrypt(plain, "right")
    reader = crypt.CryptReader(_fetch(blob), len(plain), "wrong")
    with pytest.raises(crypt.CryptError):
        reader.read(0, 10)


def test_crypt_reader_fetches_blocks_in_one_request():
    plain = b"z" * (4 * crypt.BLOCK_SIZE)
    blob = _encrypt(plain, "pass")
    calls = []

    def fetch(offset, length):
        calls.append((offset, length))
        return blob[offset:offset + length]

    reader = crypt.CryptReader(fetch, len(plain), "pass")
    calls.clear()
    assert reader.read(0, len(plain)) == plain
    assert len(calls) == 1


def test_crypt_reader_rejects_plain():
    with pytest.raises(crypt.CryptError):
        crypt.CryptReader(_fetch(b"1a45dfa3" + b"\0" * 24), 100, "x")


def test_crypt_custom_salt():
    plain = b"y" * 1000
    salt = b"custom-salt"
    blob = _encrypt(plain, "pass", salt)
    reader = crypt.CryptReader(_fetch(blob), len(plain), "pass", salt)
    assert reader.read(0, 100) == plain[:100]


# --- rclone_links --------------------------------------------------------


def test_remote_for_path_longest_mount():
    mounts = [
        Mount("cloud:media", "/mnt/remote", "fuse.rclone"),
        Mount("cloud:other", "/mnt/remote/sub", "fuse.rclone"),
        Mount("/dev/sda1", "/mnt/disk", "ext4"),
    ]
    assert (
        rclone_links.remote_for_path("/mnt/remote/a/b.mkv", mounts)
        == "cloud:media/a/b.mkv"
    )
    assert (
        rclone_links.remote_for_path("/mnt/remote/sub/b.mkv", mounts)
        == "cloud:other/b.mkv"
    )
    assert rclone_links.remote_for_path("/mnt/disk/b.mkv", mounts) is None


def test_read_mounts_unescapes(tmp_path):
    mounts = tmp_path / "mounts"
    mounts.write_text(
        "cloud:media /mnt/mis\\040ficheros fuse.rclone rw 0 0\n",
        encoding="utf-8",
    )
    parsed = rclone_links.read_mounts(mounts)
    assert parsed[0].mountpoint == "/mnt/mis ficheros"
    assert (
        rclone_links.remote_for_path("/mnt/mis ficheros/x.mkv", parsed)
        == "cloud:media/x.mkv"
    )


def test_default_config_respects_env(tmp_path, monkeypatch):
    custom = tmp_path / "custom.conf"
    monkeypatch.setenv("RCLONE_CONFIG", str(custom))
    assert rclone_links.default_config() == custom
    monkeypatch.delenv("RCLONE_CONFIG")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert (
        rclone_links.default_config()
        == tmp_path / "xdg" / "rclone" / "rclone.conf"
    )


def test_discover_config_parses_rclone_output(tmp_path, monkeypatch):
    conf = tmp_path / "rclone.conf"
    conf.write_text("[remoto]\ntype = crypt\n", encoding="utf-8")

    class Proc:
        stdout = f"Configuration file is stored at:\n{conf}\n"
        stderr = ""

    monkeypatch.setattr(
        rclone_links.subprocess, "run", lambda *a, **k: Proc()
    )
    monkeypatch.setattr(rclone_links, "_DISCOVER_TRIED", False)
    monkeypatch.setattr(rclone_links, "_DISCOVERED", None)
    assert rclone_links.discover_config() == conf
    assert rclone_links.discover_config() == conf


def test_config_path_prefers_explicit_setting(tmp_path):
    explicit = tmp_path / "explicit.conf"
    config = _config(tmp_path, rclone_config=explicit)
    assert rclone_links.config_path(config) == explicit


def test_applicable_requires_enabled(tmp_path):
    path = "/mnt/remote/x.mkv"
    disabled = _config(tmp_path, real_debrid_enabled=False, real_debrid_api_key=TOKEN)
    assert debrid_stream.applicable(disabled, path) is False
    no_key = _config(tmp_path, real_debrid_enabled=True, real_debrid_api_key=None)
    assert debrid_stream.applicable(no_key, path) is False


def test_applicable_uses_mount(tmp_path, monkeypatch):
    monkeypatch.setattr(
        rclone_links, "remote_for_path", lambda path: "cloud:media/x.mkv"
    )
    config = _config(tmp_path, real_debrid_enabled=True, real_debrid_api_key=TOKEN)
    assert debrid_stream.applicable(config, "/mnt/remote/x.mkv") is True
    monkeypatch.setattr(rclone_links, "remote_for_path", lambda path: None)
    assert debrid_stream.applicable(config, "/mnt/disk/x.mkv") is False


def test_hide_local_path(tmp_path, monkeypatch):
    def fake_remote(path):
        if str(path).startswith("/mnt/remote"):
            return "cloud:media/x.mkv"
        return None

    monkeypatch.setattr(rclone_links, "remote_for_path", fake_remote)
    config = _config(tmp_path, real_debrid_enabled=True, real_debrid_api_key=TOKEN)
    info = {"local_path": "/mnt/remote/x.mkv", "source_kind": "library"}
    debrid_stream.hide_local_path(config, info)
    assert "local_path" not in info and "source_kind" not in info

    info = {"local_path": "/mnt/disk/x.mkv"}
    debrid_stream.hide_local_path(config, info)
    assert info["local_path"] == "/mnt/disk/x.mkv"


# --- flujo de reproducción ----------------------------------------------


class _Handler:
    def __init__(self, range_header=None):
        self.headers = {"Range": range_header} if range_header else {}
        self.wfile = io.BytesIO()
        self.status = None
        self.sent = []

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.sent.append((name, value))

    def end_headers(self):
        pass


def _fake_remote(blob):
    class FakeRemote:
        def __init__(self, url):
            self.url = url
            self.size = len(blob)
            self.etag = f'"rd-{len(blob):x}"'

        def fetch(self, offset, length):
            return blob[offset:offset + length]

    return FakeRemote


def _prepare_debrid(tmp_path, monkeypatch, blob):
    config = _config(tmp_path, real_debrid_enabled=True, real_debrid_api_key=TOKEN)
    monkeypatch.setattr(
        rclone_links, "remote_for_path", lambda path: "cloud:media/x.mkv"
    )
    monkeypatch.setattr(
        rclone_links,
        "public_link",
        lambda remote_path, cfg, **kw: "https://1fichier.invalid/x",
    )
    monkeypatch.setattr(
        debrid,
        "unrestrict",
        lambda cfg, link, **kw: {"download": "https://rd.invalid/x"},
    )
    monkeypatch.setattr(
        rclone_links,
        "crypt_key",
        lambda remote, cfg: rclone_links.CryptKey("test-pass", None),
    )
    monkeypatch.setattr(debrid_stream, "RemoteFile", _fake_remote(blob))
    return config


def _resolution(path, size):
    return type(
        "R",
        (),
        {"key": "movie:1", "path": path, "size": size, "release_id": None},
    )()


def test_try_serve_encrypted_range(tmp_path, monkeypatch):
    plain = bytes(range(256)) * 600  # 153600 bytes
    blob = _encrypt(plain, "test-pass")
    config = _prepare_debrid(tmp_path, monkeypatch, blob)
    resolution = _resolution("/mnt/remote/x.mkv", len(plain))
    handler = _Handler("bytes=65530-65600")
    assert debrid_stream.try_serve(handler, config, resolution) is True
    assert handler.status == 206
    assert handler.wfile.getvalue() == plain[65530:65601]


def test_try_serve_plain_file(tmp_path, monkeypatch):
    blob = b"\x1a\x45\xdf\xa3" + b"plain" * 1000
    config = _prepare_debrid(tmp_path, monkeypatch, blob)
    resolution = _resolution("/mnt/remote/x.mkv", len(blob))
    handler = _Handler("bytes=10-19")
    assert debrid_stream.try_serve(handler, config, resolution) is True
    assert handler.wfile.getvalue() == blob[10:20]


def test_try_serve_falls_back_when_disabled(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(
        rclone_links,
        "public_link",
        lambda *a, **kw: called.append(True),
    )
    config = _config(tmp_path, real_debrid_enabled=False, real_debrid_api_key=TOKEN)
    resolution = _resolution("/mnt/remote/x.mkv", 100)
    assert debrid_stream.try_serve(_Handler(), config, resolution) is False
    assert called == []


def test_try_serve_falls_back_on_rclone_error(tmp_path, monkeypatch):
    config = _prepare_debrid(tmp_path, monkeypatch, b"x" * 100)

    def fail(*args, **kwargs):
        raise rclone_links.RcloneError("rclone link falló")

    monkeypatch.setattr(rclone_links, "public_link", fail)
    resolution = _resolution("/mnt/remote/x.mkv", 100)
    assert debrid_stream.try_serve(_Handler(), config, resolution) is False


def test_crypt_reader_uses_prefetched_header():
    plain = b"abc" * 100
    blob = _encrypt(plain, "pass")
    calls = []

    def fetch(offset, length):
        calls.append((offset, length))
        return blob[offset:offset + length]

    reader = crypt.CryptReader(
        fetch, len(plain), "pass", header=blob[:crypt.HEADER_SIZE]
    )
    assert calls == []
    assert reader.read(0, 12) == plain[:12]


def test_remote_file_probes_size_and_header_in_single_range(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append((request.get_method(), request.get_header("Range")))
        return _Response(
            b"RCLONE\x00\x00" + b"\x01" * 24,
            status=206,
            headers={"Content-Range": "bytes 0-31/2048"},
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    remote = debrid_stream.RemoteFile("https://rd.invalid/file")
    assert remote.size == 2048
    assert remote.initial_bytes == b"RCLONE\x00\x00" + b"\x01" * 24
    assert calls == [("GET", "bytes=0-31")]


def test_rclone_public_link_single_flight(tmp_path, monkeypatch):
    import threading
    import time

    rclone_links.clear_caches()
    conf = tmp_path / "rclone.conf"
    conf.write_text("[1crypt]\ntype = crypt\n", encoding="utf-8")
    config = _config(tmp_path, rclone_config=conf)
    calls = 0
    lock = threading.Lock()

    class Proc:
        returncode = 0
        stdout = "https://1fichier.invalid/single\n"
        stderr = ""

    def fake_run(*args, **kwargs):
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.05)
        return Proc()

    monkeypatch.setattr(rclone_links.subprocess, "run", fake_run)
    results = []
    threads = [
        threading.Thread(
            target=lambda: results.append(
                rclone_links.public_link("1crypt:arr/a.mkv", config)
            )
        )
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert calls == 1
    assert results == ["https://1fichier.invalid/single"] * 4
    rclone_links.clear_caches()


def test_try_serve_does_not_retry_rclone_timeout(tmp_path, monkeypatch):
    debrid_stream.clear_caches()
    config = _prepare_debrid(tmp_path, monkeypatch, b"x" * 100)
    calls = 0

    def timeout_link(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise rclone_links.RcloneError("rclone no respondió a tiempo", timed_out=True)

    monkeypatch.setattr(rclone_links, "public_link", timeout_link)
    resolution = _resolution("/mnt/remote/timeout.mkv", 100)
    assert debrid_stream.try_serve(_Handler(), config, resolution) is False
    assert calls == 1


def test_try_serve_pre_header_read_is_bounded_to_first_chunk(tmp_path, monkeypatch):
    debrid_stream.clear_caches()
    plain = b"a" * (200 * 1024)
    blob = _encrypt(plain, "test-pass")
    config = _prepare_debrid(tmp_path, monkeypatch, blob)
    fetch_lengths = []

    class TrackingHandler(_Handler):
        def send_response(self, status):
            # Al enviar la cabecera solo se debe haber leído FIRST_CHUNK.
            self.lengths_before_headers = list(fetch_lengths)
            super().send_response(status)

    def tracking_remote(url):
        inner = _fake_remote(blob)(url)
        orig_fetch = inner.fetch

        def tracked_fetch(offset, length):
            fetch_lengths.append(length)
            return orig_fetch(offset, length)

        inner.fetch = tracked_fetch
        return inner

    monkeypatch.setattr(debrid_stream, "RemoteFile", tracking_remote)
    resolution = _resolution("/mnt/remote/bounded.mkv", len(plain))
    handler = TrackingHandler()
    assert debrid_stream.try_serve(handler, config, resolution) is True
    assert handler.wfile.getvalue() == plain
    # Antes de send_response: cabecera mágica + header crypt + un solo bloque FIRST_CHUNK.
    assert max(handler.lengths_before_headers) <= crypt.BLOCK_SIZE + crypt.MAC_SIZE
    debrid_stream.clear_caches()


# --- Real-Debrid ---------------------------------------------------------


class _Response(io.BytesIO):
    def __init__(self, payload: bytes, status: int = 200, headers=None):
        super().__init__(payload)
        self.status = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_unrestrict_ok(tmp_path, monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        seen["body"] = request.data
        return _Response(
            json.dumps(
                {
                    "download": "https://example.invalid/file",
                    "filesize": 1234,
                    "filename": "x.mkv",
                    "host": "1fichier.com",
                }
            ).encode()
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    config = _config(tmp_path, real_debrid_enabled=True, real_debrid_api_key=TOKEN)
    result = debrid.unrestrict(config, "https://1fichier.com/?abc")
    assert result["download"] == "https://example.invalid/file"
    assert result["filesize"] == 1234
    assert seen["auth"] == f"Bearer {TOKEN}"
    assert b"link=https" in seen["body"]


def test_unrestrict_error_code(tmp_path, monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url,
            403,
            "Forbidden",
            {},
            io.BytesIO(json.dumps({"error": "x", "error_code": 24}).encode()),
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    config = _config(tmp_path, real_debrid_enabled=True, real_debrid_api_key=TOKEN)
    with pytest.raises(debrid.DebridError) as exc:
        debrid.unrestrict(config, "https://1fichier.com/?abc")
    assert exc.value.code == 24
    assert "no está disponible" in str(exc.value)


def test_unrestrict_without_key(tmp_path):
    config = _config(tmp_path, real_debrid_enabled=True, real_debrid_api_key=None)
    with pytest.raises(debrid.DebridError):
        debrid.unrestrict(config, "https://1fichier.com/?abc")


def test_check_reports_no_identity(tmp_path, monkeypatch):
    def fake_urlopen(request, timeout=None):
        return _Response(
            json.dumps(
                {
                    "username": "someone",
                    "email": "someone@example.invalid",
                    "premium": 1,
                    "expiration": "2026-12-31T00:00:00.000Z",
                    "points": 10,
                }
            ).encode()
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    config = _config(tmp_path, real_debrid_enabled=True, real_debrid_api_key=TOKEN)
    info = debrid.check(config)
    assert info == {
        "premium": True,
        "expiration": "2026-12-31",
        "points": 10,
    }
    assert "someone" not in json.dumps(info)


# --- integración ---------------------------------------------------------


def test_integration_test_real_debrid_ok(tmp_path, monkeypatch):
    monkeypatch.setattr(
        debrid,
        "check",
        lambda config, timeout=0: {
            "premium": True,
            "expiration": "2026-12-31",
            "points": 0,
        },
    )
    config = _config(tmp_path, real_debrid_api_key=TOKEN)
    result = integrations.test_integration("real_debrid", config)
    assert result["ok"] is True
    assert "premium" in result["detail"]
    assert TOKEN not in json.dumps(result)


def test_integration_test_real_debrid_without_key(tmp_path):
    config = _config(tmp_path, real_debrid_api_key=None)
    result = integrations.test_integration("real_debrid", config)
    assert result["ok"] is False
    assert result["kind"] == "auth"


def test_integration_test_real_debrid_error(tmp_path, monkeypatch):
    def boom(config, timeout=0):
        raise debrid.DebridError("La API key no es válida.", code=401, kind="auth")

    monkeypatch.setattr(debrid, "check", boom)
    config = _config(tmp_path, real_debrid_api_key=TOKEN)
    result = integrations.test_integration("real_debrid", config)
    assert result["ok"] is False
    assert result["kind"] == "auth"
    assert TOKEN not in json.dumps(result)


# --- ajustes -------------------------------------------------------------


def test_serialize_never_exposes_real_debrid_token(tmp_path):
    db = tmp_path / "catalogo.db"
    init_db(db, MIGRATIONS)
    config = _config(
        tmp_path, db_path=db, real_debrid_api_key=TOKEN, real_debrid_enabled=True
    )
    payload = app_settings.serialize(config)
    item = next(
        entry
        for entry in payload["settings"]
        if entry["key"] == "real_debrid_api_key"
    )
    assert item["configured"] is True
    assert item["value"] == ""
    assert TOKEN not in json.dumps(payload)


def test_remote_file_fetch_retries_transient_error(monkeypatch):
    calls = 0

    def fake_urlopen(request, timeout=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _Response(b"ok", status=200, headers={"Content-Length": "2"})
        if calls == 2:
            raise urllib.error.URLError("transient reset")
        return _Response(
            b"payload",
            status=206,
            headers={"Content-Range": "bytes 0-6/7"},
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(debrid_stream.time, "sleep", lambda _s: None)
    remote = debrid_stream.RemoteFile("https://example.invalid/video.mkv")
    assert remote.fetch(0, 7) == b"payload"
    assert calls == 3


def test_debrid_prewarm_populates_source_cache(tmp_path, monkeypatch):
    debrid_stream.clear_caches()
    blob = b"hello-debrid-prewarm"
    remote_path = str(tmp_path / "remote" / "movie.mkv")
    Path(remote_path).parent.mkdir(parents=True, exist_ok=True)
    Path(remote_path).write_bytes(blob)

    monkeypatch.setattr(
        rclone_links,
        "remote_for_path",
        lambda p: "1fichier:Peliculas/movie.mkv" if str(p) == remote_path else None,
    )
    opened = 0

    def fake_open(cfg, rem, reported_size):
        nonlocal opened
        opened += 1
        rf = object.__new__(debrid_stream.RemoteFile)
        rf.url = "https://example.invalid/direct"
        rf.timeout = 5.0
        rf.initial_bytes = blob
        rf.size = len(blob)
        rf.etag = '"rd-prewarm"'
        rf.fetch = lambda off, ln: blob[off:off + ln]
        return debrid_stream.Source(
            remote=rf, size=len(blob), enc_size=len(blob), encrypted=False
        )

    monkeypatch.setattr(debrid_stream, "_open_source", fake_open)
    config = _config(tmp_path, real_debrid_enabled=True, real_debrid_api_key=TOKEN)
    assert debrid_stream.prewarm(config, remote_path, size=len(blob)) is True

    import time as _t
    deadline = _t.monotonic() + 2.0
    key = debrid_stream._source_key(config, "1fichier:Peliculas/movie.mkv", len(blob))
    while _t.monotonic() < deadline and debrid_stream._cached_source(key) is None:
        _t.sleep(0.01)

    assert opened == 1
    assert debrid_stream._cached_source(key) is not None
    assert debrid_stream.prewarm(config, remote_path, size=len(blob)) is False
    debrid_stream.clear_caches()


def _urlopen_for_blob(blob: bytes, requests_log: list):
    def fake_urlopen(request, timeout=None):
        rng = request.get_header("Range")
        requests_log.append((request.get_method(), rng))
        if rng and rng.startswith("bytes="):
            spec = rng[6:]
            start_s, _, end_s = spec.partition("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(blob) - 1
            end = min(end, len(blob) - 1)
            chunk = blob[start:end + 1]
            return _Response(
                chunk,
                status=206,
                headers={"Content-Range": f"bytes {start}-{end}/{len(blob)}"},
            )
        return _Response(blob, status=200, headers={"Content-Length": str(len(blob))})

    return fake_urlopen


def test_try_serve_streams_encrypted_in_single_http_request(tmp_path, monkeypatch):
    debrid_stream.clear_caches()
    plain = bytes(i % 251 for i in range(400 * 1024))  # 400 KiB -> 7 bloques crypt
    blob = _encrypt(plain, "test-pass")
    requests_log = []

    real_remote = debrid_stream.RemoteFile
    config = _prepare_debrid(tmp_path, monkeypatch, blob)
    monkeypatch.setattr(debrid_stream, "RemoteFile", real_remote)
    monkeypatch.setattr("urllib.request.urlopen", _urlopen_for_blob(blob, requests_log))

    resolution = _resolution("/mnt/remote/stream.mkv", len(plain))
    handler = _Handler("bytes=1000-399999")
    assert debrid_stream.try_serve(handler, config, resolution) is True
    assert handler.status == 206
    assert handler.wfile.getvalue() == plain[1000:400000]
    # 1 petición para _probe (0-31) + 1 única petición continua para todo el rango.
    assert len(requests_log) == 2
    assert requests_log[0] == ("GET", "bytes=0-31")
    debrid_stream.clear_caches()


def test_try_serve_streams_plain_and_recovers_mid_stream_drop(tmp_path, monkeypatch):
    debrid_stream.clear_caches()
    blob = b"\x1a\x45\xdf\xa3" + bytes(i % 253 for i in range(300 * 1024))
    requests_log = []
    stream_calls = 0

    class TruncatingResponse(_Response):
        pass

    def fake_urlopen(request, timeout=None):
        nonlocal stream_calls
        rng = request.get_header("Range")
        requests_log.append(rng)
        assert rng and rng.startswith("bytes=")
        start_s, _, end_s = rng[6:].partition("-")
        start = int(start_s)
        end = min(int(end_s), len(blob) - 1)
        if start == 0 and end == 31:
            return _Response(
                blob[:32],
                status=206,
                headers={"Content-Range": f"bytes 0-31/{len(blob)}"},
            )
        stream_calls += 1
        if stream_calls == 1:
            # Corta tras 100 KiB para verificar reconexión transparente tras cabeceras.
            cut = min(end + 1, start + 100 * 1024)
            return TruncatingResponse(
                blob[start:cut],
                status=206,
                headers={"Content-Range": f"bytes {start}-{end}/{len(blob)}"},
            )
        return _Response(
            blob[start:end + 1],
            status=206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(blob)}"},
        )

    real_remote = debrid_stream.RemoteFile
    config = _prepare_debrid(tmp_path, monkeypatch, blob)
    monkeypatch.setattr(debrid_stream, "RemoteFile", real_remote)
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(debrid_stream.time, "sleep", lambda _s: None)

    resolution = _resolution("/mnt/remote/plain-drop.mkv", len(blob))
    handler = _Handler("bytes=0-")
    assert debrid_stream.try_serve(handler, config, resolution) is True
    assert handler.wfile.getvalue() == blob
    assert stream_calls == 2
    debrid_stream.clear_caches()
