"""T6.2: concurrent claiming with REAL commits on independent connections (analysin_test).

FOR UPDATE SKIP LOCKED can only be proven across separate PostgreSQL
connections and transactions, so these tests commit, exactly like concurrent
workers. Safety rules (same pattern as the T6.1 idempotency tests):

- the engine and `current_database()` must be `analysin_test` before anything
  is written;
- jobs are seeded with keys reserved per test (`t62-claim:<run uuid>:<label>`),
  and a key is reserved only once its row is committed;
- a claim takes ANY due job, so every test first requires that no due QUEUED
  job exists outside its own keys, and fails before claiming otherwise: a row
  of another test or run is never claimed, changed or deleted;
- cleanup (fixture finaliser, also after a failure) deletes exactly the reserved
  keys, never by status, date or prefix, and checks the deleted count;
- every claim transaction sets a transaction-local `lock_timeout`: SKIP LOCKED
  never waits for a row lock, so a wait means the claim is broken, and it
  fails instead of hanging.
"""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import pytest
from sqlalchemy import text

from backend.database.connection import get_sessionmaker
from backend.database.models.job import Job
from backend.database.repositories.job_repository import claim_next_job
from backend.jobs.payload import AnalysisJobRequest, canonical_payload
from backend.jobs.worker import new_claim_token

pytestmark = pytest.mark.integration

TEST_DATABASE = "analysin_test"
KEY_NAMESPACE = "t62-claim"
LOCK_TIMEOUT = "5s"
RESULT_TIMEOUT = 60.0
PAYLOAD = canonical_payload(AnalysisJobRequest.model_validate(
    {"exchange": "BINANCE", "symbol": "T62CLAIMUSDT", "interval": "1h"}))


@dataclass
class Seeded:
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    keys: list[str] = field(default_factory=list)
    ids: list[int] = field(default_factory=list)


def _assert_test_database(engine) -> None:
    assert engine.url.database == TEST_DATABASE, f"refusing: engine targets {engine.url.database!r}"
    with engine.connect() as conn:
        actual = conn.execute(text("SELECT current_database()")).scalar_one()
    assert actual == TEST_DATABASE, f"refusing: connected to {actual!r}"


def _foreign_due_jobs(engine, keys) -> int:
    with engine.connect() as conn:
        return conn.execute(text(
            "SELECT count(*) FROM jobs WHERE status = 'QUEUED' AND run_after <= now() "
            "AND (idempotency_key IS NULL OR NOT idempotency_key = ANY(CAST(:k AS text[])))"),
            {"k": list(keys)}).scalar_one()


def _cleanup(engine, seeded: Seeded) -> None:
    keys = sorted(seeded.keys)
    if not keys:
        return
    try:
        with engine.begin() as conn:
            assert conn.execute(text("SELECT current_database()")).scalar_one() == TEST_DATABASE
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
def queue(migrated_engine):
    """(session factory, seed function); deletes exactly the seeded keys afterwards."""
    _assert_test_database(migrated_engine)
    factory = get_sessionmaker()
    assert factory.kw["bind"] is migrated_engine
    foreign = _foreign_due_jobs(migrated_engine, [])
    assert foreign == 0, f"{foreign} due QUEUED job(s) not created by this test; not claiming"
    seeded = Seeded()

    def seed(count: int) -> list[int]:
        keys = [f"{KEY_NAMESPACE}:{seeded.run_id}:{len(seeded.keys) + i}" for i in range(count)]
        with factory() as session, session.begin():
            jobs = [Job(idempotency_key=key, payload=PAYLOAD) for key in keys]
            session.add_all(jobs)
            session.flush()
            ids = [job.id for job in jobs]
        seeded.keys.extend(keys)  # committed: now owned by this test
        seeded.ids.extend(ids)
        foreign_now = _foreign_due_jobs(migrated_engine, seeded.keys)
        assert foreign_now == 0, f"{foreign_now} foreign due QUEUED job(s) appeared; not claiming"
        return ids

    try:
        yield factory, seed
    finally:
        _cleanup(migrated_engine, seeded)


def claim_in(session, token):
    """One claim inside the session's current transaction, bounded lock wait."""
    session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
    job = claim_next_job(session, locked_by=token)
    return None if job is None else job.id


def lease(engine, job_ids):
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT id, status, locked_by, locked_at IS NOT NULL AS locked, "
            "started_at IS NOT NULL AS started FROM jobs WHERE id = ANY(:ids)"),
            {"ids": list(job_ids)}).all()
    return {r.id: (r.status, r.locked_by, r.locked, r.started) for r in rows}


