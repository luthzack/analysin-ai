"""Job repository (T6.1).

Repositories never commit or roll back: they execute and flush within the
caller's transaction (see backend.database.unit_of_work).
"""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend.database.models.job import Job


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
