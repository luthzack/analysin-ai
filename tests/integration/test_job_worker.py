"""T6.2: claiming, guarded finalisation and run_once on PostgreSQL (rolled back).

Every test runs inside the outer transaction of `db_connection` that is always
rolled back, so nothing is committed. All sessions share one connection: these
tests prove the SQL (ordering, eligibility, CHECK-consistent transitions, the
fencing guard, the end-to-end worker path), not cross-connection locking,
which tests/integration/test_job_claim_concurrency.py covers with real commits.

Inside one transaction `now()` is constant, so `run_after` is set explicitly
wherever the order matters.
"""

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from backend.database.candle_store import PostgresCandleStore
from backend.database.models.job import Job
from backend.database.repositories.job_repository import (
    claim_next_job,
    complete_job,
    fail_job,
)
from backend.exchanges.base import MarketType
from backend.ingestion.sync import MarketRef
from backend.jobs import worker
from backend.jobs.payload import AnalysisJobRequest, canonical_payload
from backend.jobs.service import create_analysis_job
from backend.jobs.worker import Outcome
from backend.market.candles import Candle
from backend.services.market_analysis import analyze_market

pytestmark = pytest.mark.integration

T0 = datetime(2026, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)
SYMBOL = "T62WORKERUSDT"  # not a real market: no stored candles can collide
MARKET = MarketRef("BINANCE", MarketType.SPOT, SYMBOL)
REQUEST = {"exchange": "BINANCE", "symbol": SYMBOL, "interval": "1h", "lookback": 60,
           "until": (T0 + 80 * H).isoformat()}
PAYLOAD = canonical_payload(AnalysisJobRequest.model_validate(REQUEST))
RESULT = {"result_schema_version": 1, "as_of": "2026-01-01T00:00:00Z", "candle_count": 1,
          "snapshot": {}, "evidence": {}, "warnings": []}


@pytest.fixture
def now(db_session):
    return db_session.scalar(text("SELECT now()"))


@pytest.fixture(autouse=True)
def no_foreign_due_jobs(db_session):
    """Claims take any due job: refuse to run if committed due jobs already exist."""
    due = db_session.scalar(text(
        "SELECT count(*) FROM jobs WHERE status = 'QUEUED' AND run_after <= now()"))
    assert due == 0, f"{due} due QUEUED job(s) already in the test database; not claiming"


def add(session, key, **values):
    job = Job(idempotency_key=key, **{"payload": PAYLOAD, **values})
    session.add(job)
    session.flush()
    return job


def row(session, job_id):
    session.expire_all()
    return session.get(Job, job_id)


# --- claiming ---------------------------------------------------------------------------

def test_claim_moves_one_due_job_to_running(db_session, now):
    job = add(db_session, "w-1", run_after=now - H)
    claimed = claim_next_job(db_session, locked_by="tok-1")
    assert claimed is not None and claimed.id == job.id
    stored = row(db_session, job.id)
    assert (stored.status, stored.locked_by) == ("RUNNING", "tok-1")
    assert stored.locked_at == stored.started_at == now  # both from the database clock
    assert stored.completed_at is None and stored.result is None
    assert (stored.retry_count, stored.error_code, stored.analysis_id) == (0, None, None)
    assert claim_next_job(db_session, locked_by="tok-2") is None


def test_claim_returns_current_values_for_an_already_loaded_job(db_session, now):
    job = add(db_session, "w-loaded", run_after=now - H)
    claimed = claim_next_job(db_session, locked_by="tok")
    assert claimed is job and job.status == "RUNNING" and job.locked_by == "tok"


def test_future_jobs_are_not_claimed(db_session, now):
    add(db_session, "w-future", run_after=now + timedelta(seconds=1))
    assert claim_next_job(db_session, locked_by="tok") is None


def test_job_due_exactly_now_is_claimed(db_session, now):
    job = add(db_session, "w-now", run_after=now)
    assert claim_next_job(db_session, locked_by="tok").id == job.id


