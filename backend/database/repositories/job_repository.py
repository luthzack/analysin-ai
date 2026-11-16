"""Job repository (T6.1 creation, T6.2 claiming and finalisation).

Repositories never commit or roll back: they execute and flush within the
caller's transaction (see backend.database.unit_of_work).
"""

import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend.database.models.job import Job
from backend.jobs.policy import JobStatus, check_transition


def insert_job_statement(*, idempotency_key: str, job_type: str, payload: dict[str, Any]):
    """INSERT ... ON CONFLICT (idempotency_key) DO NOTHING RETURNING jobs.*

    The conflict target is `idempotency_key` only: a conflict on any other
    constraint (public_id, CHECKs) is raised, never suppressed. Status, priority,
    retry limits, public_id and timestamps come from the column defaults.
    """
    return (
        insert(Job)
        .values(idempotency_key=idempotency_key, job_type=job_type, payload=payload)
        .on_conflict_do_nothing(index_elements=[Job.idempotency_key])
        .returning(Job)
    )


def insert_job_if_absent(
    db: Session, *, idempotency_key: str, job_type: str, payload: dict[str, Any]
) -> Job | None:
    """Insert a QUEUED job atomically; None if a job with this key already exists.

    Under READ COMMITTED, if another transaction has inserted the same key but
    not yet committed, PostgreSQL waits for it: on its commit this returns None
    (the caller then reads the committed row), on its rollback the insert
    proceeds.
    """
    statement = insert_job_statement(
        idempotency_key=idempotency_key, job_type=job_type, payload=payload)
    return db.scalars(statement).one_or_none()


def get_job_by_idempotency_key(db: Session, idempotency_key: str) -> Job | None:
    return db.scalar(select(Job).where(Job.idempotency_key == idempotency_key))


def get_job_by_public_id(
    db: Session, public_id: uuid.UUID, *, job_type: str | None = None
) -> Job | None:
    statement = select(Job).where(Job.public_id == public_id)
    if job_type is not None:
        statement = statement.where(Job.job_type == job_type)
    return db.scalar(statement)


# --- worker: claiming and finalisation (T6.2) ---------------------------------------

def claim_next_job_statement(*, locked_by: str):
    """Atomically move the next due QUEUED job to RUNNING (specification: T3.4).

        WITH next AS (SELECT id FROM jobs WHERE status = 'QUEUED' AND run_after <= now()
                      ORDER BY priority, run_after, id LIMIT 1 FOR UPDATE SKIP LOCKED)
        UPDATE jobs SET status = 'RUNNING', locked_at = now(), locked_by = :locked_by,
                        started_at = coalesce(jobs.started_at, now())
        FROM next WHERE jobs.id = next.id AND jobs.status = 'QUEUED' RETURNING jobs.*

    The CTE scans `ix_jobs_claim` in order and row-locks the first candidate it can:
    a row locked by another, uncommitted claim is skipped without waiting; a row a
    concurrent claim has already committed is re-checked against the WHERE clause
    on its newest version (READ COMMITTED) and dropped because it is no longer
    QUEUED. LIMIT 1 applies to rows actually locked. The outer status guard is
    defence in depth. `started_at` keeps the first start of a job that is retried
    later (T6.5). `now()` is the database clock, not the worker's.
    """
    next_job = (
        select(Job.id)
        .where(Job.status == JobStatus.QUEUED, Job.run_after <= func.now())
        .order_by(Job.priority, Job.run_after, Job.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .cte("next")
    )
    return (
        update(Job)
        .where(Job.id == next_job.c.id, Job.status == JobStatus.QUEUED)
        .values(status=JobStatus.RUNNING, locked_at=func.now(), locked_by=locked_by,
                started_at=func.coalesce(Job.started_at, func.now()))
        .returning(Job)
        # Fresh column values even if the session already holds this Job.
        .execution_options(synchronize_session=False, populate_existing=True)
    )


def claim_next_job(db: Session, *, locked_by: str) -> Job | None:
    """Claim one due job for the fencing token `locked_by`; None if none is due.

    The row lock is held until the caller's transaction ends: commit it before
    doing any work for the job (the lease, not the lock, protects it afterwards).
    """
    return db.scalars(claim_next_job_statement(locked_by=locked_by)).one_or_none()


def _finish_statement(*, job_id: int, locked_by: str, status: JobStatus, **values: Any):
    check_transition(JobStatus.RUNNING, status)
    return (
        update(Job)
        .where(Job.id == job_id, Job.status == JobStatus.RUNNING, Job.locked_by == locked_by)
        .values(status=status, completed_at=func.now(), locked_at=None, locked_by=None,
                **values)
        .returning(Job.id)
        .execution_options(synchronize_session=False)
    )


def complete_job_statement(*, job_id: int, locked_by: str, result: dict[str, Any]):
    # A RUNNING job may carry the error of an earlier attempt (once T6.5 requeues
    # failed attempts); a SUCCEEDED job must not (ck_jobs_success_no_error).
    return _finish_statement(job_id=job_id, locked_by=locked_by, status=JobStatus.SUCCEEDED,
                             result=result, error_code=None, error_message=None)


def fail_job_statement(*, job_id: int, locked_by: str, error_code: str, error_message: str):
    return _finish_statement(job_id=job_id, locked_by=locked_by, status=JobStatus.FAILED,
                             error_code=error_code, error_message=error_message)


def complete_job(db: Session, *, job_id: int, locked_by: str, result: dict[str, Any]) -> bool:
    """RUNNING -> SUCCEEDED with `result`, clearing the lease and any error fields;
    only for the lease holder.

    False (nothing changed) when the job is no longer RUNNING under `locked_by`,
    e.g. its lease was reclaimed and the job claimed again with another token.
    `retry_count` and `analysis_id` are never touched.
    """
    statement = complete_job_statement(job_id=job_id, locked_by=locked_by, result=result)
    return db.scalars(statement).one_or_none() is not None


def fail_job(
    db: Session, *, job_id: int, locked_by: str, error_code: str, error_message: str
) -> bool:
    """RUNNING -> FAILED (terminal, no retry), clearing the lease; only for the lease holder.

    Same guard and return value as complete_job. `result` stays NULL and
    `retry_count` is unchanged (retry decisions are T6.5).
    """
    statement = fail_job_statement(job_id=job_id, locked_by=locked_by,
                                   error_code=error_code, error_message=error_message)
    return db.scalars(statement).one_or_none() is not None
