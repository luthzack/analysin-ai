"""File-backed workflow-run store (no database, no migration).

Layout in WORKFLOW_RUN_STORAGE_DIR (outside the repository, never created here):

    <run_id>.run.json             current state (WorkflowRun), replaced atomically
    <run_id>.report.json          unified report, written once, never replaced
    <run_id>.intelligence.json    server-side intelligence collection (RUNNING -> COMPLETED),
                                  replaced atomically under the run lock; never replaced once
                                  COMPLETED (backend/workflows/intelligence.py)
    <run_id>.interpretation.json  server-side AI interpretation (RUNNING -> COMPLETED), same
                                  rules (backend/workflows/ai_interpretation.py)
    <run_id>.lock                 lock file for cross-process updates (empty)
    idempotency/<sha256>.json     Idempotency-Key -> run_id, written once

Writes go to a temporary file in the same directory (`.wfr-*.tmp`), are fsynced,
then published: state with `os.replace` (readers see the old or the new
version, never a partial file); write-once files with `os.link`, which fails if
the name exists, so a report or key mapping is never overwritten. On a
filesystem without hard links the fallback is check-then-`os.replace` under the
process lock (exact within one API process).

Updates are read-modify-write under a process-wide lock plus an exclusive
`fcntl.flock` on the run's lock file, so concurrent requests never lose an
update; each write must carry `revision = previous + 1`. If the filesystem does
not support flock, only the process lock applies (one API process is the
supported deployment) and a warning is logged once.

Run ids are checked against a lowercase UUID4 pattern before any path is built.
A record that cannot be read, parsed or validated is an error (500), never
silently replaced.
"""

import errno
import json
import logging
import os
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import ValidationError as PydanticValidationError

from backend.core.config import PROJECT_ROOT
from backend.core.errors import (
    AnalysinError,
    ConflictError,
    NotFoundError,
    ServiceNotConfiguredError,
    ValidationError,
)
from backend.workflows.schema import WorkflowRun, is_valid_run_id

try:  # POSIX only; the API runs on Linux/WSL
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

logger = logging.getLogger(__name__)

RUN_SUFFIX = ".run.json"
REPORT_SUFFIX = ".report.json"
INTELLIGENCE_SUFFIX = ".intelligence.json"
INTERPRETATION_SUFFIX = ".interpretation.json"
LOCK_SUFFIX = ".lock"
TEMP_PREFIX = ".wfr-"
IDEMPOTENCY_DIR = "idempotency"
MAX_RUN_BYTES = 256 * 1024
MAX_REPORT_BYTES = 4 * 1024 * 1024
MAX_INTELLIGENCE_BYTES = 1024 * 1024
MAX_INTERPRETATION_BYTES = 512 * 1024
MAX_LISTED_RUNS = 5000

_NO_HARD_LINKS = {errno.EPERM, errno.EACCES, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV,
                  errno.EMLINK, errno.ENOSYS}
_NO_FLOCK = {errno.ENOLCK, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL}

_process_lock = threading.RLock()
_flock_warned = False


class WorkflowStorageUnavailableError(ServiceNotConfiguredError):
    code = "workflow_storage_unavailable"


class InvalidWorkflowRunIdError(ValidationError):
    code = "invalid_workflow_run_id"


class WorkflowRunNotFoundError(NotFoundError):
    code = "workflow_run_not_found"


class WorkflowReportNotFoundError(NotFoundError):
    code = "workflow_report_not_found"


class WorkflowReportExistsError(ConflictError):
    code = "workflow_report_exists"


class WorkflowStateCorruptError(AnalysinError):
    """A stored record cannot be read or validated (HTTP 500, generic message)."""

    code = "workflow_run_state_invalid"


class StaleRevisionError(AnalysinError):
    """A write did not carry previous revision + 1 (a programming error, HTTP 500)."""


def _inside(path: Path, parent: Path) -> bool:
    child = tuple(p.casefold() for p in path.parts)
    base = tuple(p.casefold() for p in parent.parts)
    return child[:len(base)] == base


