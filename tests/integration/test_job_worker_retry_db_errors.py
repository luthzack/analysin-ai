"""T6.5 step 3 (J-5): real PostgreSQL lock timeouts in the worker's retry path.

A real SQLSTATE 55P03 (lock_not_available) needs a second connection holding
a lock, so these tests COMMIT to analysin_test. Same safety rules as
test_job_recovery_concurrency.py, whose helpers they reuse:

- engine and `current_database()` must be `analysin_test` before any write;
- the one job is seeded with a reserved key (`t65-retry:<run uuid>:<n>`) and
  deleted by exact key afterwards, with the deleted count checked;
- run_once claims ANY due job, so each test first requires that no QUEUED or
  RUNNING job exists outside its own keys;
- the worker runs on its own NullPool engine whose sessions have
  `lock_timeout = 300ms`, so every wait is bounded; the lock holder's
  transaction is always rolled back (it changes no data).

No candles are written: the analysis is stopped by the lock before it reads.
"""

from contextlib import contextmanager
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, func, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from backend.database.models.job import Job
from backend.jobs import worker
from backend.jobs.payload import AnalysisJobRequest, canonical_payload
from backend.jobs.policy import RetryPolicy
from backend.jobs.worker import Outcome
from backend.services.market_analysis import analyze_market

from test_job_recovery_concurrency import (
    TEST_DATABASE,
    Seeded,
    _assert_test_database,
    _cleanup,
    _foreign_active_jobs,
)

pytestmark = pytest.mark.integration

KEY_NAMESPACE = "t65-retry"
WORKER_LOCK_TIMEOUT_MS = 300
NO_JITTER = RetryPolicy(jitter_ratio=0)
PAYLOAD = canonical_payload(AnalysisJobRequest.model_validate(
    {"exchange": "BINANCE", "symbol": "T65RETRYDBUSDT", "interval": "1h"}))


@pytest.fixture
def env(migrated_engine):
    """(worker session factory, seed, lock holder engine); cleans up exact keys."""
    _assert_test_database(migrated_engine)
    foreign = _foreign_active_jobs(migrated_engine, [])
    assert foreign == 0, f"{foreign} QUEUED/RUNNING job(s) not created by this test"
    bounded_engine = create_engine(
        migrated_engine.url, poolclass=NullPool,
        connect_args={"options": f"-c lock_timeout={WORKER_LOCK_TIMEOUT_MS}"})
    _assert_test_database(bounded_engine)
    factory = sessionmaker(bind=bounded_engine, expire_on_commit=False)
    seeded = Seeded()

    def seed() -> int:
        key = f"{KEY_NAMESPACE}:{seeded.run_id}:{len(seeded.keys)}"
        with factory() as session, session.begin():
            job = Job(idempotency_key=key, payload=PAYLOAD, run_after=func.now())
            session.add(job)
            session.flush()
            job_id = job.id
        seeded.keys.append(key)  # committed: now owned by this test
        assert _foreign_active_jobs(migrated_engine, seeded.keys) == 0
        return job_id

    try:
        yield factory, seed, migrated_engine
    finally:
        bounded_engine.dispose()
        _cleanup(migrated_engine, seeded)


@contextmanager
def held(engine, statement, params=None):
    """Hold a lock in another connection's transaction; always rolled back."""
    with engine.connect() as conn:
        tx = conn.begin()
        try:
            assert conn.execute(text("SELECT current_database()")).scalar_one() == TEST_DATABASE
            conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            conn.execute(text(statement), params or {})
            yield
        finally:
            tx.rollback()


def stored(factory, job_id):
    with factory() as session:
        return session.get(Job, job_id)


def test_real_lock_timeout_during_analysis_is_requeued(env):
    factory, seed, engine = env
    job_id = seed()
    with held(engine, "LOCK TABLE market_candles IN ACCESS EXCLUSIVE MODE"):
        outcome = worker.run_once(factory, "t65-retry-worker", policy=NO_JITTER)
    assert (outcome.outcome, outcome.error_code) == (Outcome.RETRYING, "database_unavailable")
    job = stored(factory, job_id)
    assert (job.status, job.retry_count, job.locked_by, job.locked_at) == (
        "QUEUED", 1, None, None)
    assert job.error_code == "database_unavailable"
    assert job.error_message == ("OperationalError from LockNotAvailable (SQLSTATE 55P03); "
                                 "see worker log")
    assert "market_candles" not in job.error_message  # no SQL text stored
    with factory() as session:
        delay = session.scalar(text("SELECT run_after - now() FROM jobs WHERE id = :i"),
                               {"i": job_id})
    assert timedelta(seconds=25) < delay <= timedelta(seconds=30)  # database clock + 30 s


def test_real_lock_timeout_while_requeueing_leaves_the_job_running(env):
    """The analysis hits a lock timeout, then so does the requeue (the job row is
    locked elsewhere): rolled back, nothing recorded, lease kept (J-5)."""
    factory, seed, engine = env
    job_id = seed()
    stack = []

    def analysis_then_row_lock(*args, **kwargs):
        row_lock = held(engine, "SELECT id FROM jobs WHERE id = :i FOR UPDATE", {"i": job_id})
        row_lock.__enter__()
        stack.append(row_lock)
        return analyze_market(*args, **kwargs)

    try:
        with held(engine, "LOCK TABLE market_candles IN ACCESS EXCLUSIVE MODE"):
            outcome = worker.run_once(factory, "t65-retry-worker",
                                      analyze=analysis_then_row_lock)
    finally:
        for lock in stack:
            lock.__exit__(None, None, None)
    assert len(stack) == 1
    assert (outcome.outcome, outcome.error_code) == (Outcome.DATABASE_ERROR,
                                                     "database_unavailable")
    job = stored(factory, job_id)
    assert (job.status, job.retry_count) == ("RUNNING", 0)
    assert job.locked_by.startswith("t65-retry-worker:") and job.locked_at is not None
    assert (job.error_code, job.error_message, job.completed_at) == (None, None, None)
