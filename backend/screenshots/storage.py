"""Content-addressed screenshot storage on the local filesystem (T-SS1).

Layout: `<storage_dir>/<sha256>.<ext>`, where `sha256` is the lowercase hex
SHA-256 of the original, validated upload bytes and `ext` is `png`, `jpg` or
`webp` from the decoded format. Identical bytes always map to the same name,
so a repeated upload stores nothing new.

Storage directory (`open_store`): must be configured, absolute, existing, a
directory, readable and writable, and outside the repository (compared after
resolving symlinks, case-insensitively). Anything else raises
ScreenshotStorageUnavailableError (503). The directory is never created here,
and error messages name the setting, never the path.

Writes are atomic: the bytes go to a temporary file in the storage directory
(`.upload-*.tmp`), are fsynced, and are then published under the final name
with `os.link`, which fails if the name already exists. Concurrent uploads of
identical bytes therefore produce one file and exactly one `created=True`;
readers never see a partial file. On filesystems without hard links the
fallback is `os.replace` under a process-wide lock (exact within one process;
across processes two identical uploads may both report `created=True`, but the
file is still written atomically with identical content). The temporary file
is always removed.

Screenshot ids are checked against `^[0-9a-f]{64}$` before any path is built.
"""

import errno
import hashlib
import logging
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from backend.core.config import PROJECT_ROOT
from backend.core.errors import (
    AnalysinError,
    NotFoundError,
    ServiceNotConfiguredError,
    ValidationError,
)
from backend.screenshots.validation import (
    FORMATS,
    ImageFormat,
    ImageInfo,
    read_stored_header,
    sniff_format,
)

logger = logging.getLogger(__name__)

SCREENSHOT_ID_PATTERN = re.compile(r"[0-9a-f]{64}")
TEMP_PREFIX = ".upload-"
TEMP_SUFFIX = ".tmp"

# os.link errors meaning "this filesystem cannot hard-link", not "name taken".
_NO_HARD_LINKS = {errno.EPERM, errno.EACCES, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV,
                  errno.EMLINK, errno.ENOSYS}

_publish_lock = threading.Lock()


class ScreenshotStorageUnavailableError(ServiceNotConfiguredError):
    code = "screenshot_storage_unavailable"


class InvalidScreenshotIdError(ValidationError):
    code = "invalid_screenshot_id"


class ScreenshotNotFoundError(NotFoundError):
    code = "screenshot_not_found"


class StoredScreenshotUnreadableError(AnalysinError):
    """A stored file exists but cannot be read back (HTTP 500, generic message)."""


@dataclass(frozen=True)
class StoredScreenshot:
    screenshot_id: str
    media_type: str
    width: int
    height: int
    size_bytes: int
    created: bool


def is_valid_screenshot_id(value: object) -> bool:
    return isinstance(value, str) and SCREENSHOT_ID_PATTERN.fullmatch(value) is not None


def _inside(path: Path, parent: Path) -> bool:
    child_parts = tuple(p.casefold() for p in path.parts)
    parent_parts = tuple(p.casefold() for p in parent.parts)
    return child_parts[:len(parent_parts)] == parent_parts


def open_store(configured: str | None, *, project_root: Path = PROJECT_ROOT) -> "ScreenshotStore":
    """Validate SCREENSHOT_STORAGE_DIR and return a store, or fail closed (503)."""
    raw = configured or ""
    if not raw.strip():
        raise ScreenshotStorageUnavailableError(
            "Screenshot storage is not configured (SCREENSHOT_STORAGE_DIR)")
    path = Path(raw)
    if not path.is_absolute():
        raise ScreenshotStorageUnavailableError("SCREENSHOT_STORAGE_DIR must be an absolute path")
    try:
        root = path.resolve(strict=True)
        is_dir = root.is_dir()
    except (OSError, RuntimeError, ValueError):
        raise ScreenshotStorageUnavailableError(
            "SCREENSHOT_STORAGE_DIR does not exist or cannot be accessed") from None
    if not is_dir:
        raise ScreenshotStorageUnavailableError("SCREENSHOT_STORAGE_DIR is not a directory")
    if _inside(root, project_root.resolve()):
        raise ScreenshotStorageUnavailableError(
            "SCREENSHOT_STORAGE_DIR must be outside the repository")
    if not os.access(root, os.R_OK | os.W_OK | os.X_OK):
        raise ScreenshotStorageUnavailableError(
            "SCREENSHOT_STORAGE_DIR is not readable and writable")
    return ScreenshotStore(root)