def open_workflow_store(configured: str | None, *,
                        project_root: Path = PROJECT_ROOT) -> "WorkflowRunStore":
    """Validate WORKFLOW_RUN_STORAGE_DIR and return a store, or fail closed (503)."""
    raw = configured or ""
    if not raw.strip():
        raise WorkflowStorageUnavailableError(
            "Workflow storage is not configured (WORKFLOW_RUN_STORAGE_DIR)")
    path = Path(raw)
    if not path.is_absolute():
        raise WorkflowStorageUnavailableError("WORKFLOW_RUN_STORAGE_DIR must be an absolute path")
    try:
        root = path.resolve(strict=True)
        is_dir = root.is_dir()
    except (OSError, RuntimeError, ValueError):
        raise WorkflowStorageUnavailableError(
            "WORKFLOW_RUN_STORAGE_DIR does not exist or cannot be accessed") from None
    if not is_dir:
        raise WorkflowStorageUnavailableError("WORKFLOW_RUN_STORAGE_DIR is not a directory")
    if _inside(root, project_root.resolve()):
        raise WorkflowStorageUnavailableError(
            "WORKFLOW_RUN_STORAGE_DIR must be outside the repository")
    if not os.access(root, os.R_OK | os.W_OK | os.X_OK):
        raise WorkflowStorageUnavailableError(
            "WORKFLOW_RUN_STORAGE_DIR is not readable and writable")
    return WorkflowRunStore(root)


def _encode(data: dict) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


