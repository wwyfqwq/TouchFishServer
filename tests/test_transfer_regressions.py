import base64
import errno
from io import BytesIO
from pathlib import Path
import time
from types import SimpleNamespace

from PIL import Image
import pytest

import avatar
from db.file import FileDb
import file
import oss_store
import web


PORT = 7001


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    file.init(PORT)
    Path(f"res/{PORT}/config.json").write_text("{}", encoding="utf-8")
    database = FileDb("res/7001/file/file.db", PORT)
    try:
        yield database
    finally:
        database.conn.close()


def upload_part(store, data, *, index, total, session=None, expected=None,
                validate_upload=None):
    return file.chunked_upload_file(
        PORT, 12, "report.txt", index, total, base64.b64encode(data).decode(),
        session, store, expected, validate_upload,
    )


def test_chunked_upload_keeps_original_checksum_and_replays_final_result(store):
    expected = file.sha256(b"hello world")
    started = upload_part(store, b"hello ", index=0, total=2, expected=expected)
    session = started["file_id"]
    result = upload_part(store, b"world", index=1, total=2, session=session)

    assert result == {"success": True, "file_hash": expected, "verified": True}
    assert Path(file.file_path(PORT, expected)).read_bytes() == b"hello world"
    assert upload_part(store, b"world", index=1, total=2, session=session) == result


def test_first_chunk_replay_reuses_client_session_id(store):
    session = "a" * 64
    result = {"success": True, "file_id": session}
    for _ in range(6):
        assert upload_part(store, b"first", index=0, total=2, session=session) == result
    assert store.list_chunk_parts(session) == {0: 5}


def test_expiry_cleanup_preserves_recreated_chunk_session(store, monkeypatch):
    session = "b" * 64
    upload_part(store, b"old part", index=0, total=2, session=session)

    def expire_then_retry(_max_age):
        store.delete_chunk_task(session)
        assert upload_part(store, b"new part", index=0, total=2, session=session)["success"]
        return [session]

    monkeypatch.setattr(store, "expire_stale_chunk_tasks", expire_then_retry)
    file.sweep_stale_chunk_uploads(PORT, store)
    assert Path(file._chunk_path(PORT, session, 0)).read_bytes() == b"new part"


def test_upload_can_publish_from_a_separate_temp_filesystem(store, monkeypatch):
    original_replace = file.os.replace

    def replace(source, destination):
        if Path(source).parent == Path(file.tmp_dir(PORT)):
            raise OSError(errno.EXDEV, "different filesystems")
        return original_replace(source, destination)

    monkeypatch.setattr(file.os, "replace", replace)
    hashes = file.upload_file(PORT, 12, b"uploaded file", "report.txt", store)
    assert Path(file.file_path(PORT, hashes)).read_bytes() == b"uploaded file"
    assert list(Path(file.tmp_dir(PORT)).iterdir()) == []
    assert list(Path(file.file_path(PORT, hashes)).parent.glob(".tmp_*")) == []


def test_chunked_upload_checks_quota_before_creating_ownership(store):
    hashes = file.sha256(b"new content")
    checks = []

    def reject(file_hash, size):
        assert not store.has_active_user_file(12, file_hash)
        checks.append((file_hash, size))
        return "Storage quota exceeded"

    started = upload_part(store, b"new ", index=0, total=2, expected=hashes)
    session = started["file_id"]
    result = upload_part(
        store, b"content", index=1, total=2, session=session, validate_upload=reject,
    )

    assert result == {"success": False, "error": "Storage quota exceeded"}
    assert checks == [(hashes, 11)]
    assert not store.file_exists(hashes)
    assert not Path(file.file_path(PORT, hashes)).exists()
    assert store.get_chunk_task(session) is None
    assert not list(Path(file.tmp_dir(PORT)).iterdir())


def test_small_chunks_can_exceed_twenty_parts_and_size_limit_is_cumulative(store, monkeypatch):
    monkeypatch.setattr(file, "MAX_TOTAL_SIZE", 21)
    session = None
    for index in range(20):
        result = upload_part(store, b"x", index=index, total=21, session=session)
        session = result["file_id"]

    assert upload_part(store, b"xx", index=20, total=21, session=session)["error"] == "File too large"
    result = upload_part(store, b"x", index=20, total=21, session=session)
    assert result["file_hash"] == file.sha256(b"x" * 21)


