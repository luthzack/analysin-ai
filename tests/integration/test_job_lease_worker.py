"""T6.5 steps 4-6: heartbeat and lease recovery in the real worker, with REAL commits.

The heartbeat thread, recovery by another worker, stale-holder fencing and
crash recovery only exist across separate connections, so these tests commit
to analysin_test. Same safety rules as test_job_recovery_concurrency.py, whose
helpers they reuse:

- engine and `current_database()` must be `analysin_test` before any write;
- rows are seeded with reserved keys (`t65-worker:<run uuid>:<n>`) and deleted
  by exact key afterwards, with the deleted count checked;
- the worker claims and recovers ANY matching job, so each test first requires
  that no QUEUED or RUNNING job exists outside its own keys;
- every transaction that could wait has a transaction-local lock_timeout.

Leases are shortened (heartbeat every 0.1-0.2 s, recovery lease 0.2-1 s)
instead of waiting 120 s; the approved production values are pinned by the
unit tests. Conditions are polled with a bounded deadline, never assumed after
a fixed sleep. The analysis is a stub returning a real AnalysisReport (no
candles are written).
"""

import threading
import time
from datetime import timedelta
from functools import partial

import pytest
from sqlalchemy import func, text

from backend.database.connection import get_sessionmaker
from backend.database.models.job import Job
from backend.jobs import worker
from backend.jobs.payload import AnalysisJobRequest, canonical_payload
from backend.jobs.policy import RetryPolicy
from backend.jobs.result import report_to_result
from backend.jobs.worker import Heartbeat, Outcome

import test_job_result as sample
from test_job_recovery_concurrency import (
    TEST_DATABASE,
    Seeded,
    _assert_test_database,
    _cleanup,
    _foreign_active_jobs,
)

pytestmark = pytest.mark.integration

KEY_NAMESPACE = "t65-worker"
DEADLINE = 20.0  # seconds; only reached when the code under test is wrong
IMMEDIATE = RetryPolicy(base_delay=timedelta(microseconds=1),
                        max_delay=timedelta(microseconds=1), jitter_ratio=0)
PAYLOAD = canonical_payload(AnalysisJobRequest.model_validate(
    {"exchange": "BINANCE", "symbol": "T65WORKERUSDT", "interval": "1h"}))
REPORT = sample.report()
RESULT = report_to_result(REPORT)


def until(condition, what, deadline=DEADLINE, step=0.02):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        value = condition()
        if value:
            return value
        threading.Event().wait(step)
    raise AssertionError(f"timed out after {deadline}s waiting for {what}")


@pytest.fixture
def env(migrated_engine):
    """(session factory, seed); deletes exactly the seeded keys afterwards."""
    _assert_test_database(migrated_engine)
    factory = get_sessionmaker()
    assert factory.kw["bind"] is migrated_engine
    foreign = _foreign_active_jobs(migrated_engine, [])
    assert foreign == 0, f"{foreign} QUEUED/RUNNING job(s) not created by this test"
    seeded = Seeded()

    def seed(count=1, *, running=None, age=timedelta(minutes=10), retry_count=0):
        """`count` due QUEUED jobs, or RUNNING ones held by `running` whose lease is `age` old."""
        base = len(seeded.keys)
        keys = [f"{KEY_NAMESPACE}:{seeded.run_id}:{base + i}" for i in range(count)]
        with factory() as session, session.begin():
            if running is None:
                jobs = [Job(idempotency_key=k, payload=PAYLOAD, run_after=func.now())
                        for k in keys]
            else:
                jobs = [Job(idempotency_key=k, payload=PAYLOAD, status="RUNNING",
                            locked_by=f"{running}:{base + i}", retry_count=retry_count,
                            locked_at=func.now() - age, started_at=func.now() - age)
                        for i, k in enumerate(keys)]
            session.add_all(jobs)
            session.flush()
            ids = [job.id for job in jobs]
        seeded.keys.extend(keys)  # committed: now owned by this test
        assert _foreign_active_jobs(migrated_engine, seeded.keys) == 0
        return ids

    try:
        yield factory, seed
    finally:
        _cleanup(migrated_engine, seeded)


def stored(factory, job_id):
    with factory() as session:
        return session.get(Job, job_id)


def make_due(factory, job_id):
    with factory() as session, session.begin():
        session.execute(text("SET LOCAL lock_timeout = '5s'"))
        session.execute(text("UPDATE jobs SET run_after = now() WHERE id = :i"), {"i": job_id})


def lease_age(factory, job_id):
    with factory() as session:
        return session.scalar(text("SELECT now() - locked_at FROM jobs WHERE id = :i"),
                              {"i": job_id})


class Spy:
    """Wraps a worker repository function; records (kwargs, result)."""

    def __init__(self, monkeypatch, name):
        self.real, self.calls = getattr(worker, name), []
        self.lost = threading.Event()
        monkeypatch.setattr(worker, name, self)

    def __call__(self, session, **kw):
        result = self.real(session, **kw)
        self.calls.append((kw, result))
        if result is False:
            self.lost.set()
        return result