class WorkflowRunStore:
    def __init__(self, root: Path):
        self.root = root

    # --- paths -----------------------------------------------------------------------------

    def _checked(self, run_id: str) -> str:
        if not is_valid_run_id(run_id):
            raise InvalidWorkflowRunIdError("run_id must be a lowercase UUID4")
        return run_id

    def run_path(self, run_id: str) -> Path:
        return self.root / f"{self._checked(run_id)}{RUN_SUFFIX}"

    def report_path(self, run_id: str) -> Path:
        return self.root / f"{self._checked(run_id)}{REPORT_SUFFIX}"

    def intelligence_path(self, run_id: str) -> Path:
        return self.root / f"{self._checked(run_id)}{INTELLIGENCE_SUFFIX}"

    def interpretation_path(self, run_id: str) -> Path:
        return self.root / f"{self._checked(run_id)}{INTERPRETATION_SUFFIX}"

    def _lock_path(self, run_id: str) -> Path:
        return self.root / f"{self._checked(run_id)}{LOCK_SUFFIX}"

    # --- low-level writes ------------------------------------------------------------------

    def _write_temp(self, directory: Path, data: bytes) -> str:
        fd, tmp = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            _unlink(tmp)
            raise
        return tmp

    def _replace(self, path: Path, data: bytes) -> None:
        tmp = self._write_temp(path.parent, data)
        try:
            os.replace(tmp, path)
        except BaseException:
            _unlink(tmp)
            raise

    def _create_once(self, path: Path, data: bytes) -> bool:
        """Publish `data` under `path` only if it does not exist; False if it does."""
        tmp = self._write_temp(path.parent, data)
        try:
            try:
                os.link(tmp, path)
                return True
            except FileExistsError:
                return False
            except OSError as exc:
                if exc.errno not in _NO_HARD_LINKS:
                    raise
            with _process_lock:
                if path.exists():
                    return False
                os.replace(tmp, path)
                return True
        finally:
            _unlink(tmp)

    def _read(self, path: Path, limit: int) -> bytes | None:
        try:
            with open(path, "rb") as handle:
                raw = handle.read(limit + 1)
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.error("Workflow storage read failed: %s", type(exc).__name__)
            raise WorkflowStorageUnavailableError("Workflow storage cannot be read") from None
        if len(raw) > limit:
            logger.error("Workflow record too large", extra={"workflow_file": path.name})
            raise WorkflowStateCorruptError("stored workflow record is invalid")
        return raw

    # --- locking ---------------------------------------------------------------------------

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """The process-wide lock alone (e.g. idempotent creation); never nest `locked()`."""
        with _process_lock:
            yield

    @contextmanager
    def locked(self, run_id: str) -> Iterator[None]:
        global _flock_warned
        with _process_lock:
            if fcntl is None:
                yield
                return
            try:
                fd = os.open(self._lock_path(run_id), os.O_RDWR | os.O_CREAT, 0o600)
            except OSError as exc:
                logger.error("Workflow lock file unavailable: %s", type(exc).__name__)
                raise WorkflowStorageUnavailableError("Workflow storage is not writable") from None
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except OSError as exc:
                    if exc.errno not in _NO_FLOCK:
                        raise
                    if not _flock_warned:
                        logger.warning("flock unsupported on workflow storage; "
                                       "only in-process locking applies")
                        _flock_warned = True
                yield
            finally:
                os.close(fd)  # releases the flock

    # --- runs ------------------------------------------------------------------------------

    def create(self, run: WorkflowRun) -> None:
        if run.revision != 1:
            raise StaleRevisionError("a new run starts at revision 1")
        try:
            created = self._create_once(self.run_path(run.run_id), _encode(run.model_dump(
                mode="json")))
        except OSError as exc:
            logger.error("Workflow storage write failed: %s", type(exc).__name__)
            raise WorkflowStorageUnavailableError("Workflow storage is not writable") from None
        if not created:  # a UUID4 collision; never overwrite
            raise ConflictError("workflow run already exists")

    def load(self, run_id: str) -> WorkflowRun:
        raw = self._read(self.run_path(run_id), MAX_RUN_BYTES)
        if raw is None:
            raise WorkflowRunNotFoundError("Workflow run not found")
        try:
            run = WorkflowRun.model_validate_json(raw)
        except PydanticValidationError as exc:
            logger.error("Workflow record invalid (%d issue(s))", exc.error_count(),
                         extra={"run_id": run_id})
            raise WorkflowStateCorruptError("stored workflow record is invalid") from None
        if run.run_id != run_id:
            logger.error("Workflow record names another run", extra={"run_id": run_id})
            raise WorkflowStateCorruptError("stored workflow record is invalid")
        return run

    def update(self, run_id: str,
               change: Callable[[WorkflowRun], WorkflowRun]) -> WorkflowRun:
        """Apply `change` to the current record atomically; returns the stored result.

        `change` raises to abort (nothing is written) and must return a record with
        revision + 1 for the same run.
        """
        with self.locked(run_id):
            current = self.load(run_id)
            updated = change(current)
            if updated.run_id != run_id or updated.revision != current.revision + 1:
                raise StaleRevisionError("workflow update must increase the revision by one")
            try:
                self._replace(self.run_path(run_id), _encode(updated.model_dump(mode="json")))
            except OSError as exc:
                logger.error("Workflow storage write failed: %s", type(exc).__name__)
                raise WorkflowStorageUnavailableError(
                    "Workflow storage is not writable") from None
            return updated

    def run_ids(self) -> list[str]:
        """Ids of stored runs (bounded), unordered."""
        ids: list[str] = []
        try:
            with os.scandir(self.root) as entries:
                for entry in entries:
                    name = entry.name
                    if name.endswith(RUN_SUFFIX) and is_valid_run_id(name[:-len(RUN_SUFFIX)]):
                        ids.append(name[:-len(RUN_SUFFIX)])
                        if len(ids) >= MAX_LISTED_RUNS:
                            break
        except OSError as exc:
            logger.error("Workflow storage list failed: %s", type(exc).__name__)
            raise WorkflowStorageUnavailableError("Workflow storage cannot be read") from None
        return ids

    # --- reports ---------------------------------------------------------------------------

    def save_report(self, run_id: str, report: dict) -> None:
        data = _encode(report)
        if len(data) > MAX_REPORT_BYTES:
            raise ValidationError("The report is too large")
        try:
            created = self._create_once(self.report_path(run_id), data)
        except OSError as exc:
            logger.error("Workflow storage write failed: %s", type(exc).__name__)
            raise WorkflowStorageUnavailableError("Workflow storage is not writable") from None
        if not created:
            raise WorkflowReportExistsError("A report for this workflow run already exists")

    def load_report(self, run_id: str) -> dict:
        raw = self._read(self.report_path(run_id), MAX_REPORT_BYTES)
        if raw is None:
            raise WorkflowReportNotFoundError("Workflow report not found")
        try:
            data = json.loads(raw)
        except ValueError:
            logger.error("Workflow report unreadable", extra={"run_id": run_id})
            raise WorkflowStateCorruptError("stored workflow report is invalid") from None
        if not isinstance(data, dict):
            raise WorkflowStateCorruptError("stored workflow report is invalid")
        return data

    def discard_report(self, run_id: str) -> None:
        """Remove a report whose state update failed (it was never visible as COMPLETED)."""
        _unlink(str(self.report_path(run_id)))

    # --- intelligence collection --------------------------------------------------------

    def _load_json(self, path: Path, limit: int, what: str) -> dict | None:
        raw = self._read(path, limit)
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            logger.error("Workflow %s record unreadable", what, extra={"workflow_file": path.name})
            raise WorkflowStateCorruptError(f"stored {what} record is invalid") from None
        if not isinstance(data, dict):
            raise WorkflowStateCorruptError(f"stored {what} record is invalid")
        return data

    def _save_json(self, path: Path, record: dict, limit: int, what: str) -> None:
        data = _encode(record)
        if len(data) > limit:
            raise ValidationError(f"The {what} record is too large")
        try:
            self._replace(path, data)
        except OSError as exc:
            logger.error("Workflow storage write failed: %s", type(exc).__name__)
            raise WorkflowStorageUnavailableError("Workflow storage is not writable") from None

    def load_intelligence(self, run_id: str) -> dict | None:
        """The stored collection record as JSON data, or None when collection never started."""
        return self._load_json(self.intelligence_path(run_id), MAX_INTELLIGENCE_BYTES,
                               "intelligence")

    def save_intelligence(self, run_id: str, record: dict) -> None:
        """Replace the collection record atomically; call only inside `locked(run_id)`."""
        self._save_json(self.intelligence_path(run_id), record, MAX_INTELLIGENCE_BYTES,
                        "intelligence")

    def load_interpretation(self, run_id: str) -> dict | None:
        return self._load_json(self.interpretation_path(run_id), MAX_INTERPRETATION_BYTES,
                               "interpretation")

    def save_interpretation(self, run_id: str, record: dict) -> None:
        """Replace the interpretation record atomically; call only inside `locked(run_id)`."""
        self._save_json(self.interpretation_path(run_id), record, MAX_INTERPRETATION_BYTES,
                        "interpretation")

    # --- idempotency -----------------------------------------------------------------------

    def bind_key(self, key_sha256: str, run_id: str) -> str:
        """Map a hashed Idempotency-Key to run_id once; returns the run_id it maps to."""
        directory = self.root / IDEMPOTENCY_DIR
        path = directory / f"{key_sha256}.json"
        try:
            directory.mkdir(exist_ok=True)
            if self._create_once(path, _encode({"run_id": self._checked(run_id)})):
                return run_id
        except OSError as exc:
            logger.error("Workflow storage write failed: %s", type(exc).__name__)
            raise WorkflowStorageUnavailableError("Workflow storage is not writable") from None
        return self.bound_run(key_sha256) or run_id

    def bound_run(self, key_sha256: str) -> str | None:
        raw = self._read(self.root / IDEMPOTENCY_DIR / f"{key_sha256}.json", 1024)
        if raw is None:
            return None
        try:
            run_id = json.loads(raw)["run_id"]
        except (ValueError, KeyError, TypeError):
            raise WorkflowStateCorruptError("stored idempotency record is invalid") from None
        if not is_valid_run_id(run_id):
            raise WorkflowStateCorruptError("stored idempotency record is invalid")
        return run_id


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Could not remove a workflow temporary file: %s", type(exc).__name__)
