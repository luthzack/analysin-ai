"""job queue schema: independent jobs, lease, idempotency, lifecycle constraints (T3.4)

Jobs become independent of analyses (MA-04, Option A+): `analysis_id` is
nullable and may only be set on a SUCCEEDED job; `jobs.result` is the canonical
output. Adds the queue fields used by backend/jobs/policy.py (`run_after`,
`locked_at`, `locked_by`), a global idempotency key, a public UUID for API
references, an error code, JSONB payload/result, lifecycle CHECK constraints
(TD-16), the partial claim and lease indexes, and ON DELETE RESTRICT for the
analysis foreign key.

Upgrade refuses (RuntimeError) if existing rows would violate a new CHECK; it
never rewrites rows. Downgrade refuses whenever `jobs` contains any row: every
row carries a public UUID that may have been given to clients and cannot be
reconstructed, so the downgrade is intentionally not possible once jobs exist.
It never deletes or rewrites jobs.

Revision ID: b39a531d0efa
Revises: d9b9a0043a96
Create Date: 2026-11-15 09:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'b39a531d0efa'
down_revision: Union[str, Sequence[str], None] = 'd9b9a0043a96'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen copy of the lifecycle constraints (must match backend/database/models/job.py).
CHECKS: dict[str, str] = {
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

FK_NAME = "jobs_analysis_id_fkey"


def upgrade() -> None:
    """Upgrade schema."""
    op.alter_column("jobs", "payload", type_=postgresql.JSONB(), existing_type=sa.JSON(),
                    existing_nullable=False, postgresql_using="payload::jsonb")
    op.alter_column("jobs", "result", type_=postgresql.JSONB(), existing_type=sa.JSON(),
                    existing_nullable=True, postgresql_using="result::jsonb")
    op.alter_column("jobs", "analysis_id", existing_type=sa.BigInteger(),
                    existing_nullable=False, nullable=True)

    op.add_column("jobs", sa.Column("run_after", sa.DateTime(timezone=True),
                                    server_default=sa.text("now()"), nullable=False))
    op.add_column("jobs", sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("jobs", sa.Column("locked_by", sa.String(length=100), nullable=True))
    op.add_column("jobs", sa.Column("idempotency_key", sa.String(length=100), nullable=True))
    op.add_column("jobs", sa.Column("public_id", sa.Uuid(),
                                    server_default=sa.text("gen_random_uuid()"),
                                    nullable=False))
    op.add_column("jobs", sa.Column("error_code", sa.String(length=50), nullable=True))

    _refuse_rows_violating_checks()
    for name, condition in CHECKS.items():
        op.create_check_constraint(name, "jobs", condition)

    op.create_unique_constraint("uq_jobs_public_id", "jobs", ["public_id"])
    op.create_unique_constraint("uq_jobs_idempotency_key", "jobs", ["idempotency_key"])

    op.drop_index("ix_job_status_priority", table_name="jobs")
    op.create_index("ix_jobs_claim", "jobs", ["priority", "run_after", "id"],
                    postgresql_where=sa.text("status = 'QUEUED'"))
    op.create_index("ix_jobs_running_lease", "jobs", ["locked_at"],
                    postgresql_where=sa.text("status = 'RUNNING'"))
    op.create_index("ix_jobs_analysis_id", "jobs", ["analysis_id"],
                    postgresql_where=sa.text("analysis_id IS NOT NULL"))

    op.drop_constraint(FK_NAME, "jobs", type_="foreignkey")
    op.create_foreign_key(FK_NAME, "jobs", "analyses", ["analysis_id"], ["id"],
                          ondelete="RESTRICT")


def _refuse_rows_violating_checks() -> None:
    """Count rows that a new CHECK would reject; refuse instead of rewriting them."""
    bind = op.get_bind()
    violations = {}
    for name, condition in CHECKS.items():
        count = bind.execute(
            sa.text(f"SELECT count(*) FROM jobs WHERE NOT ({condition})")
        ).scalar_one()
        if count:
            violations[name] = count
    if violations:
        raise RuntimeError(
            f"Cannot upgrade: existing jobs rows violate new constraints {violations}. "
            "Resolve these rows explicitly; the migration never rewrites or deletes jobs."
        )


def downgrade() -> None:
    """Downgrade schema; refuses whenever jobs contains any row."""
    counts = op.get_bind().execute(sa.text(
        "SELECT count(*) AS total_rows, "
        "count(*) FILTER (WHERE analysis_id IS NULL) AS null_analysis_id, "
        "count(*) FILTER (WHERE idempotency_key IS NOT NULL) AS idempotency_keys, "
        "count(*) FILTER (WHERE run_after <> created_at) AS scheduled_run_after, "
        "count(*) FILTER (WHERE locked_at IS NOT NULL OR locked_by IS NOT NULL) "
        "AS active_leases, "
        "count(*) FILTER (WHERE error_code IS NOT NULL) AS error_codes "
        "FROM jobs"
    )).mappings().one()
    if counts["total_rows"]:
        raise RuntimeError(
            f"Cannot downgrade: jobs contains {counts['total_rows']} row(s) whose public "
            f"UUIDs and queue metadata would be lost ({dict(counts)}). This migration is "
            "intentionally irreversible once jobs exist; it never deletes or rewrites jobs."
        )

    op.drop_constraint(FK_NAME, "jobs", type_="foreignkey")
    op.create_foreign_key(FK_NAME, "jobs", "analyses", ["analysis_id"], ["id"],
                          ondelete="CASCADE")

    op.drop_index("ix_jobs_analysis_id", table_name="jobs")
    op.drop_index("ix_jobs_running_lease", table_name="jobs")
    op.drop_index("ix_jobs_claim", table_name="jobs")
    op.create_index("ix_job_status_priority", "jobs", ["status", "priority"])

    op.drop_constraint("uq_jobs_idempotency_key", "jobs", type_="unique")
    op.drop_constraint("uq_jobs_public_id", "jobs", type_="unique")
    for name in reversed(list(CHECKS)):
        op.drop_constraint(name, "jobs", type_="check")

    for column in ("error_code", "public_id", "idempotency_key", "locked_by", "locked_at",
                   "run_after"):
        op.drop_column("jobs", column)

    op.alter_column("jobs", "analysis_id", existing_type=sa.BigInteger(),
                    existing_nullable=True, nullable=False)
    op.alter_column("jobs", "result", type_=sa.JSON(), existing_type=postgresql.JSONB(),
                    existing_nullable=True, postgresql_using="result::json")
    op.alter_column("jobs", "payload", type_=sa.JSON(), existing_type=postgresql.JSONB(),
                    existing_nullable=False, postgresql_using="payload::json")