def test_oss_download_can_retry_after_a_partial_write(tmp_path, monkeypatch):
    class FakeBucket:
        fail = True

        def object_exists(self, key):
            return True

        def get_object_to_file(self, key, path):
            Path(path).write_bytes(b"partial" if self.fail else b"complete")
            if self.fail:
                raise OSError("connection closed")

    bucket = FakeBucket()
    monkeypatch.setattr(oss_store, "is_oss_enabled", lambda *_: True)
    monkeypatch.setattr(oss_store, "_get_bucket", lambda *_: bucket)
    target = str(tmp_path / "blob")

    assert not oss_store.download_from_oss(PORT, "file", "hash", target, cfg={})
    assert not list(tmp_path.iterdir())
    bucket.fail = False
    assert oss_store.download_from_oss(PORT, "file", "hash", target, cfg={})
    assert Path(target).read_bytes() == b"complete"


def test_reference_reconciliation_retires_only_old_missing_messages(store):
    hashes = file.sha256(b"blob")
    store.register_upload(12, hashes, "report.txt", 1.0, 4)
    for kind, source in (("message", "1"), ("message", "2"), ("message", "3"), ("sticker", "4")):
        assert store.add_reference(hashes, kind, source, 12)
    store.execute("UPDATE file_references SET last_referenced_at = 1 WHERE source_id <> '3'")

    store.reconcile_references(
        [(hashes, "message", 2, 12)], stale_message_reference_cutoff=time.time() - 3600,
    )

    rows = store.query("SELECT source_type, source_id FROM file_references")
    assert set(rows) == {("message", "2"), ("message", "3"), ("sticker", "4")}
    assert not store.query("SELECT hash FROM file_gc")


def test_oss_proxy_streams_without_local_temp_and_keeps_local_fallback(store, monkeypatch):
    payload = b"proxied file"
    hashes = file.sha256(payload)
    store.register_upload(12, hashes, "report.txt", 1.0, len(payload))
    stream = BytesIO(payload)

    def open_download(port, kind, requested_hash, *, metadata_only=False, byte_range=None, headers=None):
        assert (port, kind, requested_hash) == (PORT, "file", hashes)
        assert not metadata_only
        assert byte_range is None
        assert headers["Accept-Encoding"] == "identity"
        return SimpleNamespace(status=200, headers={}, content_length=len(payload),
                               read=stream.read, close=stream.close)

    monkeypatch.setattr(oss_store, "is_oss_enabled", lambda *_: True)
    monkeypatch.setattr(oss_store, "get_download_mode", lambda *_: "proxy")
    monkeypatch.setattr(oss_store, "open_download", open_download)
    app = web.main(
        PORT, 7002, None, None, None, None, None, store,
        None, None, SimpleNamespace(), None, jwt_secret=b"test", jwt_key_store=object(),
    )
    response = app.test_client().get(f"/file/get_file/{hashes}", buffered=False)
    try:
        assert response.status_code == 200
        assert response.headers.get("X-Accel-Buffering") == "no"
        assert response.data == payload
        assert not stream.closed
    finally:
        response.close()
    assert stream.closed

    # A verified local copy must be served even in redirect mode without hitting OSS.
    local = Path(file.file_path(PORT, hashes))
    local.write_bytes(payload)
    monkeypatch.setattr(oss_store, "get_download_mode", lambda *_: "redirect")
    monkeypatch.setattr(oss_store, "presigned_download_url", lambda *_, **__: "https://oss.example.com/signed")

    def unavailable(*args, **kwargs):
        raise AssertionError("local copy should avoid calling OSS")

    monkeypatch.setattr(oss_store, "open_download", unavailable)
    response = app.test_client().get(f"/file/get_file/{hashes}", buffered=True)
    assert response.status_code == 200
    assert response.data == payload
    assert local.exists()