# --- A: two workers claim at the same time ----------------------------------------------

@pytest.mark.parametrize("jobs", [3, 1])
def test_simultaneous_claims_never_share_a_job(queue, migrated_engine, jobs):
    factory, seed = queue
    ids = seed(jobs)
    started, claimed_both = threading.Barrier(2, timeout=30), threading.Barrier(2, timeout=30)

    def worker(name):
        token = new_claim_token(name)
        with factory() as session:
            started.wait()
            job_id = claim_in(session, token)
            claimed_both.wait()  # both hold their row locks (if any) before either commits
            session.commit()
        return job_id, token

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [f.result(timeout=RESULT_TIMEOUT)
                   for f in [executor.submit(worker, f"w{i}") for i in range(2)]]
    got = [job_id for job_id, _ in results if job_id is not None]
    assert len(got) == min(jobs, 2) and len(set(got)) == len(got)  # distinct, or one None
    assert set(got) <= set(ids)
    rows = lease(migrated_engine, ids)
    for job_id, token in results:
        if job_id is not None:
            assert rows[job_id] == ("RUNNING", token, True, True)


# --- B: a locked row is skipped, not waited for -----------------------------------------

def test_uncommitted_claim_is_skipped_without_waiting(queue, migrated_engine):
    factory, seed = queue
    first, second = seed(2)
    a, b, c = factory(), factory(), factory()
    try:
        assert claim_in(a, "token-A") == first  # A holds the row lock, uncommitted
        assert claim_in(b, "token-B") == second  # B skips it immediately
        assert claim_in(c, "token-C") is None  # both locked: nothing, still no wait
        b.commit()
        c.commit()
        a.commit()
    finally:
        for session in (a, b, c):
            session.rollback()
            session.close()
    rows = lease(migrated_engine, [first, second])
    assert rows[first][:2] == ("RUNNING", "token-A") and rows[second][:2] == ("RUNNING", "token-B")


# --- C: a rolled-back claim releases the job --------------------------------------------

def test_rolled_back_claim_can_be_claimed_by_another_worker(queue, migrated_engine):
    factory, seed = queue
    (job_id,) = seed(1)
    a, b = factory(), factory()
    try:
        assert claim_in(a, "token-A") == job_id
        assert claim_in(b, "token-B") is None  # locked by A
        b.rollback()
        a.rollback()
        assert lease(migrated_engine, [job_id])[job_id] == ("QUEUED", None, False, False)
        assert claim_in(b, "token-B") == job_id
        b.commit()
    finally:
        for session in (a, b):
            session.rollback()
            session.close()
    assert lease(migrated_engine, [job_id])[job_id] == ("RUNNING", "token-B", True, True)


# --- D: a committed claim is never claimed again ----------------------------------------

def test_committed_claim_is_not_claimed_again(queue, migrated_engine):
    factory, seed = queue
    (job_id,) = seed(1)
    with factory() as a:
        assert claim_in(a, "token-A") == job_id
        a.commit()
    with factory() as b:
        assert claim_in(b, "token-B") is None
        b.commit()
    assert lease(migrated_engine, [job_id])[job_id] == ("RUNNING", "token-A", True, True)


# --- E: eight workers drain twenty jobs -------------------------------------------------

def test_barrier_race_claims_every_job_exactly_once(queue, migrated_engine):
    factory, seed = queue
    ids = seed(20)
    workers = 8
    barrier = threading.Barrier(workers, timeout=30)

    def worker(name):
        claims = []
        with factory() as session:
            session.scalar(text("SELECT 1"))  # connection checked out before the barrier
            session.rollback()
            barrier.wait()
            while True:
                token = new_claim_token(name)
                job_id = claim_in(session, token)
                session.commit()
                if job_id is None:
                    return claims
                claims.append((job_id, token))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(worker, f"barrier-worker-{i}") for i in range(workers)]
        per_worker = [f.result(timeout=RESULT_TIMEOUT) for f in futures]

    claims = [claim for worker_claims in per_worker for claim in worker_claims]
    claimed_ids = [job_id for job_id, _ in claims]
    assert len(claimed_ids) == 20 and sorted(claimed_ids) == sorted(ids)  # each exactly once
    assert len({token for _, token in claims}) == 20  # a fresh token per claim
    rows = lease(migrated_engine, ids)
    for index, worker_claims in enumerate(per_worker):
        for job_id, token in worker_claims:
            assert token.startswith(f"barrier-worker-{index}:")
            assert rows[job_id] == ("RUNNING", token, True, True)
