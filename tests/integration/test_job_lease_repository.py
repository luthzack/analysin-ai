"""T6.5 step 2: requeue, heartbeat and lease recovery on PostgreSQL (rolled back).

Runs inside the always-rolled-back outer transaction of `db_connection`, so
nothing is committed. `now()` is constant inside it, which makes the database
clock exact here: leases are expired by backdating `locked_at` relative to it,
never by waiting. Cross-connection behaviour (SKIP LOCKED between recoveries,
heartbeat-versus-recovery races) is in test_job_recovery_concurrency.py.
"""

from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.database.models.job import Job
from backend.database.repositories.job_repository import (
    claim_next_job,
    complete_job,
    fail_job,
    heartbeat_job,
    recover_expired_jobs,
    requeue_job,
)
from backend.jobs.payload import AnalysisJobRequest, canonical_payload
from backend.jobs.policy import LEASE_DURATION, RetryPolicy

pytestmark = pytest.mark.integration

PAYLOAD = canonical_payload(AnalysisJobRequest.model_validate(
    {"exchange": "BINANCE", "symbol": "T65LEASEUSDT", "interval": "1h"}))
NO_JITTER = RetryPolicy(jitter_ratio=0)
LEASE = LEASE_DURATION
RESULT = {"result_schema_version": 1, "as_of": "2026-01-01T00:00:00Z", "candle_count": 1,
          "snapshot": {}, "evidence": {}, "warnings": []}


@pytest.fixture
def now(db_session):
    return db_session.scalar(text("SELECT now()"))


@pytest.fixture(autouse=True)
def no_foreign_jobs(db_session):
    """Recovery and claims take any matching job: refuse to run beside committed ones."""
    busy = db_session.scalar(text(
        "SELECT count(*) FROM jobs WHERE status IN ('QUEUED', 'RUNNING')"))
    assert busy == 0, f"{busy} committed QUEUED/RUNNING job(s) in the test database"


def running(session, now, key, *, token="tok", age=timedelta(0), retry_count=0, max_retries=3,
            started=None, **values):
    """A RUNNING job whose lease was last renewed `age` ago (database clock)."""
    job = Job(idempotency_key=key, payload=PAYLOAD, status="RUNNING", locked_by=token,
              locked_at=now - age, started_at=started or now - age - timedelta(minutes=1),
              retry_count=retry_count, max_retries=max_retries, **values)
    session.add(job)
    session.flush()
    return job


def reload(session, job_id):
    session.expire_all()
    return session.get(Job, job_id)


def snapshot(job):
    return {c: getattr(job, c) for c in (
        "status", "retry_count", "run_after", "locked_at", "locked_by", "started_at",
        "completed_at", "error_code", "error_message", "result", "analysis_id")}


# --- requeue --------------------------------------------------------------------------

def test_requeue_moves_the_job_back_to_the_queue(db_session, now):
    job = running(db_session, now, "rq-1", retry_count=1)
    started = job.started_at
    assert requeue_job(db_session, job_id=job.id, locked_by="tok", delay=timedelta(seconds=90),
                       error_code="database_unavailable",
                       error_message="OperationalError (SQLSTATE 08006); see worker log") is True
    stored = reload(db_session, job.id)
    assert (stored.status, stored.retry_count) == ("QUEUED", 2)  # +1 exactly
    assert stored.run_after == now + timedelta(seconds=90)  # database clock + delay
    assert (stored.locked_at, stored.locked_by, stored.completed_at) == (None, None, None)
    assert stored.started_at == started  # first start kept
    assert (stored.error_code, stored.error_message) == (
        "database_unavailable", "OperationalError (SQLSTATE 08006); see worker log")
    assert (stored.result, stored.analysis_id) == (None, None)