def test_oss_proxy_supports_range_head_and_invalid_range(store, monkeypatch):
    payload = b"0123456789abcdef"
    hashes = file.sha256(payload)
    store.register_upload(12, hashes, "video.mp4", 1.0, len(payload))
    calls = []

    def open_download(port, kind, requested_hash, *, metadata_only=False, byte_range=None, headers=None):
        calls.append((metadata_only, byte_range))
        if metadata_only:
            return SimpleNamespace(
                status=200,
                headers={"ETag": '"etag1"', "Last-Modified": "Wed, 21 Oct 2015 07:28:00 GMT"},
                content_length=len(payload),
            )
        if byte_range is None:
            stream = BytesIO(payload)
            return SimpleNamespace(
                status=200,
                headers={"ETag": '"etag1"'},
                content_length=len(payload),
                read=stream.read,
                close=stream.close,
            )
        start, end = byte_range
        chunk = payload[start:end + 1]
        stream = BytesIO(chunk)
        return SimpleNamespace(
            status=206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}", "ETag": '"etag1"'},
            content_length=len(chunk),
            read=stream.read,
            close=stream.close,
        )

    monkeypatch.setattr(oss_store, "is_oss_enabled", lambda *_: True)
    monkeypatch.setattr(oss_store, "get_download_mode", lambda *_: "proxy")
    monkeypatch.setattr(oss_store, "open_download", open_download)
    app = web.main(
        PORT, 7002, None, None, None, None, None, store,
        None, None, SimpleNamespace(), None, jwt_secret=b"test", jwt_key_store=object(),
    )
    client = app.test_client()

    head_resp = client.head(f"/file/get_file/{hashes}")
    assert head_resp.status_code == 200
    assert head_resp.headers.get("X-Accel-Buffering") == "no"
    assert head_resp.headers.get("Accept-Ranges") == "bytes"
    assert head_resp.content_length == len(payload)

    range_resp = client.get(f"/file/get_file/{hashes}", headers={"Range": "bytes=4-9"})
    assert range_resp.status_code == 206
    assert range_resp.headers.get("Content-Range") == f"bytes 4-9/{len(payload)}"
    assert range_resp.headers.get("X-Accel-Buffering") == "no"
    assert range_resp.data == b"456789"

    # Multi-range, non-bytes unit, and malformed Range must be ignored (200 full body), not 416.
    for header_val in ("bytes=0-1, 4-5", "items=0-5", "invalid"):
        full_resp = client.get(f"/file/get_file/{hashes}", headers={"Range": header_val})
        assert full_resp.status_code == 200
        assert full_resp.data == payload

    bad_range = client.get(f"/file/get_file/{hashes}", headers={"Range": "bytes=999-1000"})
    assert bad_range.status_code == 416
    assert bad_range.headers.get("Content-Range") == f"bytes */{len(payload)}"
    assert calls == [
        (True, None),
        (True, None), (False, (4, 9)),
        (False, None), (False, None), (False, None),
        (True, None),
    ]


def test_oss_proxy_preserves_cache_control_on_304(store, monkeypatch):
    payload = b"cached-blob"
    hashes = file.sha256(payload)
    store.register_upload(12, hashes, "doc.txt", 1.0, len(payload))

    class NotModifiedError(Exception):
        status = 304
        headers = {"ETag": '"etag-304"', "Last-Modified": "Wed, 21 Oct 2015 07:28:00 GMT"}

    def open_download(*args, **kwargs):
        raise NotModifiedError()

    monkeypatch.setattr(oss_store, "is_oss_enabled", lambda *_: True)
    monkeypatch.setattr(oss_store, "get_download_mode", lambda *_: "proxy")
    monkeypatch.setattr(oss_store, "open_download", open_download)
    app = web.main(
        PORT, 7002, None, None, None, None, None, store,
        None, None, SimpleNamespace(), None, jwt_secret=b"test", jwt_key_store=object(),
    )
    resp = app.test_client().get(
        f"/file/get_file/{hashes}",
        headers={"If-None-Match": '"etag-304"'},
    )
    assert resp.status_code == 304
    assert resp.headers.get("ETag") == '"etag-304"'
    cache_control = resp.headers.get("Cache-Control", "")
    assert "public" in cache_control
    assert "max-age=" in cache_control


def test_oss_bucket_reuses_pool_and_respects_crc_config(monkeypatch, capsys):
    created = []

    class FakeSession:
        def __init__(self, pool_size=None):
            self.pool_size = pool_size

    class FakeBucket:
        def __init__(self, auth, endpoint, bucket_name, **kwargs):
            self.auth = auth
            self.endpoint = endpoint
            self.bucket_name = bucket_name
            self.kwargs = kwargs
            created.append(self)

    monkeypatch.setattr(oss_store, "_bucket_cache", {})
    monkeypatch.setattr(oss_store, "_slow_crc_warned", False)
    monkeypatch.setattr(oss_store, "_has_fast_crc", lambda: False)
    monkeypatch.setattr(oss_store.oss2, "Session", FakeSession)
    monkeypatch.setattr(oss_store.oss2, "Bucket", FakeBucket)

    cfg = {
        "storage_backend": "oss2",
        "oss2_authid": "ak",
        "oss2_authkey": "sk",
        "oss2_endpoint": "https://oss-cn-shanghai-internal.aliyuncs.com",
        "oss2_bucket": "demo-bucket",
    }
    first = oss_store._get_bucket(PORT, cfg)
    second = oss_store._get_bucket(PORT, cfg)
    assert first is second
    assert len(created) == 1
    assert first.kwargs["enable_crc"] is True
    assert first.kwargs["session"].pool_size == oss_store._OSS_SESSION_POOL_SIZE
    out1 = capsys.readouterr().out
    assert "crcmod" in out1

    # Explicit oss2_enable_crc=False creates a separate bucket and does not re-warn.
    disabled = oss_store._get_bucket(PORT, dict(cfg, oss2_enable_crc=False))
    assert disabled is not first
    assert disabled.kwargs["enable_crc"] is False
    assert capsys.readouterr().out == ""

    # With fast crcmod C extension available, no slow-CRC warning is emitted.
    monkeypatch.setattr(oss_store, "_bucket_cache", {})
    monkeypatch.setattr(oss_store, "_slow_crc_warned", False)
    monkeypatch.setattr(oss_store, "_has_fast_crc", lambda: True)
    fast = oss_store._get_bucket(PORT, cfg)
    assert fast.kwargs["enable_crc"] is True
    assert capsys.readouterr().out == ""


