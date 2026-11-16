"""T6.5 step 2: lease recovery and heartbeat races with REAL commits (analysin_test).

SKIP LOCKED between recoveries and the heartbeat-versus-recovery race only
exist across separate connections and transactions, so these tests commit.
Safety rules (as in the T6.1/T6.2 concurrency tests):

- engine and `current_database()` must be `analysin_test` before any write;
- rows are seeded with keys reserved per test (`t65-lease:<run uuid>:<n>`),
  reserved only once committed, and deleted by exact key in a finaliser that
  checks the deleted count;
- recovery and claims take ANY matching job, so each test first requires that
  no QUEUED or RUNNING job exists outside its own keys and fails otherwise:
  rows of other tests or runs are never recovered, changed or deleted;
- every transaction that could wait sets a transaction-local lock_timeout;
  waits are detected with pg_blocking_pids, never with sleeps.

Leases are expired by seeding `locked_at = now() - 10 minutes` (database clock).
"""

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta

import pytest
from sqlalchemy import func, text

from backend.database.connection import get_sessionmaker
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

TEST_DATABASE = "analysin_test"
KEY_NAMESPACE = "t65-lease"
LOCK_TIMEOUT = "5s"
RESULT_TIMEOUT = 60.0
NO_JITTER = RetryPolicy(jitter_ratio=0)
IMMEDIATE = RetryPolicy(base_delay=timedelta(microseconds=1),
                        max_delay=timedelta(microseconds=1), jitter_ratio=0)
PAYLOAD = canonical_payload(AnalysisJobRequest.model_validate(
    {"exchange": "BINANCE", "symbol": "T65RECOVERUSDT", "interval": "1h"}))
RESULT = {"result_schema_version": 1, "as_of": "2026-01-01T00:00:00Z", "candle_count": 1,
          "snapshot": {}, "evidence": {}, "warnings": []}


@dataclass
class Seeded:
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    keys: list[str] = field(default_factory=list)


def _assert_test_database(engine) -> None:
    assert engine.url.database == TEST_DATABASE, f"refusing: engine targets {engine.url.database!r}"
    with engine.connect() as conn:
        actual = conn.execute(text("SELECT current_database()")).scalar_one()
    assert actual == TEST_DATABASE, f"refusing: connected to {actual!r}"


def _foreign_active_jobs(engine, keys) -> int:
    with engine.connect() as conn:
        return conn.execute(text(
            "SELECT count(*) FROM jobs WHERE status IN ('QUEUED', 'RUNNING') "
            "AND (idempotency_key IS NULL OR NOT idempotency_key = ANY(CAST(:k AS text[])))"),
            {"k": list(keys)}).scalar_one()


def _cleanup(engine, seeded: Seeded) -> None:
    keys = sorted(seeded.keys)
    if not keys:
        return
    try:
        with engine.begin() as conn:
            assert conn.execute(text("SELECT current_database()")).scalar_one() == TEST_DATABASE
            conn.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            deleted = conn.execute(text(
                "DELETE FROM jobs WHERE idempotency_key = ANY(:k) RETURNING idempotency_key"),
                {"k": keys}).scalars().all()
            if not set(deleted) <= set(keys):  # impossible with an exact-key filter; checked
                raise AssertionError(f"deleted rows outside the reserved keys: {deleted}")
        with engine.connect() as conn:
            remaining = conn.execute(text(
                "SELECT count(*) FROM jobs WHERE idempotency_key = ANY(:k)"),
                {"k": keys}).scalar_one()
    except Exception as exc:
        raise RuntimeError(f"CLEANUP FAILED; inspect these reserved test keys in "
                           f"{TEST_DATABASE}.jobs manually: {keys}") from exc
    assert remaining == 0, f"CLEANUP INCOMPLETE: rows remain for reserved keys {keys}"
    assert len(deleted) == len(keys), (
        f"cleanup deleted {len(deleted)} row(s), expected {len(keys)}; reserved keys: {keys}")


