"""T6.5 step 3: the worker's retry path on PostgreSQL (rolled back).

`run_once` end to end against analysin_test inside the always-rolled-back
outer transaction of `db_connection`; every session shares that connection,
so `now()` is constant and `run_after = now() + delay` can be asserted
exactly. Between attempts a requeued job is made due again with
`run_after = now()`, never by waiting.

Real PostgreSQL errors that need a second connection (lock_timeout while
analysing, while requeueing) are in test_job_worker_retry_db_errors.py.
"""

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from backend.database.candle_store import PostgresCandleStore
from backend.database.models.job import Job
from backend.exchanges.base import MarketType
from backend.ingestion.sync import MarketRef
from backend.jobs import worker
from backend.jobs.payload import AnalysisJobRequest, canonical_payload
from backend.jobs.policy import RetryPolicy
from backend.jobs.result import report_to_result
from backend.jobs.worker import Outcome
from backend.market.candles import Candle
from backend.services.market_analysis import analyze_market

pytestmark = pytest.mark.integration

T0 = datetime(2026, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)
SYMBOL = "T65RETRYUSDT"  # not a real market: no stored candles can collide
MARKET = MarketRef("BINANCE", MarketType.SPOT, SYMBOL)
REQUEST = {"exchange": "BINANCE", "symbol": SYMBOL, "interval": "1h", "lookback": 60,
           "until": (T0 + 80 * H).isoformat()}
PAYLOAD = canonical_payload(AnalysisJobRequest.model_validate(REQUEST))
NO_JITTER = RetryPolicy(jitter_ratio=0)


@pytest.fixture
def now(db_session):
    return db_session.scalar(text("SELECT now()"))


@pytest.fixture(autouse=True)
def no_foreign_jobs(db_session):
    """run_once claims any due job: refuse to run beside committed QUEUED/RUNNING jobs."""
    busy = db_session.scalar(text(
        "SELECT count(*) FROM jobs WHERE status IN ('QUEUED', 'RUNNING')"))
    assert busy == 0, f"{busy} committed QUEUED/RUNNING job(s) in the test database"


def queued(db_session, now, key, **values):
    job = Job(idempotency_key=key, payload=PAYLOAD, run_after=now - H, **values)
    db_session.add(job)
    db_session.commit()  # releases the savepoint only; the outer transaction rolls back
    return job.id


def row(db_session, job_id):
    db_session.expire_all()
    return db_session.get(Job, job_id)


def make_due(db_session, job_id):
    db_session.execute(text("UPDATE jobs SET run_after = now() WHERE id = :i"), {"i": job_id})
    db_session.commit()


def transient(*args, **kwargs):
    """What a dropped connection looks like to the worker (no SQLSTATE, no response)."""
    raise OperationalError("SELECT ... FROM market_candles", {"secret": "p"},
                           ConnectionError("server closed the connection unexpectedly"))


def _candle(i, price):
    p = Decimal(str(round(price, 6)))
    t = T0 + i * H
    return Candle(t, t + H - timedelta(milliseconds=1), p, p * Decimal("1.002"),
                  p * Decimal("0.998"), p, Decimal("1.5"), p, None, True)


@pytest.fixture
def seeded(db_session_factory):
    candles = [_candle(i, 100 * 1.01**i + 3 * math.sin(i)) for i in range(100)]
    assert PostgresCandleStore(db_session_factory).upsert(MARKET, "1h", candles) == 100


# --- retryable failure with budget left -------------------------------------------------

def test_transient_database_error_requeues_with_backoff_and_safe_error(
        db_session, db_session_factory, now):
    job_id = queued(db_session, now, "r-transient")
    outcome = worker.run_once(db_session_factory, "t65-worker", analyze=transient,
                              policy=NO_JITTER)
    assert outcome == worker.RunResult(Outcome.RETRYING, outcome.job_id, "database_unavailable")
    job = row(db_session, job_id)
    assert (job.status, job.retry_count) == ("QUEUED", 1)  # +1 exactly
    assert job.run_after == now + timedelta(seconds=30)  # database clock + backoff(0)
    assert (job.locked_at, job.locked_by, job.completed_at) == (None, None, None)
    assert job.started_at == now  # first start kept for the retry
    assert job.error_code == "database_unavailable"
    assert job.error_message == "OperationalError from ConnectionError; see worker log"
    assert (job.result, job.analysis_id) == (None, None)
    # not due before its delay
    assert worker.run_once(db_session_factory, "t65-worker").outcome is Outcome.IDLE


def test_four_attempts_then_failed_without_exceeding_max_retries(
        db_session, db_session_factory, now):
    """retry_count counts scheduled retries: max_retries=3 -> four attempts."""
    job_id = queued(db_session, now, "r-exhaust")
    seen = []
    for attempt in range(1, 5):
        outcome = worker.run_once(db_session_factory, "t65-worker", analyze=transient,
                                  policy=NO_JITTER)
        job = row(db_session, job_id)
        seen.append((outcome.outcome, job.status, job.retry_count))
        if attempt < 4:
            assert job.run_after == now + timedelta(seconds=30 * 2 ** (attempt - 1))
            make_due(db_session, job_id)
    assert seen == [(Outcome.RETRYING, "QUEUED", 1), (Outcome.RETRYING, "QUEUED", 2),
                    (Outcome.RETRYING, "QUEUED", 3), (Outcome.FAILED, "FAILED", 3)]
    job = row(db_session, job_id)
    assert (job.error_code, job.completed_at, job.locked_by, job.locked_at) == (
        "database_unavailable", now, None, None)
    assert job.max_retries == 3 and job.result is None
    assert worker.run_once(db_session_factory, "t65-worker").outcome is Outcome.IDLE


