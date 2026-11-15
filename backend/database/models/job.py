"""Job queue row (T3.4, MA-04 Option A+).

A job is independent of an Analysis: `analysis_id` stays NULL during the MVP and
may only be set on a SUCCEEDED job (analysis persistence is T7.7); `result` is
the canonical output. Lifecycle invariants are CHECK constraints (TD-16, TD-54);
status transitions themselves are enforced by backend/jobs/policy.py and guarded
UPDATEs. Keep these definitions in sync with migration b39a531d0efa.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from backend.database.connection import Base

JOB_CHECKS: dict[str, str] = {
    "ck_jobs_status":
        "status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED')",
    "ck_jobs_job_type": "job_type IN ('MARKET_ANALYSIS')",
    "ck_jobs_priority": "priority BETWEEN 1 AND 9",
    "ck_jobs_retries":
        "retry_count >= 0 AND max_retries >= 0 AND retry_count <= max_retries",
    "ck_jobs_lease":
        "(locked_at IS NULL) = (locked_by IS NULL) "
        "AND (status = 'RUNNING') = (locked_at IS NOT NULL)",
    "ck_jobs_running_started": "status <> 'RUNNING' OR started_at IS NOT NULL",
    "ck_jobs_result":
        "(status = 'SUCCEEDED') = (result IS NOT NULL) "
        "AND (result IS NULL OR jsonb_typeof(result) = 'object')",
    "ck_jobs_payload_object": "jsonb_typeof(payload) = 'object'",
    "ck_jobs_completed":
        "(status IN ('SUCCEEDED', 'FAILED', 'CANCELLED')) = (completed_at IS NOT NULL)",
    "ck_jobs_timestamps":
        "started_at IS NULL OR completed_at IS NULL OR started_at <= completed_at",
    "ck_jobs_error_pair": "(error_code IS NULL) = (error_message IS NULL)",
    "ck_jobs_failed_error": "status <> 'FAILED' OR error_code IS NOT NULL",
    "ck_jobs_success_no_error": "status <> 'SUCCEEDED' OR error_code IS NULL",
    "ck_jobs_analysis_on_success": "analysis_id IS NULL OR status = 'SUCCEEDED'",
    "ck_jobs_error_code_format":
        "error_code IS NULL OR error_code ~ '^[a-z][a-z0-9_]{0,49}$'",
    "ck_jobs_idempotency_key_format":
        "idempotency_key IS NULL OR idempotency_key ~ '^[A-Za-z0-9._:-]{1,100}$'",
}


class Job(Base):
    __tablename__ = "jobs"

    __table_args__ = (
        UniqueConstraint("public_id", name="uq_jobs_public_id"),
        UniqueConstraint("idempotency_key", name="uq_jobs_idempotency_key"),
        Index("ix_jobs_claim", "priority", "run_after", "id",
              postgresql_where=text("status = 'QUEUED'")),
        Index("ix_jobs_running_lease", "locked_at",
              postgresql_where=text("status = 'RUNNING'")),
        Index("ix_jobs_analysis_id", "analysis_id",
              postgresql_where=text("analysis_id IS NOT NULL")),
        *(CheckConstraint(condition, name=name) for name, condition in JOB_CHECKS.items()),
    )

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
    )

    public_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        nullable=False,
        server_default=text("gen_random_uuid()"),
    )

    # NULL until a SUCCEEDED job is linked to a persisted Analysis (T7.7).
    analysis_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("analyses.id", ondelete="RESTRICT"),
        nullable=True,
    )

    job_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="MARKET_ANALYSIS",
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="QUEUED",
        server_default="QUEUED",
    )

    # 1 (highest) .. 9 (lowest); claims order by priority ascending.
    priority: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=5,
        server_default="5",
    )

    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
    )

    result: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
    )

    error_code: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
    )

    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    idempotency_key: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )

    retry_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )

    max_retries: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=3,
        server_default="3",
    )

    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    locked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    locked_by: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