def test_oss_proxy_validates_crc_before_yielding_final_chunk(store, monkeypatch):
    chunks = [b"chunk-one-", b"chunk-two"]
    payload = b"".join(chunks)
    hashes = file.sha256(payload)
    store.register_upload(12, hashes, "crc.bin", 1.0, len(payload))

    class ChunkStream:
        def __init__(self, parts, client_crc, server_crc):
            self.parts = list(parts)
            self.client_crc = client_crc
            self.server_crc = server_crc
            self.closed = False

        def read(self, _size):
            return self.parts.pop(0) if self.parts else b""

        def close(self):
            self.closed = True

    state = {"client_crc": 111, "server_crc": 222, "stream": None}

    def open_download(port, kind, requested_hash, *, metadata_only=False, byte_range=None, headers=None):
        if metadata_only:
            return SimpleNamespace(status=200, headers={}, content_length=len(payload))
        parts = [chunks[0][:4]] if byte_range is not None else chunks
        length = len(parts[0]) if byte_range is not None else len(payload)
        stream = ChunkStream(parts, state["client_crc"], state["server_crc"])
        state["stream"] = stream
        return SimpleNamespace(
            status=206 if byte_range is not None else 200,
            headers={"Content-Range": f"bytes 0-3/{len(payload)}"} if byte_range is not None else {},
            content_length=length,
            read=stream.read,
            close=stream.close,
            client_crc=stream.client_crc,
            server_crc=stream.server_crc,
        )

    monkeypatch.setattr(oss_store, "is_oss_enabled", lambda *_: True)
    monkeypatch.setattr(oss_store, "get_download_mode", lambda *_: "proxy")
    monkeypatch.setattr(oss_store, "open_download", open_download)
    app = web.main(
        PORT, 7002, None, None, None, None, None, store,
        None, None, SimpleNamespace(), None, jwt_secret=b"test", jwt_key_store=object(),
    )
    client = app.test_client()

    # Full download with CRC mismatch must abort before yielding final chunk.
    resp = client.get(f"/file/get_file/{hashes}", buffered=False)
    received = []
    with pytest.raises(ValueError, match="OSS CRC mismatch"):
        for part in resp.response:
            received.append(part)
    resp.close()
    assert received == [chunks[0]]
    assert state["stream"].closed

    # Full download with matching CRC yields all chunks cleanly.
    state["client_crc"] = state["server_crc"] = 12345
    ok_resp = client.get(f"/file/get_file/{hashes}", buffered=True)
    assert ok_resp.status_code == 200
    assert ok_resp.data == payload

    # Partial Range download ignores full-object server_crc mismatch.
    state["client_crc"], state["server_crc"] = 111, 222
    range_resp = client.get(f"/file/get_file/{hashes}", headers={"Range": "bytes=0-3"})
    assert range_resp.status_code == 206
    assert range_resp.data == chunks[0][:4]


def test_oss_presigned_url_uses_v4_when_region_configured():
    cfg_v4 = {
        "storage_backend": "oss2",
        "oss2_authid": "test-ak",
        "oss2_authkey": "test-sk",
        "oss2_endpoint": "https://oss-cn-shanghai-internal.aliyuncs.com",
        "oss2_bucket": "demo-bucket",
        "oss2_region": "cn-shanghai",
    }
    url_v4 = oss_store.presigned_download_url(PORT, "file", "abc", "demo.txt", cfg=cfg_v4)
    assert "oss-cn-shanghai.aliyuncs.com" in url_v4
    assert "-internal" not in url_v4
    assert "x-oss-signature-version=OSS4-HMAC-SHA256" in url_v4

    cfg_v1 = dict(cfg_v4)
    cfg_v1.pop("oss2_region")
    url_v1 = oss_store.presigned_download_url(PORT, "file", "abc", "demo.txt", cfg=cfg_v1)
    assert "oss-cn-shanghai.aliyuncs.com" in url_v1
    assert "Signature=" in url_v1
    assert "OSS4-HMAC-SHA256" not in url_v1