@pytest.fixture
def leases(migrated_engine):
    """(session factory, seed function); deletes exactly the seeded keys afterwards."""
    _assert_test_database(migrated_engine)
    factory = get_sessionmaker()
    assert factory.kw["bind"] is migrated_engine
    foreign = _foreign_active_jobs(migrated_engine, [])
    assert foreign == 0, f"{foreign} QUEUED/RUNNING job(s) not created by this test"
    seeded = Seeded()

    def seed(count: int, *, retry_count: int = 0) -> list[int]:
        """`count` RUNNING jobs whose lease expired 10 minutes ago (database clock)."""
        base = len(seeded.keys)
        keys = [f"{KEY_NAMESPACE}:{seeded.run_id}:{base + i}" for i in range(count)]
        with factory() as session, session.begin():
            jobs = [Job(idempotency_key=key, payload=PAYLOAD, status="RUNNING",
                        locked_by=f"seed-holder:{base + i}",
                        locked_at=func.now() - timedelta(minutes=10) - timedelta(seconds=i),
                        started_at=func.now() - timedelta(minutes=11), retry_count=retry_count)
                    for i, key in enumerate(keys)]
            session.add_all(jobs)
            session.flush()
            ids = [job.id for job in jobs]
        seeded.keys.extend(keys)  # committed: now owned by this test
        foreign_now = _foreign_active_jobs(migrated_engine, seeded.keys)
        assert foreign_now == 0, f"{foreign_now} foreign QUEUED/RUNNING job(s) appeared"
        return ids

    try:
        yield factory, seed
    finally:
        _cleanup(migrated_engine, seeded)


def bounded(session):
    session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))


def state(engine, job_ids):
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT id, status, retry_count, locked_by, locked_at IS NOT NULL AS locked, "
            "error_code, started_at IS NOT NULL AS started FROM jobs WHERE id = ANY(:ids)"),
            {"ids": list(job_ids)}).all()
    return {r.id: (r.status, r.retry_count, r.locked_by, r.locked, r.error_code, r.started)
            for r in rows}


def _pid(session) -> int:
    return session.scalar(text("SELECT pg_backend_pid()"))


def _wait_until_blocked(engine, blocked_pid, blocker_pid, future, timeout=15.0):
    deadline = time.monotonic() + timeout
    with engine.connect() as conn:
        while time.monotonic() < deadline:
            if future.done():
                future.result()
                raise AssertionError("the concurrent statement finished without waiting")
            blocked = conn.execute(text("SELECT CAST(:a AS int) = ANY(pg_blocking_pids(:b))"),
                                   {"a": blocker_pid, "b": blocked_pid}).scalar_one()
            conn.rollback()
            if blocked:
                return
            time.sleep(0.01)
    raise AssertionError(f"pid {blocked_pid} never waited on pid {blocker_pid}")


# --- two recoveries at once ---------------------------------------------------------------

def test_concurrent_recoveries_never_recover_the_same_job(leases, migrated_engine):
    factory, seed = leases
    ids = seed(6)
    started, both_locked = threading.Barrier(2, timeout=30), threading.Barrier(2, timeout=30)

    def recover():
        with factory() as session:
            bounded(session)
            started.wait()
            recovered = recover_expired_jobs(session, lease=LEASE_DURATION, limit=3,
                                             policy=NO_JITTER)
            both_locked.wait()  # both hold their row locks before either commits
            session.commit()
        return [r.id for r in recovered]

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = [f.result(timeout=RESULT_TIMEOUT)
                         for f in [executor.submit(recover) for _ in range(2)]]
    assert len(first) == len(second) == 3  # each skipped the other's locked rows
    assert set(first).isdisjoint(second) and set(first) | set(second) == set(ids)
    rows = state(migrated_engine, ids)
    assert all(rows[i] == ("QUEUED", 1, None, False, "lease_expired", True) for i in ids)

    with factory() as session:  # nothing left: recovery is idempotent
        bounded(session)
        assert recover_expired_jobs(session, lease=LEASE_DURATION) == []
        session.commit()
    assert all(state(migrated_engine, ids)[i][1] == 1 for i in ids)  # incremented exactly once


def test_recovery_skips_a_job_locked_by_another_recovery(leases, migrated_engine):
    factory, seed = leases
    (job_id,) = seed(1)
    a, b = factory(), factory()
    try:
        bounded(a)
        assert [r.id for r in recover_expired_jobs(a, lease=LEASE_DURATION)] == [job_id]
        bounded(b)
        assert recover_expired_jobs(b, lease=LEASE_DURATION) == []  # skipped, no wait
        a.commit()
        b.commit()
    finally:
        for session in (a, b):
            session.rollback()
            session.close()
    assert state(migrated_engine, [job_id])[job_id][:2] == ("QUEUED", 1)