# --- heartbeat versus recovery ----------------------------------------------------------

def test_heartbeat_keeps_a_job_longer_than_its_lease_from_being_recovered(env, monkeypatch):
    factory, seed = env
    [job_id] = seed()
    beats = Spy(monkeypatch, "heartbeat_job")
    lease = timedelta(seconds=1)
    attempts = []

    def long_analysis(*args, **kwargs):
        started = time.monotonic()
        while time.monotonic() - started < 3 * lease.total_seconds():  # 3 leases long
            attempts.append(worker.recover(factory, lease=lease))  # another worker's loop
            threading.Event().wait(0.05)
        return REPORT

    outcome = worker.run_once(factory, "t65-worker-A", analyze=long_analysis,
                              heartbeat_interval=timedelta(milliseconds=200))
    assert outcome.outcome is Outcome.SUCCEEDED
    assert len(attempts) > 10 and all(a == [] for a in attempts)  # never recovered
    assert len(beats.calls) >= 10 and all(result for _, result in beats.calls)
    job = stored(factory, job_id)
    assert (job.status, job.retry_count, job.error_code, job.result) == (
        "SUCCEEDED", 0, None, RESULT)


def test_without_renewals_another_worker_recovers_and_the_stale_worker_is_fenced(
        env, monkeypatch):
    """A's heartbeat never beats (interval 100 s): its lease expires, B's recovery
    requeues it, B claims and completes it while A is still analysing. A's late
    write matches nothing: B's result stands, retry_count counts the one retry."""
    factory, seed = env
    [job_id] = seed()
    completes = Spy(monkeypatch, "complete_job")
    b_result = {}

    def stalled_analysis(*args, **kwargs):
        recovered = until(lambda: worker.recover(factory, lease=timedelta(milliseconds=200),
                                                 policy=IMMEDIATE), "B's lease recovery")
        assert [r.id for r in recovered] == [job_id] and recovered[0].status == "QUEUED"
        assert recovered[0].previous_holder.startswith("t65-worker-A:")
        make_due(factory, job_id)
        b_result["outcome"] = worker.run_once(factory, "t65-worker-B", analyze=lambda *a, **k:
                                              REPORT)
        return sample.with_snapshot(REPORT, rsi=12.5)  # A's (different) result

    outcome = worker.run_once(factory, "t65-worker-A", analyze=stalled_analysis,
                              heartbeat_interval=timedelta(seconds=100))
    assert b_result["outcome"].outcome is Outcome.SUCCEEDED
    assert outcome.outcome is Outcome.LEASE_LOST
    assert [result for _, result in completes.calls] == [True, False]  # B then A
    assert completes.calls[1][0]["locked_by"].startswith("t65-worker-A:")
    job = stored(factory, job_id)
    assert (job.status, job.retry_count, job.result) == ("SUCCEEDED", 1, RESULT)
    assert (job.error_code, job.error_message, job.locked_by) == (None, None, None)


def test_heartbeat_detects_a_lost_lease_and_the_worker_writes_nothing(env, monkeypatch):
    factory, seed = env
    [job_id] = seed()
    beats = Spy(monkeypatch, "heartbeat_job")
    completes = Spy(monkeypatch, "complete_job")

    def analysis(*args, **kwargs):
        until(lambda: worker.recover(factory, lease=timedelta(microseconds=1)),
              "recovery taking the job")  # SKIP LOCKED: retried while a beat holds the row
        assert beats.lost.wait(DEADLINE), "heartbeat did not notice the lost lease"
        return REPORT

    outcome = worker.run_once(factory, "t65-worker-A", analyze=analysis,
                              heartbeat_interval=timedelta(milliseconds=100))
    assert outcome.outcome is Outcome.LEASE_LOST
    assert completes.calls == []  # the lost lease was known: no write attempted
    assert beats.calls[-1][1] is False
    job = stored(factory, job_id)
    assert (job.status, job.retry_count, job.error_code, job.result) == (
        "QUEUED", 1, "lease_expired", None)


# --- crash and forced shutdown ----------------------------------------------------------

