"""T6.5 step 2: requeue, heartbeat and lease-recovery statements (no database).

These tests pin the SQL shape (guards, database clock, retry increment in SQL,
SKIP LOCKED, ordering) and the argument boundaries. They prove nothing about
locking; tests/integration/test_job_lease_repository.py and
test_job_recovery_concurrency.py do that on PostgreSQL.
"""

from datetime import timedelta

import pytest
from sqlalchemy.dialects import postgresql

from backend.database.repositories import job_repository as repo
from backend.jobs.policy import (
    HEARTBEAT_INTERVAL,
    LEASE_DURATION,
    RECOVERY_BATCH_MAX,
    RECOVERY_INTERVAL,
)

DIALECT = postgresql.dialect()


def compiled(statement):
    c = statement.compile(dialect=DIALECT)
    return " ".join(str(c).split()), c.params


def requeue(**overrides):
    args = dict(job_id=7, locked_by="tok", delay=timedelta(seconds=30),
                error_code="database_unavailable", error_message="OperationalError; see log")
    return repo.requeue_job_statement(**{**args, **overrides})


def test_approved_lease_constants():
    assert LEASE_DURATION == timedelta(seconds=120)
    assert HEARTBEAT_INTERVAL == timedelta(seconds=30)
    assert RECOVERY_INTERVAL == timedelta(seconds=60)
    assert RECOVERY_BATCH_MAX == 100


def test_requeue_is_guarded_and_uses_the_database_clock():
    text, params = compiled(requeue())
    assert "WHERE jobs.id = %(id_1)s::BIGINT AND jobs.status = %(status_1)s::VARCHAR " \
           "AND jobs.locked_by = %(locked_by_1)s::VARCHAR RETURNING jobs.id" in text
    assert (params["id_1"], params["status_1"], params["locked_by_1"]) == (7, "RUNNING", "tok")
    assert "retry_count=(jobs.retry_count + %(retry_count_1)s::INTEGER)" in text
    assert params["retry_count_1"] == 1  # incremented in SQL, never written from a snapshot
    assert "run_after=(now() + %(delay)s)" in text and params["delay"] == timedelta(seconds=30)
    assert params["status"] == "QUEUED"
    assert params["locked_at"] is None and params["locked_by"] is None
    assert "completed_at=%(completed_at)s" in text and params["completed_at"] is None
    assert (params["error_code"], params["error_message"]) == (
        "database_unavailable", "OperationalError; see log")  # kept while queued (J-1)
    for column in ("started_at", "result", "analysis_id", "max_retries", "priority"):
        assert f"{column}=" not in text


def test_requeue_rejects_a_negative_or_non_timedelta_delay():
    assert compiled(requeue(delay=timedelta(0)))[1]["delay"] == timedelta(0)
    with pytest.raises(ValueError):
        requeue(delay=timedelta(microseconds=-1))
    with pytest.raises(TypeError):
        requeue(delay=30)


def test_heartbeat_only_renews_locked_at_under_the_guard():
    text, params = compiled(repo.heartbeat_job_statement(job_id=7, locked_by="tok"))
    assert text == ("UPDATE jobs SET locked_at=now() WHERE jobs.id = %(id_1)s::BIGINT AND "
                    "jobs.status = %(status_1)s::VARCHAR AND jobs.locked_by = "
                    "%(locked_by_1)s::VARCHAR RETURNING jobs.id")
    assert (params["id_1"], params["status_1"], params["locked_by_1"]) == (7, "RUNNING", "tok")


def test_expired_lease_selection_is_locked_ordered_and_bounded():
    text, params = compiled(repo.expired_leases_statement(lease=LEASE_DURATION, limit=100))
    assert ("WHERE jobs.status = %(status_1)s::VARCHAR AND jobs.locked_at < now() - %(lease)s"
            in text)
    assert "ORDER BY jobs.locked_at, jobs.id LIMIT %(param_1)s::INTEGER FOR UPDATE SKIP LOCKED" \
        in text
    assert (params["status_1"], params["lease"], params["param_1"]) == (
        "RUNNING", timedelta(seconds=120), 100)


@pytest.mark.parametrize("limit", [0, -1, 101, 1.5, True, None])
def test_recovery_batch_is_1_to_100(limit):
    with pytest.raises(ValueError):
        repo.expired_leases_statement(lease=LEASE_DURATION, limit=limit)


@pytest.mark.parametrize("lease", [timedelta(0), timedelta(seconds=-1)])
def test_recovery_lease_must_be_positive(lease):
    with pytest.raises(ValueError):
        repo.expired_leases_statement(lease=lease, limit=1)


def test_recovery_guard_rechecks_status_token_and_expiry():
    from sqlalchemy import update

    from backend.database.models.job import Job
    statement = update(Job).where(*repo._recovery_guard(7, "tok", LEASE_DURATION)).values(
        locked_at=None)
    text, params = compiled(statement)
    assert "jobs.id = %(id_1)s::BIGINT AND jobs.status = %(status_1)s::VARCHAR AND " \
           "jobs.locked_by = %(locked_by_1)s::VARCHAR AND jobs.locked_at < now() - " \
           "%(lease_check)s" in text
    assert (params["locked_by_1"], params["lease_check"]) == ("tok", timedelta(seconds=120))


class FakeSession:
    """Records statements; the SELECT returns `rows`, each UPDATE returns `updated`."""

    def __init__(self, rows, updated):
        self.rows, self.updated, self.statements = rows, list(updated), []

    def execute(self, statement):
        self.statements.append(statement)
        return type("R", (), {"all": lambda _self: self.rows})()

    def scalars(self, statement):
        self.statements.append(statement)
        value = self.updated.pop(0)
        return type("S", (), {"one_or_none": lambda _self: value})()


def row(id_, retry_count, max_retries=3, token="old"):
    return type("Row", (), dict(id=id_, public_id=f"pub-{id_}", locked_by=token,
                                retry_count=retry_count, max_retries=max_retries))()


def test_recovery_decides_per_row_and_reports_only_rows_it_changed():
    session = FakeSession([row(1, 0), row(2, 3), row(3, 1)], updated=[1, 3, None])
    recovered = repo.recover_expired_jobs(session, lease=LEASE_DURATION, rng=lambda: 0.5)
    assert [(r.id, r.status, r.retry_count) for r in recovered] == [
        (1, "QUEUED", 1), (2, "FAILED", 3)]  # row 3: guard matched nothing -> not reported
    updates = [compiled(s) for s in session.statements[1:]]
    queued_text, queued = updates[0]
    assert queued["status"] == "QUEUED" and "retry_count=(jobs.retry_count +" in queued_text
    assert queued["error_code"] == "lease_expired" and queued["completed_at"] is None
    assert queued["delay"] == timedelta(seconds=30)  # backoff for retry_count 0, rng midpoint
    failed_text, failed = updates[1]
    assert failed["status"] == "FAILED" and "retry_count=" not in failed_text
    assert "completed_at=now()" in failed_text and failed["error_code"] == "lease_expired"
    for text, params in updates:
        assert params["locked_at"] is None and params["locked_by"] is None
        assert "started_at=" not in text and "result=" not in text
        assert "previous holder old" in params["error_message"]
