"""T-SS1: screenshot upload, image validation and content-addressed storage.

No database: the real app is used with `get_settings` overridden, and every
test stores into its own `tmp_path` directory (never the configured one).
"""

import asyncio
import hashlib
import os
import threading
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError as PydanticValidationError

from backend.api.v1 import screenshots as screenshots_api
from backend.core.config import (
    MAX_SCREENSHOT_PIXELS_CEILING,
    PROJECT_ROOT,
    Settings,
    get_settings,
)
from backend.main import app
from backend.screenshots import storage as storage_module
from backend.screenshots.multipart import (
    MULTIPART_OVERHEAD,
    InvalidUploadError,
    ScreenshotTooLargeError,
    read_file_field,
)
from backend.screenshots.storage import ScreenshotStore, open_store
from backend.screenshots.validation import (
    InvalidImageError,
    UnsupportedImageTypeError,
    validate_image,
)

TOKEN = "test-token-not-a-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
URL = "/api/v1/screenshots"


# --- helpers -----------------------------------------------------------------------------

def make_image(fmt: str, size=(64, 48), **save) -> bytes:
    image = Image.new("RGB", size)
    # Some structure so encoders produce non-trivial data.
    image.putdata([((x * 7) % 256, (y * 5) % 256, (x * y) % 256)
                   for y in range(size[1]) for x in range(size[0])])
    buffer = BytesIO()
    image.save(buffer, format=fmt, **save)
    return buffer.getvalue()


PNG_BYTES = make_image("PNG")
JPEG_BYTES = make_image("JPEG", quality=90)
WEBP_BYTES = make_image("WEBP", quality=80)


def settings(storage_dir, *, max_bytes=1024 * 1024, max_pixels=1_000_000, token=TOKEN):
    return SimpleNamespace(SERVICE_TOKEN=token, SCREENSHOT_STORAGE_DIR=str(storage_dir),
                           SCREENSHOT_MAX_BYTES=max_bytes, SCREENSHOT_MAX_PIXELS=max_pixels)


@pytest.fixture
def storage_dir(tmp_path):
    path = tmp_path / "screenshots"
    path.mkdir()
    return path


@pytest.fixture
def make_client():
    def build(config):
        app.dependency_overrides[get_settings] = lambda: config
        return TestClient(app)
    yield build
    app.dependency_overrides.clear()


@pytest.fixture
def client(make_client, storage_dir):
    return make_client(settings(storage_dir))


def upload(client, data: bytes, *, filename="chart.png", content_type="image/png",
           headers=AUTH):
    return client.post(URL, files={"file": (filename, data, content_type)}, headers=headers)


