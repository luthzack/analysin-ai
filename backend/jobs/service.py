"""Analysis-job service: creation with idempotency, status and result (T6.1).

The service owns the transaction (`transaction(session)`); the repository only
executes. Jobs are independent of Analysis records (MA-04, TD-54): creating a
job never creates an Analysis, and `analysis_id` stays NULL.

Idempotency (global keys, TD-55): the first request with a key inserts the job
atomically (INSERT ... ON CONFLICT (idempotency_key) DO NOTHING RETURNING). A
later request with the same key reads the stored job and compares job type and
canonical payload: equal means a replay of the same job, different means an
idempotency conflict. Relies on PostgreSQL READ COMMITTED (the default): after
a conflict, the follow-up SELECT sees the row committed by the other request.

Executing jobs (claiming, retries, leases) is the worker's job (T6.2/T6.5).
"""

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from backend.core.errors import AnalysinError, ConflictError, NotFoundError
from backend.database.models.job import Job
from backend.database.repositories.job_repository import (
    get_job_by_idempotency_key,
    get_job_by_public_id,
    insert_job_if_absent,
)
from backend.database.unit_of_work import transaction
from backend.jobs.payload import (
    JOB_TYPE,
    AnalysisJobRequest,
    canonical_payload,
    validate_idempotency_key,
)
from backend.jobs.policy import JobStatus


# Attempts at insert-then-read when the conflicting row cannot be read back
# (only possible if it was deleted in between). Bounded; never loops forever.
_CREATE_ATTEMPTS = 2


class IdempotencyConflictError(ConflictError):
    code = "idempotency_conflict"


class JobNotFoundError(NotFoundError):
    code = "job_not_found"


class JobNotFinishedError(ConflictError):
    code = "job_not_finished"


class JobFailedError(ConflictError):
    code = "job_failed"

    def __init__(self, message: str, *, error_code: str | None):
        super().__init__(message)
        # DB-checked format ^[a-z][a-z0-9_]{0,49}$, safe to expose; the job's
        # error_message (exception text) is never exposed.
        self.error_code = error_code
        self.details = [{"job_error_code": error_code}] if error_code else None


class JobCancelledError(ConflictError):
    code = "job_cancelled"


class IdempotencyStateError(AnalysinError):
    """A key conflicted but its job could not be read back (internal error)."""


@dataclass(frozen=True)
class JobSnapshot:
    """Public view of a job, detached from the ORM session."""

    public_id: uuid.UUID
    job_type: str
    status: JobStatus
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    error_code: str | None
    result: dict[str, Any] | None


@dataclass(frozen=True)
class JobCreation:
    job: JobSnapshot
    created: bool  # False: idempotent replay of an existing job


def _snapshot(job: Job) -> JobSnapshot:
    return JobSnapshot(
        public_id=job.public_id, job_type=job.job_type, status=JobStatus(job.status),
        created_at=job.created_at, started_at=job.started_at, completed_at=job.completed_at,
        error_code=job.error_code, result=job.result,
    )


def _canonical_json(value: Any) -> str:
    # Exact, type-strict comparison: false != 0 and 300 != 300.0, unlike Python ==.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def create_analysis_job(
    session: Session, request: AnalysisJobRequest, idempotency_key: str | None
) -> JobCreation:
    key = validate_idempotency_key(idempotency_key)
    payload = canonical_payload(request)
    with transaction(session):
        for _ in range(_CREATE_ATTEMPTS):
            job = insert_job_if_absent(
                session, idempotency_key=key, job_type=JOB_TYPE, payload=payload)
            if job is not None:
                return JobCreation(_snapshot(job), created=True)
            existing = get_job_by_idempotency_key(session, key)
            if existing is not None:
                break
        else:
            raise IdempotencyStateError(
                "Idempotency key conflicted but its job could not be read back")

        if existing.job_type != JOB_TYPE or (
                _canonical_json(existing.payload) != _canonical_json(payload)):
            raise IdempotencyConflictError(
                "This Idempotency-Key was already used for a different request")
        return JobCreation(_snapshot(existing), created=False)


def _parse_public_id(job_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(job_id)
    except (ValueError, TypeError, AttributeError):
        raise JobNotFoundError("Analysis job not found") from None


def get_analysis_job(session: Session, job_id: str) -> JobSnapshot:
    public_id = _parse_public_id(job_id)  # malformed IDs are simply not found
    with transaction(session):
        job = get_job_by_public_id(session, public_id, job_type=JOB_TYPE)
        if job is None:
            raise JobNotFoundError("Analysis job not found")
        return _snapshot(job)


def get_analysis_job_result(session: Session, job_id: str) -> JobSnapshot:
    """The job if it SUCCEEDED (its result is then never NULL, ck_jobs_result)."""
    job = get_analysis_job(session, job_id)
    if job.status in (JobStatus.QUEUED, JobStatus.RUNNING):
        raise JobNotFinishedError("Analysis job has not finished yet")
    if job.status is JobStatus.FAILED:
        raise JobFailedError("Analysis job failed", error_code=job.error_code)
    if job.status is JobStatus.CANCELLED:
        raise JobCancelledError("Analysis job was cancelled")
    if job.result is None:  # excluded by ck_jobs_result; never return an empty success
        raise AnalysinError("Succeeded job has no result")
    return job