def test_claim_order_priority_then_run_after_then_id(db_session, now):
    low_oldest = add(db_session, "w-low", priority=9, run_after=now - 10 * H)
    mid = add(db_session, "w-mid", priority=5, run_after=now - 5 * H)
    high_late = add(db_session, "w-high-late", priority=1, run_after=now - H)
    high_tie_a = add(db_session, "w-high-a", priority=1, run_after=now - 2 * H)
    high_tie_b = add(db_session, "w-high-b", priority=1, run_after=now - 2 * H)
    assert high_tie_a.id < high_tie_b.id
    order = [claim_next_job(db_session, locked_by=f"t{i}").id for i in range(5)]
    assert order == [high_tie_a.id, high_tie_b.id, high_late.id, mid.id, low_oldest.id]
    assert claim_next_job(db_session, locked_by="t5") is None


@pytest.mark.parametrize("status, values", [
    ("RUNNING", {"locked_by": "other", "started_at": True, "locked_at": True}),
    ("SUCCEEDED", {"result": RESULT, "started_at": True, "completed_at": True}),
    ("FAILED", {"error_code": "analysis_failed", "error_message": "x", "completed_at": True}),
    ("CANCELLED", {"completed_at": True}),
])
def test_jobs_that_are_not_queued_are_never_claimed(db_session, now, status, values):
    values = {k: (now - H if v is True else v) for k, v in values.items()}
    job = add(db_session, f"w-{status.lower()}", status=status, run_after=now - 2 * H, **values)
    assert claim_next_job(db_session, locked_by="tok") is None
    assert row(db_session, job.id).status == status


def test_a_requeued_job_keeps_its_first_started_at(db_session, now):
    first_start = now - 3 * H
    job = add(db_session, "w-requeued", run_after=now - H, started_at=first_start)
    claim_next_job(db_session, locked_by="tok")
    stored = row(db_session, job.id)
    assert stored.started_at == first_start and stored.locked_at == now


def test_rolled_back_claim_leaves_no_trace(db_session, now):
    job = add(db_session, "w-rollback", run_after=now - H)
    savepoint = db_session.begin_nested()
    assert claim_next_job(db_session, locked_by="tok").id == job.id
    savepoint.rollback()
    stored = row(db_session, job.id)
    assert (stored.status, stored.locked_at, stored.locked_by, stored.started_at) == (
        "QUEUED", None, None, None)
    assert claim_next_job(db_session, locked_by="tok-2").id == job.id


# --- guarded finalisation ---------------------------------------------------------------

def claimed(db_session, now, key, token="tok"):
    job = add(db_session, key, run_after=now - H)
    assert claim_next_job(db_session, locked_by=token).id == job.id
    return job.id


def test_complete_stores_the_result_and_clears_the_lease(db_session, now):
    job_id = claimed(db_session, now, "w-complete")
    assert complete_job(db_session, job_id=job_id, locked_by="tok", result=RESULT) is True
    stored = row(db_session, job_id)
    assert (stored.status, stored.result, stored.completed_at) == ("SUCCEEDED", RESULT, now)
    assert (stored.locked_at, stored.locked_by) == (None, None)
    assert (stored.error_code, stored.error_message, stored.analysis_id) == (None, None, None)
    assert stored.retry_count == 0 and stored.started_at == now
    assert db_session.scalar(text("SELECT jsonb_typeof(result) FROM jobs WHERE id = :i"),
                             {"i": job_id}) == "object"


def test_complete_clears_error_fields_left_by_an_earlier_attempt(db_session, now):
    """A RUNNING job may carry an earlier attempt's error once T6.5 requeues failures;
    SUCCEEDED must not keep it (ck_jobs_success_no_error)."""
    job = add(db_session, "w-stale-error", status="RUNNING", run_after=now - 2 * H,
              started_at=now - H, locked_at=now - H, locked_by="tok-stale", retry_count=2,
              error_code="analysis_failed", error_message="ValidationError: earlier attempt")
    assert complete_job(db_session, job_id=job.id, locked_by="tok-stale", result=RESULT) is True
    stored = row(db_session, job.id)
    assert (stored.status, stored.result) == ("SUCCEEDED", RESULT)
    assert (stored.error_code, stored.error_message) == (None, None)
    assert (stored.locked_at, stored.locked_by) == (None, None)
    assert stored.retry_count == 2 and stored.analysis_id is None
    assert stored.completed_at == now and stored.started_at == now - H