def stored_files(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


def error(response):
    return response.json()["error"]


# --- 1-3: accepted formats ---------------------------------------------------------------

@pytest.mark.parametrize("data, media_type, ext", [
    (PNG_BYTES, "image/png", "png"),
    (JPEG_BYTES, "image/jpeg", "jpg"),
    (WEBP_BYTES, "image/webp", "webp"),
])
def test_valid_image_is_stored(client, storage_dir, data, media_type, ext):
    response = upload(client, data)
    assert response.status_code == 201, response.text
    digest = hashlib.sha256(data).hexdigest()
    assert response.json() == {"screenshot_id": digest, "media_type": media_type, "width": 64,
                               "height": 48, "size_bytes": len(data), "created": True}
    assert response.headers["Location"] == f"{URL}/{digest}"
    assert stored_files(storage_dir) == [f"{digest}.{ext}"]
    assert (storage_dir / f"{digest}.{ext}").read_bytes() == data


def test_format_comes_from_bytes_not_filename_or_content_type(client):
    response = upload(client, JPEG_BYTES, filename="chart.png", content_type="image/png")
    assert response.status_code == 201 and response.json()["media_type"] == "image/jpeg"


# --- 4: renamed non-images and other formats ---------------------------------------------

@pytest.mark.parametrize("data", [
    b"just some text pretending to be a png\n",
    b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>',
    make_image("GIF"),
    make_image("TIFF"),
    make_image("BMP"),
    b"%PDF-1.7\n",
])
def test_non_accepted_content_is_rejected_with_415(client, storage_dir, data):
    response = upload(client, data, filename="chart.png", content_type="image/png")
    assert response.status_code == 415
    assert error(response)["code"] == "unsupported_media_type"
    assert stored_files(storage_dir) == []


def test_empty_file_is_invalid_image(client, storage_dir):
    response = upload(client, b"")
    assert response.status_code == 422 and error(response)["code"] == "invalid_image"
    assert stored_files(storage_dir) == []


# --- 5: truncated / malformed ------------------------------------------------------------

@pytest.mark.parametrize("data", [
    PNG_BYTES[: len(PNG_BYTES) // 2],
    JPEG_BYTES[: len(JPEG_BYTES) // 2],
    WEBP_BYTES[: len(WEBP_BYTES) // 2],
    PNG_BYTES[:8],  # signature only
    PNG_BYTES[:40] + b"\x00" * 40 + PNG_BYTES[80:],  # corrupted chunk (CRC mismatch)
    # Only the IDAT CRC is wrong (pixel data intact): found by verify(), not load().
    PNG_BYTES[:-16] + bytes(b ^ 0xFF for b in PNG_BYTES[-16:-12]) + PNG_BYTES[-12:],
])
def test_truncated_or_malformed_image_is_rejected(client, storage_dir, data):
    response = upload(client, data)
    assert response.status_code == 422, response.text
    assert error(response)["code"] == "invalid_image"
    assert stored_files(storage_dir) == []


# --- 6: byte limit -----------------------------------------------------------------------

def test_oversized_upload_returns_413(make_client, storage_dir):
    client = make_client(settings(storage_dir, max_bytes=len(PNG_BYTES) - 1))
    response = upload(client, PNG_BYTES)
    assert response.status_code == 413
    assert error(response)["code"] == "screenshot_too_large"
    assert stored_files(storage_dir) == []


def test_upload_at_exact_byte_limit_is_accepted(make_client, storage_dir):
    client = make_client(settings(storage_dir, max_bytes=len(PNG_BYTES)))
    assert upload(client, PNG_BYTES).status_code == 201


def _multipart(data: bytes, boundary="BOUNDARYxyz", name="file", extra=b"") -> bytes:
    return (extra + f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; "
            f"filename=\"c.png\"\r\nContent-Type: image/png\r\n\r\n".encode()
            + data + f"\r\n--{boundary}--\r\n".encode())


def _headers(body: bytes | None = None, boundary="BOUNDARYxyz"):
    headers = {"content-type": f"multipart/form-data; boundary={boundary}"}
    if body is not None:
        headers["content-length"] = str(len(body))
    return headers


class CountingStream:
    """Async body stream that records how many chunks were consumed."""

    def __init__(self, body: bytes, chunk=1024):
        self.chunks = [body[i:i + chunk] for i in range(0, len(body), chunk)]
        self.consumed = 0

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for chunk in self.chunks:
            self.consumed += 1
            yield chunk


def test_declared_content_length_over_limit_is_rejected_before_reading():
    stream = CountingStream(b"x" * 10)
    headers = _headers()
    headers["content-length"] = str(1000 + MULTIPART_OVERHEAD + 1)
    with pytest.raises(ScreenshotTooLargeError):
        asyncio.run(read_file_field(headers, stream, max_bytes=1000))
    assert stream.consumed == 0


def test_byte_limit_is_enforced_while_streaming_without_content_length():
    body = _multipart(b"\x89PNG" + b"a" * 200_000)
    stream = CountingStream(body)
    with pytest.raises(ScreenshotTooLargeError):
        asyncio.run(read_file_field(_headers(), stream, max_bytes=10_000))
    # Stopped shortly after the limit, far before the end of the body.
    assert stream.consumed < 20 < len(stream.chunks)


def test_body_limit_applies_to_discarded_fields_too():
    padding = (b"--BOUNDARYxyz\r\nContent-Disposition: form-data; name=\"other\"\r\n\r\n"
               + b"p" * (MULTIPART_OVERHEAD + 2000) + b"\r\n")
    stream = CountingStream(_multipart(b"small", extra=padding))
    with pytest.raises(ScreenshotTooLargeError):
        asyncio.run(read_file_field(_headers(), stream, max_bytes=1000))
    assert stream.consumed < len(stream.chunks)


def test_reader_returns_exact_file_bytes():
    data = bytes(range(256)) * 10 + b"\r\n--BOUNDARYxy"  # boundary-like bytes inside data
    body = _multipart(data)
    assert asyncio.run(read_file_field(_headers(body), CountingStream(body, 7),
                                       max_bytes=len(data))) == data


@pytest.mark.parametrize("body, message", [
    (_multipart(b"abc", name="image"), "required"),
    (_multipart(b"abc")[:-10], "incomplete"),
    (_multipart(b"a")[:-4] + _multipart(b"b")[len("--BOUNDARYxyz"):], "Exactly one"),
])
def test_malformed_multipart_is_invalid_request(body, message):
    with pytest.raises(InvalidUploadError, match=message):
        asyncio.run(read_file_field(_headers(body), CountingStream(body), max_bytes=10_000))


def test_non_multipart_request_is_415(client, storage_dir):
    response = client.post(URL, content=PNG_BYTES, headers={**AUTH, "Content-Type": "image/png"})
    assert response.status_code == 415
    assert error(response)["code"] == "unsupported_media_type"


def test_missing_file_field_is_422_invalid_request(client):
    response = client.post(URL, files={"image": ("c.png", PNG_BYTES, "image/png")}, headers=AUTH)
    assert response.status_code == 422 and error(response)["code"] == "invalid_request"


# --- 7: pixel limit / decompression bomb -------------------------------------------------

def test_excessive_pixel_count_returns_422(make_client, storage_dir):
    client = make_client(settings(storage_dir, max_pixels=64 * 48 - 1))
    response = upload(client, PNG_BYTES)
    assert response.status_code == 422
    assert error(response)["code"] == "invalid_image"
    assert error(response)["details"] == [{"field": "file", "reason": "pixel_limit_exceeded"}]
    assert stored_files(storage_dir) == []


def test_pixel_limit_is_checked_before_decoding(monkeypatch):
    big = make_image("PNG", size=(400, 300))
    def no_decode(self):
        raise AssertionError("pixel data decoded despite exceeding the limit")
    monkeypatch.setattr(Image.Image, "load", no_decode)
    monkeypatch.setattr("PIL.ImageFile.ImageFile.load", no_decode)
    with pytest.raises(InvalidImageError, match="pixel limit"):
        validate_image(big, max_pixels=1000)


def test_pillow_bomb_threshold_caps_configured_limit(monkeypatch):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(InvalidImageError, match="pixel limit"):
        validate_image(PNG_BYTES, max_pixels=10_000_000)


def test_animated_image_is_rejected():
    frames = [Image.new("RGB", (8, 8), c) for c in ("red", "blue")]
    buffer = BytesIO()
    frames[0].save(buffer, format="PNG", save_all=True, append_images=frames[1:])
    with pytest.raises(InvalidImageError, match="Animated"):
        validate_image(buffer.getvalue(), max_pixels=1000)


def test_pixel_ceiling_matches_pillow_default():
    assert MAX_SCREENSHOT_PIXELS_CEILING == Image.MAX_IMAGE_PIXELS


def test_validate_image_maps_errors():
    with pytest.raises(UnsupportedImageTypeError):
        validate_image(b"GIF89a....", max_pixels=1000)
    with pytest.raises(InvalidImageError):
        validate_image(JPEG_BYTES[:100], max_pixels=10_000)


# --- 8: idempotent re-upload -------------------------------------------------------------

def test_identical_upload_returns_200_created_false(client, storage_dir):
    first = upload(client, PNG_BYTES)
    second = upload(client, PNG_BYTES, filename="other-name.jpg", content_type="image/jpeg")
    assert first.status_code == 201 and second.status_code == 200
    assert second.json() == {**first.json(), "created": False}
    assert "Location" not in second.headers
    assert len(stored_files(storage_dir)) == 1


# --- 9-10: authentication ----------------------------------------------------------------

@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"},
                                     {"Authorization": f"Basic {TOKEN}"}])
def test_missing_or_invalid_token_returns_401(client, storage_dir, headers):
    for response in (upload(client, PNG_BYTES, headers=headers),
                     client.get(f"{URL}/{'a' * 64}", headers=headers)):
        assert response.status_code == 401
        assert error(response)["code"] == "unauthorized"
    assert stored_files(storage_dir) == []


def test_unconfigured_service_token_returns_503(make_client, storage_dir):
    client = make_client(settings(storage_dir, token=""))
    response = upload(client, PNG_BYTES)
    assert response.status_code == 503
    assert error(response)["code"] == "service_auth_not_configured"


# --- 11: storage fails closed ------------------------------------------------------------

def _storage_cases(tmp_path):
    a_file = tmp_path / "not-a-dir"
    a_file.write_text("x")
    # A stand-in repository under tmp_path, so a regression can never write into the real one.
    (tmp_path / "fake-repo" / "data").mkdir(parents=True)
    return {
        "empty": "",
        "blank": "   ",
        "relative": "relative/screenshots",
        "missing": str(tmp_path / "does-not-exist"),
        "file": str(a_file),
        "inside-repo": str(tmp_path / "fake-repo" / "data"),
        "repo-root": str(tmp_path / "fake-repo"),
    }


@pytest.mark.parametrize("configured", [str(PROJECT_ROOT), str(PROJECT_ROOT / "tests")])
def test_real_repository_is_refused(configured):
    with pytest.raises(storage_module.ScreenshotStorageUnavailableError, match="outside"):
        open_store(configured)


@pytest.mark.parametrize("case", ["empty", "blank", "relative", "missing", "file",
                                  "inside-repo", "repo-root"])
def test_unusable_storage_fails_closed_with_503(make_client, tmp_path, monkeypatch, case):
    configured = _storage_cases(tmp_path)[case]
    fake_repo = tmp_path / "fake-repo"
    monkeypatch.setattr(screenshots_api, "open_store",
                        lambda value: open_store(value, project_root=fake_repo))
    client = make_client(settings(configured))
    for response in (upload(client, PNG_BYTES), client.get(f"{URL}/{'a' * 64}", headers=AUTH)):
        assert response.status_code == 503
        assert error(response)["code"] == "screenshot_storage_unavailable"
        if configured.strip():
            assert configured not in response.text  # no paths in responses
    assert not (tmp_path / "does-not-exist").exists()  # never created
    assert list((tmp_path / "fake-repo" / "data").iterdir()) == []  # nothing written


def test_symlink_into_repository_is_rejected(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(PROJECT_ROOT / "tests", target_is_directory=True)
    with pytest.raises(storage_module.ScreenshotStorageUnavailableError, match="outside"):
        open_store(str(link))


def test_repository_comparison_ignores_case(tmp_path):
    (tmp_path / "Repo" / "data").mkdir(parents=True)
    with pytest.raises(storage_module.ScreenshotStorageUnavailableError, match="outside"):
        open_store(str(tmp_path / "Repo" / "data"), project_root=tmp_path / "REPO")


def test_storage_is_checked_before_body_is_read(make_client, tmp_path, monkeypatch):
    async def must_not_read(*args, **kwargs):
        raise AssertionError("body read although storage is unavailable")
    monkeypatch.setattr(screenshots_api, "read_file_field", must_not_read)
    client = make_client(settings(""))
    assert upload(client, PNG_BYTES).status_code == 503


def test_unwritable_storage_returns_503(client, storage_dir, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(storage_module.os, "fsync", fail)
    response = upload(client, PNG_BYTES)
    assert response.status_code == 503
    assert error(response)["code"] == "screenshot_storage_unavailable"
    assert str(storage_dir) not in response.text
    assert stored_files(storage_dir) == []  # temp file removed, nothing published


# --- 12-13: screenshot ids ---------------------------------------------------------------

BAD_IDS = [
    "a" * 63, "a" * 65, "A" * 64, "g" * 64, "..", "..%2F..%2Fetc%2Fpasswd",
    "%2e%2e%2f" + "a" * 55, ("a" * 60) + ".png", " " + "a" * 63, "a" * 63 + "١",
]


@pytest.mark.parametrize("bad_id", BAD_IDS)
def test_invalid_ids_are_rejected_without_filesystem_access(make_client, monkeypatch, bad_id):
    class NoStorage:
        SERVICE_TOKEN = TOKEN
        @property
        def SCREENSHOT_STORAGE_DIR(self):  # noqa: N802
            raise AssertionError("storage setting read for an invalid id")
    def no_store(*args, **kwargs):
        raise AssertionError("open_store called for an invalid id")
    monkeypatch.setattr(screenshots_api, "open_store", no_store)
    monkeypatch.setattr(storage_module.Path, "stat",
                        lambda *a, **k: pytest.fail("filesystem accessed"))
    client = make_client(NoStorage())
    response = client.get(f"{URL}/{bad_id}", headers=AUTH)
    # 422 from id validation, or 404 when the path no longer matches the route at all.
    assert response.status_code in (404, 422), response.text
    if response.status_code == 422:
        assert error(response)["code"] == "invalid_screenshot_id"


@pytest.mark.parametrize("traversal", ["../../etc/passwd", "..%2F..%2F..%2Fetc%2Fpasswd",
                                       "%2e%2e/%2e%2e/secret"])
def test_traversal_paths_never_reach_storage(make_client, storage_dir, monkeypatch, traversal):
    (storage_dir.parent / "secret").write_text("x")
    monkeypatch.setattr(screenshots_api, "open_store",
                        lambda *a, **k: pytest.fail("open_store called"))
    client = make_client(settings(storage_dir))
    response = client.get(f"{URL}/{traversal}", headers=AUTH)
    assert response.status_code in (404, 422)


def test_store_rejects_invalid_id_itself(storage_dir):
    with pytest.raises(storage_module.InvalidScreenshotIdError):
        ScreenshotStore(storage_dir).get("../" + "a" * 61)


# --- 14: GET round trip ------------------------------------------------------------------

@pytest.mark.parametrize("data", [PNG_BYTES, JPEG_BYTES, WEBP_BYTES])
def test_get_metadata_round_trip(client, storage_dir, data):
    created = upload(client, data).json()
    response = client.get(f"{URL}/{created['screenshot_id']}", headers=AUTH)
    assert response.status_code == 200
    expected = {k: v for k, v in created.items() if k != "created"}
    assert response.json() == expected
    assert str(storage_dir) not in response.text


def test_get_unknown_screenshot_returns_404(client):
    response = client.get(f"{URL}/{'0' * 64}", headers=AUTH)
    assert response.status_code == 404 and error(response)["code"] == "screenshot_not_found"


def test_temp_files_are_not_served(client, storage_dir):
    digest = "b" * 64
    (storage_dir / f".upload-{digest}.tmp").write_bytes(PNG_BYTES)
    assert client.get(f"{URL}/{digest}", headers=AUTH).status_code == 404


def test_openapi_documents_multipart_body():
    spec = app.openapi()
    body = spec["paths"][URL]["post"]["requestBody"]["content"]
    assert "multipart/form-data" in body
    assert {"401", "413", "415", "422", "503"} <= set(spec["paths"][URL]["post"]["responses"])


# --- 15: atomic storage ------------------------------------------------------------------

def _info(data):
    return validate_image(data, max_pixels=1_000_000)


def test_complete_temp_file_in_storage_dir_is_published(storage_dir, monkeypatch):
    seen = {}
    real_link = os.link
    def spy(src, dst):
        seen["src"], seen["bytes"] = Path(src), Path(src).read_bytes()
        return real_link(src, dst)
    monkeypatch.setattr(storage_module.os, "link", spy)
    stored = ScreenshotStore(storage_dir).save(PNG_BYTES, _info(PNG_BYTES))
    assert seen["src"].parent == storage_dir
    assert seen["src"].name.startswith(".upload-") and seen["src"].suffix == ".tmp"
    assert seen["bytes"] == PNG_BYTES  # fully written before it becomes visible
    assert stored_files(storage_dir) == [f"{stored.screenshot_id}.png"]


def test_failure_during_publish_leaves_nothing(storage_dir, monkeypatch):
    def fail(src, dst):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(storage_module.os, "link", fail)
    with pytest.raises(storage_module.ScreenshotStorageUnavailableError):
        ScreenshotStore(storage_dir).save(PNG_BYTES, _info(PNG_BYTES))
    assert stored_files(storage_dir) == []


def test_failure_during_write_leaves_nothing(storage_dir, monkeypatch):
    real_fdopen = os.fdopen
    class Half:
        def __init__(self, handle):
            self.handle = handle
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            self.handle.close()
        def write(self, data):
            self.handle.write(data[: len(data) // 2])
            raise OSError(28, "No space left on device")
    monkeypatch.setattr(storage_module.os, "fdopen", lambda fd, mode: Half(real_fdopen(fd, mode)))
    with pytest.raises(storage_module.ScreenshotStorageUnavailableError):
        ScreenshotStore(storage_dir).save(PNG_BYTES, _info(PNG_BYTES))
    assert stored_files(storage_dir) == []


def test_without_hard_links_replace_fallback_is_used(storage_dir, monkeypatch):
    def unsupported(src, dst):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(storage_module.os, "link", unsupported)
    store = ScreenshotStore(storage_dir)
    assert store.save(PNG_BYTES, _info(PNG_BYTES)).created is True
    assert store.save(PNG_BYTES, _info(PNG_BYTES)).created is False
    digest = hashlib.sha256(PNG_BYTES).hexdigest()
    assert stored_files(storage_dir) == [f"{digest}.png"]
    assert (storage_dir / f"{digest}.png").read_bytes() == PNG_BYTES


def test_wrong_size_existing_file_is_repaired(storage_dir):
    digest = hashlib.sha256(PNG_BYTES).hexdigest()
    (storage_dir / f"{digest}.png").write_bytes(b"partial")
    stored = ScreenshotStore(storage_dir).save(PNG_BYTES, _info(PNG_BYTES))
    assert stored.created is False
    assert (storage_dir / f"{digest}.png").read_bytes() == PNG_BYTES
    assert stored_files(storage_dir) == [f"{digest}.png"]


# --- 16: concurrency ---------------------------------------------------------------------

@pytest.mark.parametrize("hard_links", [True, False])
def test_concurrent_identical_saves_produce_one_intact_file(storage_dir, monkeypatch, hard_links):
    if not hard_links:
        def unsupported(src, dst):
            raise OSError(95, "Operation not supported")
        real_replace = os.replace
        def slow_replace(src, dst):  # widen the check-then-replace window
            time.sleep(0.02)
            real_replace(src, dst)
        monkeypatch.setattr(storage_module.os, "link", unsupported)
        monkeypatch.setattr(storage_module.os, "replace", slow_replace)
    data = make_image("PNG", size=(300, 200))
    info = _info(data)
    store = ScreenshotStore(storage_dir)
    workers = 16
    barrier = threading.Barrier(workers)
    results, failures = [], []

    def run():
        try:
            barrier.wait()
            results.append(store.save(data, info))
        except Exception as exc:  # pragma: no cover - reported below
            failures.append(exc)

    threads = [threading.Thread(target=run) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not failures
    assert sum(r.created for r in results) == 1
    digest = hashlib.sha256(data).hexdigest()
    assert stored_files(storage_dir) == [f"{digest}.png"]
    assert (storage_dir / f"{digest}.png").read_bytes() == data


def test_concurrent_identical_uploads_through_api(client, storage_dir):
    data = make_image("WEBP", size=(200, 150))
    workers = 8
    barrier = threading.Barrier(workers)
    statuses = []

    def run():
        barrier.wait()
        statuses.append(upload(client, data).status_code)

    threads = [threading.Thread(target=run) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(statuses) == [200] * (workers - 1) + [201]
    digest = hashlib.sha256(data).hexdigest()
    assert stored_files(storage_dir) == [f"{digest}.webp"]
    assert (storage_dir / f"{digest}.webp").read_bytes() == data


# --- settings ----------------------------------------------------------------------------

def test_screenshot_setting_defaults():
    fields = Settings.model_fields
    assert fields["SCREENSHOT_STORAGE_DIR"].default == "/mnt/d/AnalysinData/screenshots"
    assert fields["SCREENSHOT_MAX_BYTES"].default == 16 * 1024 * 1024
    assert fields["SCREENSHOT_MAX_PIXELS"].default == 25_000_000
    assert not _inside_repo(fields["SCREENSHOT_STORAGE_DIR"].default)


def _inside_repo(path: str) -> bool:
    return storage_module._inside(Path(path), PROJECT_ROOT.resolve())


@pytest.mark.parametrize("name, value", [
    ("SCREENSHOT_MAX_BYTES", 0), ("SCREENSHOT_MAX_BYTES", 64 * 1024 * 1024 + 1),
    ("SCREENSHOT_MAX_PIXELS", 0), ("SCREENSHOT_MAX_PIXELS", MAX_SCREENSHOT_PIXELS_CEILING + 1),
])
def test_screenshot_limits_are_bounded(name, value):
    with pytest.raises(PydanticValidationError):
        Settings(_env_file=None, DATABASE_URL="postgresql://u@localhost/x_test", **{name: value})