def test_exhausted_budget_at_claim_fails_without_integrity_error(
        db_session, db_session_factory, now):
    job_id = queued(db_session, now, "r-claimed-exhausted", retry_count=2, max_retries=2)
    outcome = worker.run_once(db_session_factory, "t65-worker", analyze=transient)
    assert (outcome.outcome, outcome.error_code) == (Outcome.FAILED, "database_unavailable")
    job = row(db_session, job_id)
    assert (job.status, job.retry_count, job.max_retries) == ("FAILED", 2, 2)


def test_success_after_a_retry_clears_the_earlier_error(
        db_session, db_session_factory, now, seeded):
    job_id = queued(db_session, now, "r-then-success")
    assert worker.run_once(db_session_factory, "t65-worker", analyze=transient,
                           policy=NO_JITTER).outcome is Outcome.RETRYING
    queued_job = row(db_session, job_id)
    assert queued_job.error_code == "database_unavailable"  # kept while queued (J-1)
    make_due(db_session, job_id)

    outcome = worker.run_once(db_session_factory, "t65-worker")
    assert outcome == worker.RunResult(Outcome.SUCCEEDED, outcome.job_id)
    job = row(db_session, job_id)
    assert (job.status, job.retry_count) == ("SUCCEEDED", 1)
    assert (job.error_code, job.error_message, job.locked_by, job.locked_at) == (
        None, None, None, None)
    assert job.started_at == now and job.completed_at == now
    assert job.result["result_schema_version"] == 1  # schema v1 unchanged
    expected = analyze_market(worker.PostgresCandleReader(db_session_factory), MARKET, "1h",
                              lookback=60, until=T0 + 80 * H)
    assert job.result == report_to_result(expected)


# --- permanent failures -------------------------------------------------------------------

def test_permanent_failure_is_failed_on_the_first_attempt(db_session, db_session_factory, now):
    job_id = queued(db_session, now, "r-permanent")  # no candles stored for SYMBOL
    outcome = worker.run_once(db_session_factory, "t65-worker")
    assert (outcome.outcome, outcome.error_code) == (Outcome.FAILED, "analysis_failed")
    job = row(db_session, job_id)
    assert (job.status, job.retry_count, job.completed_at) == ("FAILED", 0, now)
    assert "No closed candles" in job.error_message


def test_real_permanent_database_error_is_internal_not_analysis_failed(
        db_session, db_session_factory, now):
    """A real SQLSTATE 22012 raised inside the analysis: a bug, not an outage."""
    job_id = queued(db_session, now, "r-db-permanent")

    def division_by_zero(reader, *args, **kwargs):
        with db_session_factory() as session:
            session.execute(text("SELECT 1 / 0"))

    outcome = worker.run_once(db_session_factory, "t65-worker", analyze=division_by_zero)
    assert (outcome.outcome, outcome.error_code) == (Outcome.FAILED, "internal_error")
    job = row(db_session, job_id)
    assert (job.status, job.retry_count) == ("FAILED", 0)
    assert job.error_message == ("DataError from DivisionByZero (SQLSTATE 22012); "
                                 "see worker log")


# --- J-5: the outcome cannot be recorded ------------------------------------------------

def test_failure_to_persist_the_requeue_leaves_the_job_running(
        db_session, db_session_factory, now, monkeypatch):
    job_id = queued(db_session, now, "r-requeue-down")

    def requeue_down(*args, **kwargs):
        raise OperationalError("UPDATE jobs ...", {}, ConnectionError("connection refused"))
    monkeypatch.setattr(worker, "requeue_job", requeue_down)

    outcome = worker.run_once(db_session_factory, "t65-worker", analyze=transient)
    assert (outcome.outcome, outcome.error_code) == (Outcome.DATABASE_ERROR,
                                                     "database_unavailable")
    job = row(db_session, job_id)
    assert (job.status, job.retry_count, job.locked_at) == ("RUNNING", 0, now)
    assert job.locked_by.startswith("t65-worker:")  # lease kept for recovery
    assert (job.error_code, job.error_message, job.completed_at) == (None, None, None)


# --- fencing ----------------------------------------------------------------------------

@pytest.mark.parametrize("analysis, discarded, code", [
    (transient, "requeue", "database_unavailable"), ("no-candles", "fail", "analysis_failed"),
    (None, "complete", None)])
def test_stale_holder_cannot_requeue_fail_or_complete(
        db_session, db_session_factory, now, seeded, analysis, discarded, code):
    """While A analyses, its lease is recovered and the job claimed by B (simulated
    by rewriting the lease). A's outcome, whatever it is, matches nothing."""
    job_id = queued(db_session, now, f"r-stale-{discarded}")

    def stolen(*args, **kwargs):
        with db_session_factory() as session:
            assert session.execute(text(
                "UPDATE jobs SET locked_by = 'token-B' WHERE id = :i AND status = 'RUNNING'"),
                {"i": job_id}).rowcount == 1
            session.commit()
        if analysis is transient:
            transient()
        if analysis == "no-candles":
            return analyze_market(*args, **{**kwargs, "until": T0 - H})  # before any candle
        return analyze_market(*args, **kwargs)

    outcome = worker.run_once(db_session_factory, "token-A-worker", analyze=stolen)
    assert (outcome.outcome, outcome.error_code) == (Outcome.LEASE_LOST, code)
    job = row(db_session, job_id)
    assert (job.status, job.locked_by, job.retry_count) == ("RUNNING", "token-B", 0)
    assert (job.error_code, job.error_message, job.result, job.completed_at) == (
        None, None, None, None)
