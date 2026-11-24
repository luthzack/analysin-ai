"""Screenshot extraction: stored image -> provider -> validated, persisted candidate (T8.6).

`run_extraction()` reads the original bytes from the content-addressed store
(checked against their SHA-256 id), runs `extract_chart()` once and saves the
result as a JSON sidecar next to the image:

    <storage_dir>/<screenshot_id>.extraction.json

The sidecar is written atomically (temporary file `.extraction-*.tmp` in the
same directory, fsync, `os.replace`); the image itself is never touched, and no
database table or column is involved. Saving is best effort: if it fails, the
extraction is still returned with `stored=False`.

Reuse. Screenshot ids are content hashes, so a sidecar made by the same
provider, model, prompt version and schema version describes exactly these
bytes. Such a sidecar is returned (`cached=True`) instead of calling the
provider again, which saves the free-tier quota; `refresh=True` forces a new
call. A sidecar that cannot be read, parsed or validated, or is for another
model or prompt version, is ignored (never trusted, never an error).

Concurrency: extractions in this process run one at a time (one lock around the
cache check, the provider call and the save), so two identical requests cause
at most one provider call. Across processes, both may call the provider; the
last atomic write wins with an equivalent record.

The result is a candidate. Nothing here confirms it or creates an analysis job.
"""

import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import ValidationError as PydanticValidationError

from backend.screenshots.storage import ScreenshotStore, StoredScreenshot
from backend.vision.provider import (
    PROMPT_VERSION,
    ExtractionResult,
    VisionInputError,
    VisionProvider,
    extract_chart,
)
from backend.vision.schema import EXTRACTION_SCHEMA_VERSION, VisionExtraction

logger = logging.getLogger(__name__)

SIDECAR_SUFFIX = ".extraction.json"
SIDECAR_TEMP_PREFIX = ".extraction-"
SIDECAR_RECORD_VERSION = 1
MAX_SIDECAR_BYTES = 64 * 1024

_extraction_lock = threading.Lock()


@dataclass(frozen=True)
class ScreenshotExtraction:
    screenshot: StoredScreenshot
    result: ExtractionResult
    extracted_at: datetime
    cached: bool
    stored: bool


def sidecar_path(store: ScreenshotStore, screenshot_id: str):
    store.get(screenshot_id)  # validates the id (422) and that the image exists (404)
    return store.root / f"{screenshot_id}{SIDECAR_SUFFIX}"


def _record(screenshot_id: str, result: ExtractionResult, extracted_at: datetime) -> dict:
    return {
        "record_version": SIDECAR_RECORD_VERSION,
        "screenshot_id": screenshot_id,
        "extraction_schema_version": EXTRACTION_SCHEMA_VERSION,
        "provider": result.provider,
        "model": result.model,
        "prompt_version": result.prompt_version,
        "extracted_at": extracted_at.isoformat(),
        "extraction": result.extraction.model_dump(mode="json"),
    }


def load_cached(path, screenshot_id: str, *, provider: str, model: str,
                prompt_version: str) -> tuple[ExtractionResult, datetime] | None:
    """A matching, valid sidecar, or None (any problem: ignored)."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_SIDECAR_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning("Extraction sidecar unreadable: %s", type(exc).__name__,
                       extra={"screenshot_id": screenshot_id})
        return None
    try:
        if len(raw) > MAX_SIDECAR_BYTES:
            raise ValueError("too large")
        record = json.loads(raw)
        expected = {"record_version": SIDECAR_RECORD_VERSION, "screenshot_id": screenshot_id,
                    "extraction_schema_version": EXTRACTION_SCHEMA_VERSION,
                    "provider": provider, "model": model, "prompt_version": prompt_version}
        if not isinstance(record, dict) or any(record.get(k) != v for k, v in expected.items()):
            return None
        extracted_at = datetime.fromisoformat(record["extracted_at"])
        if extracted_at.tzinfo is None:
            raise ValueError("naive timestamp")
        extraction = VisionExtraction.model_validate(record["extraction"])
    except (ValueError, KeyError, TypeError, PydanticValidationError) as exc:
        logger.warning("Extraction sidecar ignored: %s", type(exc).__name__,
                       extra={"screenshot_id": screenshot_id})
        return None
    return ExtractionResult(extraction, provider, model, prompt_version), extracted_at


def save_sidecar(path, record: dict) -> bool:
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=SIDECAR_TEMP_PREFIX, suffix=".tmp", dir=path.parent)
        with os.fdopen(fd, "wb") as handle:
            handle.write(json.dumps(record, sort_keys=True).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        tmp = None
        return True
    except OSError as exc:
        logger.warning("Extraction sidecar not saved: %s", type(exc).__name__)
        return False
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def run_extraction(store: ScreenshotStore, screenshot_id: str, provider: VisionProvider, *,
                   refresh: bool = False, max_bytes: int | None = None,
                   now=lambda: datetime.now(UTC)) -> ScreenshotExtraction:
    """See the module docstring. Raises the screenshot errors (404/422/500/503), or the
    classified errors of `extract_chart()` and the provider."""
    path = sidecar_path(store, screenshot_id)
    with _extraction_lock:
        if not refresh:
            cached = load_cached(path, screenshot_id, provider=provider.name,
                                 model=provider.model, prompt_version=PROMPT_VERSION)
            if cached is not None:
                return ScreenshotExtraction(store.get(screenshot_id), cached[0], cached[1],
                                            cached=True, stored=True)
        stored, data = store.read(screenshot_id)
        if max_bytes is not None and len(data) > max_bytes:
            raise VisionInputError("image is too large")
        result = extract_chart(provider, data, stored.media_type)
        extracted_at = now()
        saved = save_sidecar(path, _record(screenshot_id, result, extracted_at))
    logger.info("Screenshot extraction completed", extra={
        "screenshot_id": screenshot_id, "vision_status": result.extraction.status,
        "extraction_stored": saved})
    return ScreenshotExtraction(stored, result, extracted_at, cached=False, stored=saved)