def test_fail_records_the_error_and_clears_the_lease(db_session, now):
    job_id = claimed(db_session, now, "w-fail")
    assert fail_job(db_session, job_id=job_id, locked_by="tok", error_code="analysis_failed",
                    error_message="ValidationError: No closed candles") is True
    stored = row(db_session, job_id)
    assert (stored.status, stored.error_code, stored.error_message) == (
        "FAILED", "analysis_failed", "ValidationError: No closed candles")
    assert stored.completed_at == now and stored.result is None and stored.analysis_id is None
    assert (stored.locked_at, stored.locked_by, stored.retry_count) == (None, None, 0)


def test_finalising_with_the_wrong_token_changes_nothing(db_session, now):
    job_id = claimed(db_session, now, "w-wrong-token")
    assert complete_job(db_session, job_id=job_id, locked_by="other", result=RESULT) is False
    assert fail_job(db_session, job_id=job_id, locked_by="other", error_code="x",
                    error_message="x") is False
    stored = row(db_session, job_id)
    assert (stored.status, stored.locked_by, stored.result, stored.error_code) == (
        "RUNNING", "tok", None, None)


def test_finalising_a_job_that_is_no_longer_running_changes_nothing(db_session, now):
    job_id = claimed(db_session, now, "w-done-twice")
    assert complete_job(db_session, job_id=job_id, locked_by="tok", result=RESULT) is True
    assert complete_job(db_session, job_id=job_id, locked_by="tok", result={"other": 1}) is False
    assert fail_job(db_session, job_id=job_id, locked_by="tok", error_code="x",
                    error_message="x") is False
    assert row(db_session, job_id).result == RESULT


def _reclaim(db_session, job_id):
    """Simulate the future lease recovery (T6.5): RUNNING -> QUEUED, lease cleared."""
    db_session.execute(text("UPDATE jobs SET status = 'QUEUED', locked_at = NULL, "
                            "locked_by = NULL WHERE id = :i AND status = 'RUNNING'"),
                       {"i": job_id})


def test_stale_worker_cannot_overwrite_the_new_lease_holder(db_session, now):
    job_id = claimed(db_session, now, "w-fencing", token="token-A")
    _reclaim(db_session, job_id)
    assert claim_next_job(db_session, locked_by="token-B").id == job_id

    # A finishes late: both of its finalisations hit 0 rows while B holds the lease.
    assert complete_job(db_session, job_id=job_id, locked_by="token-A",
                        result={**RESULT, "candle_count": 111}) is False
    assert fail_job(db_session, job_id=job_id, locked_by="token-A", error_code="analysis_failed",
                    error_message="late") is False
    assert row(db_session, job_id).locked_by == "token-B"

    b_result = {**RESULT, "candle_count": 222}
    assert complete_job(db_session, job_id=job_id, locked_by="token-B", result=b_result) is True
    # ...and A still cannot overwrite B's result afterwards.
    assert complete_job(db_session, job_id=job_id, locked_by="token-A", result=RESULT) is False
    stored = row(db_session, job_id)
    assert (stored.status, stored.result, stored.error_code) == ("SUCCEEDED", b_result, None)


# --- run_once end to end ----------------------------------------------------------------

def _candle(i, price):
    p = Decimal(str(round(price, 6)))
    t = T0 + i * H
    return Candle(t, t + H - timedelta(milliseconds=1), p, p * Decimal("1.002"),
                  p * Decimal("0.998"), p, Decimal("1.5"), p, None, True)


@pytest.fixture
def seeded(db_session_factory):
    candles = [_candle(i, 100 * 1.01**i + 3 * math.sin(i)) for i in range(100)]
    assert PostgresCandleStore(db_session_factory).upsert(MARKET, "1h", candles) == 100


def submit(db_session_factory, key, **overrides):
    request = AnalysisJobRequest.model_validate({**REQUEST, **overrides})
    with db_session_factory() as session:
        return create_analysis_job(session, request, key).job.public_id


def stored(db_session_factory, public_id):
    with db_session_factory() as session:
        job = session.scalar(select(Job).where(Job.public_id == public_id))
        return job, session.scalar(
            text("SELECT jsonb_typeof(result) FROM jobs WHERE id = :i"), {"i": job.id})