class ScreenshotStore:
    def __init__(self, root: Path):
        self.root = root

    def _path(self, screenshot_id: str, fmt: ImageFormat) -> Path:
        if not is_valid_screenshot_id(screenshot_id):  # defence in depth
            raise InvalidScreenshotIdError(
                "screenshot_id must be 64 lowercase hexadecimal characters")
        return self.root / f"{screenshot_id}.{fmt.extension}"

    def save(self, data: bytes, info: ImageInfo) -> StoredScreenshot:
        """Store validated bytes under their SHA-256; created=False if already stored."""
        screenshot_id = hashlib.sha256(data).hexdigest()
        final = self._path(screenshot_id, info.format)
        tmp: str | None = None
        try:
            fd, tmp = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX, dir=self.root)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            created = self._publish(tmp, final, len(data))
        except OSError as exc:
            logger.error("Screenshot storage write failed: %s", type(exc).__name__)
            raise ScreenshotStorageUnavailableError("Screenshot storage is not writable") from None
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    logger.warning("Could not remove a temporary upload file: %s",
                                   type(exc).__name__)
        logger.info("Screenshot stored", extra={"screenshot_id": screenshot_id,
                                                "size_bytes": len(data),
                                                "screenshot_created": created})
        return StoredScreenshot(screenshot_id, info.format.media_type, info.width, info.height,
                                len(data), created)

    def _publish(self, tmp: str, final: Path, size: int) -> bool:
        try:
            os.link(tmp, final)
            return True
        except FileExistsError:
            return self._existing(tmp, final, size)
        except OSError as exc:
            if exc.errno not in _NO_HARD_LINKS:
                raise
        with _publish_lock:
            if final.exists():
                return self._existing(tmp, final, size)
            os.replace(tmp, final)
            return True

    @staticmethod
    def _existing(tmp: str, final: Path, size: int) -> bool:
        if final.stat().st_size != size:
            # Cannot happen through this store (names are content hashes and writes are
            # atomic); repair it atomically rather than serve a wrong file.
            logger.warning("Replacing a stored screenshot with an unexpected size",
                           extra={"screenshot_id": final.stem})
            os.replace(tmp, final)
        return False

    def get(self, screenshot_id: str) -> StoredScreenshot:
        for fmt in FORMATS:
            path = self._path(screenshot_id, fmt)
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                continue
            except OSError:
                raise ScreenshotStorageUnavailableError(
                    "Screenshot storage cannot be read") from None
            try:
                width, height = read_stored_header(path, fmt)
            except Exception as exc:
                logger.error("Stored screenshot unreadable: %s", type(exc).__name__,
                             extra={"screenshot_id": screenshot_id})
                raise StoredScreenshotUnreadableError("stored screenshot unreadable") from None
            return StoredScreenshot(screenshot_id, fmt.media_type, width, height, size, False)
        raise ScreenshotNotFoundError("Screenshot not found")

    def read(self, screenshot_id: str) -> tuple[StoredScreenshot, bytes]:
        """Metadata and original bytes (T8.6), checked against the content address.

        Errors as for `get()`; bytes whose SHA-256, size or signature do not match
        the stored name are StoredScreenshotUnreadableError (500, generic message).
        """
        stored = self.get(screenshot_id)
        fmt = next(f for f in FORMATS if f.media_type == stored.media_type)
        try:
            with open(self._path(screenshot_id, fmt), "rb") as handle:
                data = handle.read(stored.size_bytes + 1)
        except FileNotFoundError:
            raise ScreenshotNotFoundError("Screenshot not found") from None
        except OSError:
            raise ScreenshotStorageUnavailableError("Screenshot storage cannot be read") from None
        if (len(data) != stored.size_bytes or sniff_format(data) is not fmt
                or hashlib.sha256(data).hexdigest() != screenshot_id):
            logger.error("Stored screenshot does not match its id",
                         extra={"screenshot_id": screenshot_id})
            raise StoredScreenshotUnreadableError("stored screenshot unreadable")
        return stored, data
