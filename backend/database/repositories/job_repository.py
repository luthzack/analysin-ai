"""Job repository (T6.1 creation, T6.2 claiming and finalisation, T6.5 retry and leases).

Repositories never commit or roll back: they execute and flush within the
caller's transaction (see backend.database.unit_of_work).

Every write made on behalf of a lease holder (complete, fail, requeue,
heartbeat) is one UPDATE guarded by `status = 'RUNNING' AND locked_by = <the
claim's fencing token>`: a holder whose lease was recovered (and possibly
claimed again under a new token) matches 0 rows and changes nothing. All times
come from the database clock (`now()`), never from the worker.
"""

import random
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import Interval, bindparam, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend.database.models.job import Job
from backend.jobs.policy import (
    RECOVERY_BATCH_MAX,
    JobStatus,
    LeaseExpiredError,
    RetryPolicy,
    check_transition,
    decide_failure,
)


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


# --- T6.5: retry, heartbeat and lease recovery ---------------------------------------

def _interval(name: str, value: timedelta):
    if not isinstance(value, timedelta):
        raise TypeError(f"{name} must be a timedelta")
    return bindparam(name, value, type_=Interval())


def _holder(job_id: int, locked_by: str):
    """The fencing guard: still RUNNING under this claim's token."""
    return (Job.id == job_id, Job.status == JobStatus.RUNNING, Job.locked_by == locked_by)


def requeue_job_statement(*, job_id: int, locked_by: str, delay: timedelta, error_code: str,
                          error_message: str):
    """RUNNING -> QUEUED for a retry: retry_count + 1 in SQL, run_after = now() + delay.

    The lease is cleared, `completed_at` stays NULL, `started_at` (first start) is
    kept and the attempt's error is kept while the job waits (J-1; success clears
    it). The retry budget is enforced by ck_jobs_retries: requeueing a job whose
    budget is exhausted raises IntegrityError instead of silently failing.
    """
    check_transition(JobStatus.RUNNING, JobStatus.QUEUED)
    if delay < timedelta(0):
        raise ValueError("delay must be >= 0")
    return (
        update(Job)
        .where(*_holder(job_id, locked_by))
        .values(status=JobStatus.QUEUED, retry_count=Job.retry_count + 1,
                run_after=func.now() + _interval("delay", delay),
                locked_at=None, locked_by=None, completed_at=None,
                error_code=error_code, error_message=error_message)
        .returning(Job.id)
        .execution_options(synchronize_session=False)
    )


def requeue_job(db: Session, *, job_id: int, locked_by: str, delay: timedelta, error_code: str,
                error_message: str) -> bool:
    """Requeue a retryable failure; False (nothing changed) if the lease is no longer ours."""
    statement = requeue_job_statement(job_id=job_id, locked_by=locked_by, delay=delay,
                                      error_code=error_code, error_message=error_message)
    return db.scalars(statement).one_or_none() is not None


def heartbeat_job_statement(*, job_id: int, locked_by: str):
    return (
        update(Job)
        .where(*_holder(job_id, locked_by))
        .values(locked_at=func.now())
        .returning(Job.id)
        .execution_options(synchronize_session=False)
    )


def heartbeat_job(db: Session, *, job_id: int, locked_by: str) -> bool:
    """Renew the lease (`locked_at = now()`); False means ownership is lost.

    Only the current holder can renew: a stale token, or a job that is no longer
    RUNNING (finished, or recovered by lease expiry), matches 0 rows. If a
    recovery holds the row lock, this UPDATE waits for it and then re-checks the
    guard against the committed row (READ COMMITTED), so it never renews a lease
    that was just recovered; callers should bound that wait with lock_timeout.
    """
    return db.scalars(heartbeat_job_statement(job_id=job_id, locked_by=locked_by)
                      ).one_or_none() is not None


@dataclass(frozen=True)
class RecoveredJob:
    id: int
    public_id: uuid.UUID
    previous_holder: str
    status: JobStatus  # QUEUED (retry) or FAILED (budget exhausted)
    retry_count: int


def expired_leases_statement(*, lease: timedelta, limit: int):
    """RUNNING jobs whose lease (last renewal) expired, oldest first, row-locked.

    SKIP LOCKED: a row held by a concurrent recovery, heartbeat or finalisation
    is skipped, never waited for. A row changed and committed after this
    statement's snapshot is re-checked on its newest version (READ COMMITTED):
    a renewed lease no longer matches and is dropped.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= (
            RECOVERY_BATCH_MAX):
        raise ValueError(f"limit must be an integer in 1..{RECOVERY_BATCH_MAX}")
    if lease <= timedelta(0):
        raise ValueError("lease must be positive")
    return (
        select(Job.id, Job.public_id, Job.locked_by, Job.retry_count, Job.max_retries)
        .where(Job.status == JobStatus.RUNNING,
               Job.locked_at < func.now() - _interval("lease", lease))
        .order_by(Job.locked_at, Job.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )


def _recovery_guard(job_id: int, locked_by: str, lease: timedelta):
    return (*_holder(job_id, locked_by),
            Job.locked_at < func.now() - _interval("lease_check", lease))


def recover_expired_jobs(
    db: Session,
    *,
    lease: timedelta,
    limit: int = RECOVERY_BATCH_MAX,
    policy: RetryPolicy | None = None,
    rng: Callable[[], float] = random.random,
) -> list[RecoveredJob]:
    """Recover up to `limit` jobs whose lease expired, in the caller's transaction.

    Each expired job counts as a failed attempt (J-3, `lease_expired`):
    - budget left (retry_count < max_retries): QUEUED, retry_count + 1 exactly
      once (in SQL), run_after = now() + backoff, lease cleared, started_at kept;
    - budget exhausted: FAILED, completed_at = now(), retry_count unchanged
      (it already equals max_retries; ck_jobs_retries forbids more).
    Every UPDATE re-checks status, the token read and expiry (defence in depth:
    the rows are already locked). Commit the transaction to release the locks;
    the previous holder's later writes then match 0 rows.
    """
    policy = RetryPolicy() if policy is None else policy
    rows = db.execute(expired_leases_statement(lease=lease, limit=limit)).all()
    recovered: list[RecoveredJob] = []
    for row in rows:
        decision = decide_failure(
            LeaseExpiredError(f"no lease renewal within {lease}; previous holder "
                              f"{row.locked_by}"),
            retry_count=row.retry_count, max_retries=row.max_retries, policy=policy, rng=rng)
        guard = _recovery_guard(row.id, row.locked_by, lease)
        if decision.status is JobStatus.QUEUED:
            check_transition(JobStatus.RUNNING, JobStatus.QUEUED)
            values = dict(status=JobStatus.QUEUED, retry_count=Job.retry_count + 1,
                          run_after=func.now() + _interval("delay", decision.delay),
                          completed_at=None)
        else:
            check_transition(JobStatus.RUNNING, JobStatus.FAILED)
            values = dict(status=JobStatus.FAILED, completed_at=func.now())
        statement = (
            update(Job).where(*guard)
            .values(locked_at=None, locked_by=None, error_code=decision.error_code,
                    error_message=decision.error_message, **values)
            .returning(Job.retry_count)
            .execution_options(synchronize_session=False)
        )
        retry_count = db.scalars(statement).one_or_none()
        if retry_count is not None:
            recovered.append(RecoveredJob(row.id, row.public_id, row.locked_by,
                                          decision.status, retry_count))
    return recovered