def test_run_once_analyses_stored_candles_and_stores_the_result(db_session_factory, seeded):
    public_id = submit(db_session_factory, "w-e2e")
    outcome = worker.run_once(db_session_factory, "test-worker")
    assert outcome == worker.RunResult(Outcome.SUCCEEDED, public_id)

    job, result_type = stored(db_session_factory, public_id)
    assert job.status == "SUCCEEDED" and result_type == "object"
    assert job.analysis_id is None and job.retry_count == 0
    assert (job.locked_at, job.locked_by, job.error_code, job.error_message) == (
        None, None, None, None)
    assert job.started_at is not None and job.completed_at >= job.started_at
    result = job.result
    assert result["result_schema_version"] == 1
    assert result["as_of"] == "2026-01-04T08:00:00Z"  # until = T0 + 80 h: candles 20..79
    assert result["candle_count"] == 60
    assert result["snapshot"]["symbol"] == SYMBOL and result["evidence"]["exchange"] == "BINANCE"
    expected = analyze_market(
        worker.PostgresCandleReader(db_session_factory), MARKET, "1h", lookback=60,
        until=T0 + 80 * H)
    assert result == worker.report_to_result(expected)  # exactly the pipeline's report

    assert worker.run_once(db_session_factory, "test-worker").outcome is Outcome.IDLE


def test_run_once_without_candles_fails_terminally(db_session_factory):
    public_id = submit(db_session_factory, "w-no-candles")
    outcome = worker.run_once(db_session_factory, "test-worker")
    assert (outcome.outcome, outcome.error_code) == (Outcome.FAILED, "analysis_failed")
    job, _ = stored(db_session_factory, public_id)
    assert (job.status, job.error_code, job.result, job.locked_by) == (
        "FAILED", "analysis_failed", None, None)
    assert "No closed candles" in job.error_message and job.completed_at is not None


def test_run_once_fails_an_invalid_stored_payload(db_session, db_session_factory):
    job = add(db_session, "w-bad-payload", payload={**PAYLOAD, "schema_version": 2})
    db_session.commit()  # releases the savepoint; the outer transaction still rolls back
    outcome = worker.run_once(db_session_factory, "test-worker",
                              analyze=pytest.fail)  # never reached
    assert outcome.error_code == "invalid_payload"
    stored_job = row(db_session, job.id)
    assert stored_job.status == "FAILED" and "schema_version 2" in stored_job.error_message
    assert stored_job.payload == {**PAYLOAD, "schema_version": 2}  # never modified


def test_run_once_fails_an_unserialisable_result(db_session_factory, seeded):
    public_id = submit(db_session_factory, "w-nan")

    def nan_analysis(*args, **kwargs):
        report = analyze_market(*args, **kwargs)
        snapshot = type(report.snapshot)(**{**report.snapshot.__dict__, "rsi": math.nan})
        return type(report)(**{**report.__dict__, "snapshot": snapshot})

    outcome = worker.run_once(db_session_factory, "test-worker", analyze=nan_analysis)
    assert outcome.error_code == "result_serialization_error"
    job, _ = stored(db_session_factory, public_id)
    assert job.status == "FAILED" and job.result is None and "non-finite" in job.error_message


def test_run_once_fails_a_result_containing_nul(db_session_factory, seeded):
    """NUL is rejected by the serializer, so the job is FAILED (stored), not left
    RUNNING by a database error on the JSONB write."""
    public_id = submit(db_session_factory, "w-nul")

    def nul_analysis(*args, **kwargs):
        report = analyze_market(*args, **kwargs)
        return type(report)(**{**report.__dict__, "warnings": ["bad\x00warning"]})

    outcome = worker.run_once(db_session_factory, "test-worker", analyze=nul_analysis)
    assert (outcome.outcome, outcome.error_code) == (Outcome.FAILED, "result_serialization_error")
    job, _ = stored(db_session_factory, public_id)
    assert (job.status, job.error_code, job.result) == (
        "FAILED", "result_serialization_error", None)
    assert "NUL" in job.error_message and "\x00" not in job.error_message


def test_database_error_on_completion_leaves_the_job_running(db_session_factory, seeded,
                                                              monkeypatch):
    public_id = submit(db_session_factory, "w-db-down")

    def unavailable(*args, **kwargs):
        raise OperationalError("UPDATE jobs ...", {}, Exception("server closed the connection"))
    monkeypatch.setattr(worker, "complete_job", unavailable)

    outcome = worker.run_once(db_session_factory, "test-worker")
    assert outcome.outcome is Outcome.DATABASE_ERROR
    job, _ = stored(db_session_factory, public_id)
    assert job.status == "RUNNING" and job.locked_by.startswith("test-worker:")
    assert (job.result, job.error_code, job.completed_at) == (None, None, None)