def test_a_requeued_job_is_claimed_again_after_its_delay_and_keeps_started_at(db_session, now):
    job = running(db_session, now, "rq-cycle")
    started = job.started_at
    assert requeue_job(db_session, job_id=job.id, locked_by="tok", delay=timedelta(seconds=30),
                       error_code="upstream_unavailable", error_message="x")
    assert claim_next_job(db_session, locked_by="tok-2") is None  # run_after = now + 30 s
    assert requeue_job(db_session, job_id=job.id, locked_by="tok-2", delay=timedelta(0),
                       error_code="x", error_message="x") is False  # not RUNNING
    db_session.execute(text("UPDATE jobs SET run_after = now() WHERE id = :i"), {"i": job.id})
    claimed = claim_next_job(db_session, locked_by="tok-2")
    assert claimed.id == job.id and claimed.started_at == started
    assert claimed.error_code == "upstream_unavailable"  # kept until the outcome (J-1)
    assert complete_job(db_session, job_id=job.id, locked_by="tok-2", result=RESULT)
    stored = reload(db_session, job.id)
    assert (stored.status, stored.retry_count, stored.error_code, stored.error_message) == (
        "SUCCEEDED", 1, None, None)


def test_requeue_with_a_stale_token_changes_nothing(db_session, now):
    job = running(db_session, now, "rq-stale")
    before = snapshot(job)
    assert requeue_job(db_session, job_id=job.id, locked_by="other", delay=timedelta(0),
                       error_code="x", error_message="x") is False
    assert snapshot(reload(db_session, job.id)) == before


def test_requeue_with_an_exhausted_budget_is_rejected_by_the_database(db_session, now):
    job = running(db_session, now, "rq-exhausted", retry_count=3, max_retries=3)
    before = snapshot(job)
    with pytest.raises(IntegrityError, match="ck_jobs_retries"):
        with db_session.begin_nested():
            requeue_job(db_session, job_id=job.id, locked_by="tok", delay=timedelta(0),
                        error_code="x", error_message="x")
    assert snapshot(reload(db_session, job.id)) == before


# --- heartbeat -------------------------------------------------------------------------

def test_heartbeat_renews_the_lease_for_the_holder_only(db_session, now):
    job = running(db_session, now, "hb-1", age=timedelta(seconds=100))
    assert heartbeat_job(db_session, job_id=job.id, locked_by="other") is False
    assert reload(db_session, job.id).locked_at == now - timedelta(seconds=100)
    assert heartbeat_job(db_session, job_id=job.id, locked_by="tok") is True
    stored = reload(db_session, job.id)
    assert stored.locked_at == now and stored.locked_by == "tok"
    assert (stored.status, stored.retry_count, stored.started_at) == (
        "RUNNING", 0, job.started_at)


def test_heartbeat_after_finalisation_reports_ownership_lost(db_session, now):
    job = running(db_session, now, "hb-done")
    assert complete_job(db_session, job_id=job.id, locked_by="tok", result=RESULT)
    assert heartbeat_job(db_session, job_id=job.id, locked_by="tok") is False
    assert reload(db_session, job.id).locked_at is None


def test_a_renewed_lease_is_not_recovered(db_session, now):
    job = running(db_session, now, "hb-renewed", age=timedelta(minutes=10))
    assert heartbeat_job(db_session, job_id=job.id, locked_by="tok")
    assert recover_expired_jobs(db_session, lease=LEASE) == []
    assert reload(db_session, job.id).status == "RUNNING"


# --- recovery --------------------------------------------------------------------------

def test_recovery_requeues_an_expired_job_once(db_session, now):
    job = running(db_session, now, "rc-1", age=timedelta(minutes=10), retry_count=1,
                  token="host:1:dead")
    started = job.started_at
    [recovered] = recover_expired_jobs(db_session, lease=LEASE, policy=NO_JITTER)
    assert (recovered.id, recovered.status, recovered.retry_count, recovered.previous_holder) == (
        job.id, "QUEUED", 2, "host:1:dead")
    stored = reload(db_session, job.id)
    assert (stored.status, stored.retry_count) == ("QUEUED", 2)
    assert stored.run_after == now + timedelta(seconds=60)  # backoff for retry_count 1
    assert (stored.locked_at, stored.locked_by, stored.completed_at) == (None, None, None)
    assert stored.started_at == started
    assert stored.error_code == "lease_expired" and "host:1:dead" in stored.error_message
    assert recover_expired_jobs(db_session, lease=LEASE) == []  # idempotent
    assert reload(db_session, job.id).retry_count == 2