def test_default_avatar_rejects_invalid_image_and_preserves_asset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    avatar.init(PORT)
    logo = Path(avatar.default_avatar_path(PORT, "logo"))
    previous = logo.read_bytes()

    assert not avatar.upload_default_avatar(PORT, base64.b64encode(b"not an image"), "logo")
    assert logo.read_bytes() == previous

    output = BytesIO()
    Image.new("RGB", (1, 1)).save(output, format="PNG")
    assert avatar.upload_default_avatar(PORT, base64.b64encode(output.getvalue()), "logo")
    assert logo.read_bytes() == output.getvalue()


def test_concurrent_sticker_quota_checks_and_retries(store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from db.sticker import StickerDb, StickerQuotaExceeded

    path = "res/7001/file/sticker-test.db"
    owners = [StickerDb(path, PORT) for _ in range(2)]
    together = Barrier(2)

    def upload(index):
        together.wait(timeout=5)
        payload = b"sticker" + bytes([index])
        try:
            key = file.upload_sticker(PORT, 12, payload, "tile.png", owners[index], quota=len(payload))
        except StickerQuotaExceeded:
            assert not Path(file.sticker_path(PORT, file.sha256(payload))).exists()
            return None
        return key, payload

    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(upload, range(2)))
        committed = [r for r in results if r]
        assert len(committed) == 1
        key, payload = committed[0]
        assert owners[0].get_user_sticker_used(12) == len(payload)
        assert file.upload_sticker(PORT, 12, payload, "again.png", owners[0], quota=len(payload)) == key
        assert Path(file.sticker_path(PORT, key)).read_bytes() == payload
    finally:
        for db in owners:
            db.conn.close()


def test_sticker_detection_checks_contents_and_bounds_inflation(monkeypatch):
    import gzip
    import file_types

    monkeypatch.setattr(file_types, "MAX_STICKER_DOCUMENT_BYTES", 256)
    document = b'{"v":"5","layers":[]}'
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    assert file_types.is_sticker_type(gzip.compress(document), "animation.tgs")
    assert file_types.is_sticker_type(gzip.compress(svg), "shape.svgz")
    assert file_types.is_sticker_type(svg, "tile.svg")
    assert not file_types.is_sticker_type(gzip.compress(document + b" " * 256), "animation.tgs")
    assert not file_types.is_sticker_type(b"plain text", "photo.png")
    for builder in (file.file_path, file.sticker_path, file.thumb_path):
        with pytest.raises(ValueError, match="Invalid file hash"):
            builder(PORT, "unrelated text")


def test_orphan_snapshot_skips_a_reregistered_blob(store, monkeypatch):
    digest = file.sha256(b"restored")
    store.register_upload(12, digest, "tile.png", time.time(), size=8)
    store.upsert_media_dimensions(digest, 1, 1)
    monkeypatch.setattr(store, "list_orphan_media", lambda _: [digest])
    assert file.sweep_orphan_media(PORT, store) == 0
    assert store.get_media(digest)["width"] == 1


def test_sticker_retry_publishes_bytes_after_another_writer_rolls_back(store, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from db.sticker import StickerDb

    with StickerDb("res/7001/file/two-writers.db", PORT) as stickers:
        registered = stickers.register_upload
        published = Event()
        retrying = Event()
        content = b"concurrent-publication"

        def fail_first(uid, *args, **kwargs):
            if uid == 11:
                kwargs["prepare_blob"]()
                published.set()
                assert retrying.wait(5)
                raise RuntimeError("temporary registration failure")
            return registered(uid, *args, **kwargs)

        monkeypatch.setattr(stickers, "register_upload", fail_first)

        def retry():
            assert published.wait(5)
            retrying.set()
            return file.upload_sticker(PORT, 12, content, "tile.png", stickers)

        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(file.upload_sticker, PORT, 11, content, "tile.png", stickers)
            second = workers.submit(retry)
            with pytest.raises(RuntimeError, match="registration failure"):
                first.result(timeout=10)
            key = second.result(timeout=10)
        assert Path(file.sticker_path(PORT, key)).read_bytes() == content
        assert stickers.has_active_user_sticker(12, key)
