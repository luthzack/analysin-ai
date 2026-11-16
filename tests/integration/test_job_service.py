"""T6.1: job repository and service on PostgreSQL (rolled back after each test)."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from backend.database.models.analysis import Analysis
from backend.database.models.job import Job
from backend.database.repositories.job_repository import (
    get_job_by_idempotency_key,
    get_job_by_public_id,
    insert_job_if_absent,
)
from backend.jobs.payload import (
    AnalysisJobRequest,
    IdempotencyKeyRequiredError,
    InvalidIdempotencyKeyError,
    canonical_payload,
)
from backend.jobs.policy import JobStatus
from backend.jobs.service import (
    IdempotencyConflictError,
    JobCancelledError,
    JobFailedError,
    JobNotFinishedError,
    JobNotFoundError,
    create_analysis_job,
    get_analysis_job,
    get_analysis_job_result,
)

pytestmark = pytest.mark.integration


def request(**overrides):
    return AnalysisJobRequest.model_validate(
        {"exchange": "BINANCE", "symbol": "BTCUSDT", "interval": "1h", **overrides})


def jobs_with_key(session, key):
    return session.scalar(select(func.count()).select_from(Job)
                          .where(Job.idempotency_key == key))


# --- repository -------------------------------------------------------------------------

def test_insert_if_absent_inserts_once_then_returns_none(db_session):
    first = insert_job_if_absent(db_session, idempotency_key="repo-1",
                                 job_type="MARKET_ANALYSIS", payload={"a": 1})
    assert first is not None and first.public_id is not None and first.status == "QUEUED"
    again = insert_job_if_absent(db_session, idempotency_key="repo-1",
                                 job_type="MARKET_ANALYSIS", payload={"a": 2})
    assert again is None
    assert get_job_by_idempotency_key(db_session, "repo-1").payload == {"a": 1}
    assert get_job_by_public_id(db_session, first.public_id).id == first.id
    assert get_job_by_public_id(db_session, uuid.uuid4()) is None


def test_other_constraint_violations_are_not_suppressed(db_session):
    with pytest.raises(IntegrityError, match="ck_jobs_payload_object"):
        with db_session.begin_nested():
            insert_job_if_absent(db_session, idempotency_key="repo-2",
                                 job_type="MARKET_ANALYSIS", payload=[1, 2])
    with pytest.raises(IntegrityError, match="ck_jobs_idempotency_key_format"):
        with db_session.begin_nested():
            insert_job_if_absent(db_session, idempotency_key="bad key",
                                 job_type="MARKET_ANALYSIS", payload={})


def test_public_id_conflict_is_not_suppressed(db_session):
    existing = insert_job_if_absent(db_session, idempotency_key="repo-3",
                                    job_type="MARKET_ANALYSIS", payload={})
    with pytest.raises(IntegrityError, match="uq_jobs_public_id"):
        with db_session.begin_nested():
            db_session.add(Job(public_id=existing.public_id, idempotency_key="repo-4",
                               payload={}))
            db_session.flush()


# --- creation ---------------------------------------------------------------------------

def test_session_isolation_is_read_committed(db_session):
    assert db_session.scalar(text("SHOW transaction_isolation")) == "read committed"


def test_new_job_has_the_database_defaults(db_session):
    analyses_before = db_session.scalar(select(func.count()).select_from(Analysis))
    creation = create_analysis_job(db_session, request(), "svc-new")
    assert creation.created is True and creation.job.status is JobStatus.QUEUED

    job = get_job_by_idempotency_key(db_session, "svc-new")
    assert job.public_id == creation.job.public_id
    assert (job.job_type, job.status) == ("MARKET_ANALYSIS", "QUEUED")
    assert job.analysis_id is None and job.result is None
    assert job.error_code is None and job.error_message is None
    assert job.locked_at is None and job.locked_by is None
    assert job.started_at is None and job.completed_at is None
    assert job.payload == canonical_payload(request())
    defaults = dict(db_session.execute(text(
        "SELECT column_name, column_default FROM information_schema.columns "
        "WHERE table_name = 'jobs' AND column_name IN "
        "('priority', 'retry_count', 'max_retries')")).all())
    assert (str(job.priority), str(job.retry_count), str(job.max_retries)) == (
        defaults["priority"], defaults["retry_count"], defaults["max_retries"])
    assert job.run_after is not None and job.created_at is not None
    assert db_session.scalar(select(func.count()).select_from(Analysis)) == analyses_before


def test_same_key_same_payload_replays(db_session):
    first = create_analysis_job(db_session, request(until="2026-01-01T07:00:00+07:00"), "svc-r")
    replay = create_analysis_job(db_session, request(until="2026-01-01T00:00:00Z"), "svc-r")
    assert first.created is True and replay.created is False
    assert replay.job.public_id == first.job.public_id
    assert jobs_with_key(db_session, "svc-r") == 1


def test_same_key_different_payload_conflicts_and_leaves_the_job_unchanged(db_session):
    first = create_analysis_job(db_session, request(), "svc-c")
    stored = get_job_by_idempotency_key(db_session, "svc-c")
    before = (stored.payload, stored.status, stored.public_id, stored.created_at)
    for different in (request(lookback=301), request(interval="4h"), request(include_open=True),
                      request(exchange="OKX", symbol="BTC-USDT")):
        with pytest.raises(IdempotencyConflictError):
            create_analysis_job(db_session, different, "svc-c")
    db_session.expire_all()
    stored = get_job_by_idempotency_key(db_session, "svc-c")
    assert (stored.payload, stored.status, stored.public_id, stored.created_at) == before
    assert stored.public_id == first.job.public_id and jobs_with_key(db_session, "svc-c") == 1


def test_different_keys_create_different_jobs(db_session):
    a = create_analysis_job(db_session, request(), "svc-k1")
    b = create_analysis_job(db_session, request(), "svc-k2")
    assert a.created and b.created and a.job.public_id != b.job.public_id


@pytest.mark.parametrize("key, error", [(None, IdempotencyKeyRequiredError),
                                        ("", IdempotencyKeyRequiredError),
                                        ("bad key", InvalidIdempotencyKeyError)])
def test_invalid_keys_write_nothing(db_session, key, error):
    before = db_session.scalar(select(func.count()).select_from(Job))
    with pytest.raises(error):
        create_analysis_job(db_session, request(), key)
    assert db_session.scalar(select(func.count()).select_from(Job)) == before


# --- status and result ------------------------------------------------------------------

@pytest.mark.parametrize("job_id", ["00000000-0000-0000-0000-000000000000", "not-a-uuid", "",
                                    "1", "x" * 500])
def test_unknown_or_malformed_ids_are_not_found(db_session, job_id):
    with pytest.raises(JobNotFoundError):
        get_analysis_job(db_session, job_id)
    with pytest.raises(JobNotFoundError):
        get_analysis_job_result(db_session, job_id)


def _set_state(session, key, **values):
    job = get_job_by_idempotency_key(session, key)
    for name, value in values.items():
        setattr(job, name, value)
    session.flush()
    return str(job.public_id)


def test_result_is_returned_only_for_succeeded_jobs(db_session):
    now = datetime.now(UTC)
    for key in ("st-q", "st-r", "st-f", "st-c", "st-s"):
        create_analysis_job(db_session, request(), key)
    ids = {
        "QUEUED": _set_state(db_session, "st-q"),
        "RUNNING": _set_state(db_session, "st-r", status="RUNNING", started_at=now,
                              locked_at=now, locked_by="worker-1"),
        "FAILED": _set_state(db_session, "st-f", status="FAILED", completed_at=now,
                             error_code="upstream_error", error_message="TimeoutError: secret"),
        "CANCELLED": _set_state(db_session, "st-c", status="CANCELLED", completed_at=now),
        "SUCCEEDED": _set_state(db_session, "st-s", status="SUCCEEDED", result={"trend": "up"},
                                started_at=now - timedelta(seconds=5), completed_at=now),
    }
    for status, job_id in ids.items():
        assert get_analysis_job(db_session, job_id).status == status

    for status in ("QUEUED", "RUNNING"):
        with pytest.raises(JobNotFinishedError):
            get_analysis_job_result(db_session, ids[status])
    with pytest.raises(JobFailedError) as failed:
        get_analysis_job_result(db_session, ids["FAILED"])
    assert failed.value.error_code == "upstream_error" and "secret" not in str(failed.value)
    with pytest.raises(JobCancelledError):
        get_analysis_job_result(db_session, ids["CANCELLED"])
    assert get_analysis_job_result(db_session, ids["SUCCEEDED"]).result == {"trend": "up"}