def test_recovery_fails_an_expired_job_whose_budget_is_exhausted(db_session, now):
    job = running(db_session, now, "rc-exhausted", age=timedelta(minutes=10), retry_count=3)
    [recovered] = recover_expired_jobs(db_session, lease=LEASE)
    assert (recovered.status, recovered.retry_count) == ("FAILED", 3)
    stored = reload(db_session, job.id)
    assert (stored.status, stored.retry_count, stored.completed_at) == ("FAILED", 3, now)
    assert (stored.locked_at, stored.locked_by, stored.result) == (None, None, None)
    assert stored.error_code == "lease_expired" and stored.started_at == job.started_at


def test_only_leases_older_than_the_lease_duration_are_recovered(db_session, now):
    expired = running(db_session, now, "rc-old", age=LEASE + timedelta(microseconds=1))
    boundary = running(db_session, now, "rc-boundary", age=LEASE)  # not older: kept
    fresh = running(db_session, now, "rc-fresh", age=timedelta(seconds=5))
    assert [r.id for r in recover_expired_jobs(db_session, lease=LEASE)] == [expired.id]
    assert reload(db_session, boundary.id).status == "RUNNING"
    assert reload(db_session, fresh.id).status == "RUNNING"


def test_recovery_ignores_jobs_that_are_not_running(db_session, now):
    old = now - timedelta(hours=1)
    rows = [Job(idempotency_key="rc-q", payload=PAYLOAD, run_after=old),
            Job(idempotency_key="rc-s", payload=PAYLOAD, status="SUCCEEDED", result=RESULT,
                started_at=old, completed_at=old),
            Job(idempotency_key="rc-f", payload=PAYLOAD, status="FAILED", error_code="x",
                error_message="x", completed_at=old),
            Job(idempotency_key="rc-c", payload=PAYLOAD, status="CANCELLED", completed_at=old)]
    db_session.add_all(rows)
    db_session.flush()
    before = [snapshot(r) for r in rows]
    assert recover_expired_jobs(db_session, lease=LEASE) == []
    assert [snapshot(reload(db_session, r.id)) for r in rows] == before


def test_recovery_is_oldest_lease_first_and_bounded(db_session, now):
    jobs = [running(db_session, now, f"rc-batch-{i}", age=timedelta(minutes=age))
            for i, age in enumerate([5, 30, 10, 30, 20])]
    first = recover_expired_jobs(db_session, lease=LEASE, limit=2)
    # oldest locked_at first; equal locked_at by id
    assert [r.id for r in first] == [jobs[1].id, jobs[3].id]
    second = recover_expired_jobs(db_session, lease=LEASE, limit=2)
    assert [r.id for r in second] == [jobs[4].id, jobs[2].id]
    assert [r.id for r in recover_expired_jobs(db_session, lease=LEASE, limit=100)] == [jobs[0].id]
    assert all(reload(db_session, j.id).retry_count == 1 for j in jobs)  # exactly once each


def test_stale_holder_cannot_write_after_recovery_and_reclaim(db_session, now):
    job = running(db_session, now, "rc-stale", age=timedelta(minutes=10), token="token-A")
    recover_expired_jobs(db_session, lease=LEASE)
    db_session.execute(text("UPDATE jobs SET run_after = now() WHERE id = :i"), {"i": job.id})
    assert claim_next_job(db_session, locked_by="token-B").id == job.id

    # A resumes after its lease was recovered and the job claimed again by B:
    assert complete_job(db_session, job_id=job.id, locked_by="token-A", result=RESULT) is False
    assert fail_job(db_session, job_id=job.id, locked_by="token-A", error_code="x",
                    error_message="x") is False
    assert requeue_job(db_session, job_id=job.id, locked_by="token-A", delay=timedelta(0),
                       error_code="x", error_message="x") is False
    assert heartbeat_job(db_session, job_id=job.id, locked_by="token-A") is False
    stored = reload(db_session, job.id)
    assert (stored.status, stored.locked_by, stored.retry_count) == ("RUNNING", "token-B", 1)

    assert heartbeat_job(db_session, job_id=job.id, locked_by="token-B") is True
    assert complete_job(db_session, job_id=job.id, locked_by="token-B", result=RESULT) is True