def test_forced_stop_leaves_the_job_running_then_it_is_recovered_and_completed(
        env, monkeypatch):
    factory, seed = env
    [job_id] = seed()
    beats = Spy(monkeypatch, "heartbeat_job")

    def interrupted(*args, **kwargs):
        until(lambda: len(beats.calls) >= 2, "two heartbeats")
        raise KeyboardInterrupt  # second signal (J-10) or a crash mid-analysis

    with pytest.raises(KeyboardInterrupt):
        worker.run_once(factory, "t65-worker-A", analyze=interrupted,
                        heartbeat_interval=timedelta(milliseconds=50))
    assert not [t for t in threading.enumerate() if t.name == f"heartbeat-{job_id}"]
    job = stored(factory, job_id)
    assert job.status == "RUNNING" and job.locked_by.startswith("t65-worker-A:")
    token, renewals = job.locked_by, len(beats.calls)

    # Renewals stopped: the lease ages and is recovered once it is older than the lease.
    until(lambda: lease_age(factory, job_id) > timedelta(milliseconds=300), "lease to age")
    assert len(beats.calls) == renewals
    [recovered] = worker.recover(factory, lease=timedelta(milliseconds=300), policy=IMMEDIATE)
    assert (recovered.id, recovered.status, recovered.retry_count,
            recovered.previous_holder) == (job_id, "QUEUED", 1, token)
    job = stored(factory, job_id)
    assert job.error_code == "lease_expired" and token in job.error_message

    make_due(factory, job_id)
    outcome = worker.run_once(factory, "t65-worker-B", analyze=lambda *a, **k: REPORT)
    assert outcome.outcome is Outcome.SUCCEEDED
    job = stored(factory, job_id)
    assert (job.status, job.retry_count, job.error_code, job.error_message) == (
        "SUCCEEDED", 1, None, None)


def test_heartbeat_survives_a_lock_timeout_and_renews_afterwards(env, migrated_engine):
    """A beat blocked by another transaction's row lock fails with 55P03 within its
    lock_timeout (not a lost lease) and the next free beat renews the lease."""
    factory, seed = env
    [job_id] = seed(running="hb-holder", age=timedelta(seconds=30))
    token = stored(factory, job_id).locked_by
    heartbeat = Heartbeat(factory, job_id, token, interval=timedelta(milliseconds=200))
    with migrated_engine.connect() as blocker:
        tx = blocker.begin()
        try:
            assert blocker.execute(text("SELECT current_database()")).scalar_one() == \
                TEST_DATABASE
            blocker.execute(text("SET LOCAL lock_timeout = '5s'"))
            blocker.execute(text("SELECT id FROM jobs WHERE id = :i FOR UPDATE"), {"i": job_id})
            heartbeat.start()
            until(lambda: heartbeat.errors >= 2, "heartbeats failing on the row lock")
            assert heartbeat.beats == 0 and not heartbeat.lost.is_set()
        finally:
            tx.rollback()
    try:
        until(lambda: heartbeat.beats >= 1, "a renewal after the lock is released")
    finally:
        assert heartbeat.stop()
    assert not heartbeat.lost.is_set()
    assert lease_age(factory, job_id) < timedelta(seconds=5)  # renewed (was 30 s old)
    assert stored(factory, job_id).locked_by == token


# --- recovery by the worker -------------------------------------------------------------

def test_concurrent_worker_recoveries_drain_250_expired_jobs_in_batches_once_each(env):
    factory, seed = env
    ids = seed(250, running="dead-worker")
    barrier = threading.Barrier(2, timeout=DEADLINE)
    results, errors = {}, []

    def recover(name):
        try:
            barrier.wait()
            results[name] = worker.recover(factory, policy=IMMEDIATE)
        except BaseException as exc:  # reported below
            errors.append(exc)

    threads = [threading.Thread(target=recover, args=(n,)) for n in ("A", "B")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(DEADLINE)
    assert not errors and all(not t.is_alive() for t in threads)
    recovered = [r.id for batch in results.values() for r in batch]
    assert sorted(recovered) == sorted(ids)  # every job exactly once across both workers
    with factory() as session:
        rows = session.execute(text(
            "SELECT status, retry_count, error_code, locked_by FROM jobs WHERE id = ANY(:i)"),
            {"i": ids}).all()
    assert {tuple(r) for r in rows} == {("QUEUED", 1, "lease_expired", None)}
    assert worker.recover(factory) == []


def test_recovery_of_an_exhausted_job_fails_it(env):
    factory, seed = env
    [job_id] = seed(running="dead-worker", retry_count=3)
    [recovered] = worker.recover(factory)
    assert (recovered.status, recovered.retry_count) == ("FAILED", 3)
    job = stored(factory, job_id)
    assert (job.status, job.retry_count, job.error_code) == ("FAILED", 3, "lease_expired")
    assert job.completed_at is not None and job.locked_by is None


def test_worker_loop_recovers_at_startup_then_processes_the_recovered_job(env):
    factory, seed = env
    [job_id] = seed(running="crashed-worker")
    stop = threading.Event()
    outcomes = []

    def run(session_factory, worker_id):
        result = worker.run_once(session_factory, worker_id, analyze=lambda *a, **k: REPORT)
        outcomes.append(result.outcome)
        if result.outcome is not Outcome.IDLE:
            stop.set()
        return result

    last = worker.run_worker(factory, "t65-worker-loop", stop=stop, poll_interval=0.05,
                             run=run, recover=partial(worker.recover, policy=IMMEDIATE))
    assert last.outcome is Outcome.SUCCEEDED and outcomes[-1] is Outcome.SUCCEEDED
    job = stored(factory, job_id)
    assert (job.status, job.retry_count, job.error_code, job.result) == (
        "SUCCEEDED", 1, None, RESULT)