# --- heartbeat versus recovery ------------------------------------------------------------

def test_heartbeat_that_wins_the_race_prevents_recovery(leases, migrated_engine):
    factory, seed = leases
    (job_id,) = seed(1)
    holder = "seed-holder:0"
    heartbeat, recovery = factory(), factory()
    try:
        bounded(heartbeat)
        assert heartbeat_job(heartbeat, job_id=job_id, locked_by=holder) is True  # row locked
        bounded(recovery)
        assert recover_expired_jobs(recovery, lease=LEASE_DURATION) == []  # skipped, no wait
        recovery.commit()
        heartbeat.commit()  # the renewal is now visible
        bounded(recovery)
        assert recover_expired_jobs(recovery, lease=LEASE_DURATION) == []  # no longer expired
        recovery.commit()
    finally:
        for session in (heartbeat, recovery):
            session.rollback()
            session.close()
    assert state(migrated_engine, [job_id])[job_id] == (
        "RUNNING", 0, holder, True, None, True)


def test_recovery_that_wins_the_race_makes_the_waiting_heartbeat_fail(leases, migrated_engine):
    factory, seed = leases
    (job_id,) = seed(1)
    holder = "seed-holder:0"
    recovery = factory()
    try:
        bounded(recovery)
        recovery_pid = _pid(recovery)
        assert [r.id for r in recover_expired_jobs(recovery, lease=LEASE_DURATION)] == [job_id]

        def renew():
            with factory() as session:
                bounded(session)
                pid_box.append(_pid(session))
                pid_ready.set()
                kept = heartbeat_job(session, job_id=job_id, locked_by=holder)
                session.commit()
                return kept

        pid_box: list[int] = []
        pid_ready = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                future = executor.submit(renew)
                assert pid_ready.wait(RESULT_TIMEOUT)
                _wait_until_blocked(migrated_engine, pid_box[0], recovery_pid, future)
                recovery.commit()  # the heartbeat re-checks its guard on the recovered row
            finally:
                recovery.rollback()  # releases the lock if anything above failed
            assert future.result(timeout=RESULT_TIMEOUT) is False  # ownership lost
    finally:
        recovery.rollback()
        recovery.close()
    assert state(migrated_engine, [job_id])[job_id] == (
        "QUEUED", 1, None, False, "lease_expired", True)


# --- stale holder after recovery and reclaim (committed) ----------------------------------

def test_stale_holder_cannot_overwrite_after_recovery_and_reclaim(leases, migrated_engine):
    factory, seed = leases
    (job_id,) = seed(1)
    stale = "seed-holder:0"
    with factory() as session:
        bounded(session)
        recover_expired_jobs(session, lease=LEASE_DURATION, policy=IMMEDIATE)
        session.commit()
    with factory() as session:  # run_after = recovery's now() + 1 us: due now
        bounded(session)
        assert claim_next_job(session, locked_by="new-holder").id == job_id
        session.commit()

    with factory() as session:
        bounded(session)
        assert complete_job(session, job_id=job_id, locked_by=stale, result=RESULT) is False
        assert fail_job(session, job_id=job_id, locked_by=stale, error_code="x",
                        error_message="x") is False
        assert requeue_job(session, job_id=job_id, locked_by=stale, delay=timedelta(0),
                           error_code="x", error_message="x") is False
        assert heartbeat_job(session, job_id=job_id, locked_by=stale) is False
        session.commit()
    assert state(migrated_engine, [job_id])[job_id] == (
        "RUNNING", 1, "new-holder", True, "lease_expired", True)

    with factory() as session:
        bounded(session)
        assert heartbeat_job(session, job_id=job_id, locked_by="new-holder") is True
        assert complete_job(session, job_id=job_id, locked_by="new-holder", result=RESULT)
        session.commit()
    assert state(migrated_engine, [job_id])[job_id] == (
        "SUCCEEDED", 1, None, False, None, True)


def test_exhausted_budget_is_failed_by_recovery(leases, migrated_engine):
    factory, seed = leases
    (job_id,) = seed(1, retry_count=3)
    with factory() as session:
        bounded(session)
        [recovered] = recover_expired_jobs(session, lease=LEASE_DURATION)
        session.commit()
    assert (recovered.status, recovered.retry_count) == ("FAILED", 3)
    assert state(migrated_engine, [job_id])[job_id] == (
        "FAILED", 3, None, False, "lease_expired", True)
