"""T6.1: idempotent job creation under concurrency, with REAL commits on analysin_test.

These tests cannot use the rollback-only `db_session` fixture: each request runs
in its own session and connection and commits, exactly as concurrent API
requests do. Committed rows are allowed only in `analysin_test` (checked before
anything is written), and each test cleans up after itself:

- every key is reserved per test in the namespace `t61-concurrency:<run uuid>:`;
- cleanup (fixture finaliser, so it also runs after a failure) deletes exactly
  those keys, never `DELETE FROM jobs`, never by status, date or prefix;
- it verifies the deleted rows are a subset of the reserved keys, that the
  expected number was deleted and that none remain; on failure it raises with
  the exact reserved keys so they can be inspected manually;
- unknown leftovers (e.g. from an interrupted earlier run) are never deleted.

Synchronisation uses PostgreSQL's own lock state (`pg_blocking_pids`) and
threading barriers, not sleeps: the short polling interval only paces the check.

No failure path can hang: every request session that may wait on a row lock
sets a transaction-local `lock_timeout` (reset at commit/rollback, so it never
leaks into pooled connections), and the race helper releases A's lock before
the thread pool waits for B.
"""

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import pytest
from sqlalchemy import text

from backend.database.connection import get_sessionmaker
from backend.database.repositories.job_repository import insert_job_if_absent
from backend.jobs.payload import JOB_TYPE, AnalysisJobRequest, canonical_payload
from backend.jobs.service import IdempotencyConflictError, create_analysis_job

pytestmark = pytest.mark.integration

TEST_DATABASE = "analysin_test"
KEY_NAMESPACE = "t61-concurrency"
BLOCK_TIMEOUT = 15.0  # seconds to wait for PostgreSQL to report the expected lock wait
RESULT_TIMEOUT = 30.0
LOCK_TIMEOUT = "30s"  # PostgreSQL lock_timeout for request sessions that may wait on a lock


def request(**overrides):
    return AnalysisJobRequest.model_validate(
        {"exchange": "OKX", "symbol": "BTC-USDT", "interval": "1h", **overrides})


@dataclass
class ReservedKeys:
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    keys: list[str] = field(default_factory=list)
    expected_rows: int | None = None  # set by the test once it knows the outcome

    def new(self, label: str) -> str:
        key = f"{KEY_NAMESPACE}:{self.run_id}:{label}"
        self.keys.append(key)
        return key


def _assert_test_database(engine) -> None:
    assert engine.url.database == TEST_DATABASE, f"refusing: engine targets {engine.url.database!r}"
    with engine.connect() as conn:
        actual = conn.execute(text("SELECT current_database()")).scalar_one()
    assert actual == TEST_DATABASE, f"refusing: connected to {actual!r}"


def _count(engine, keys) -> int:
    with engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM jobs WHERE idempotency_key = ANY(:k)"),
                            {"k": list(keys)}).scalar_one()


def _cleanup(engine, reserved: ReservedKeys) -> None:
    keys = sorted(reserved.keys)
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
        remaining = _count(engine, keys)
    except Exception as exc:
        raise RuntimeError(f"CLEANUP FAILED; inspect these reserved test keys in "
                           f"{TEST_DATABASE}.jobs manually: {keys}") from exc
    assert remaining == 0, f"CLEANUP INCOMPLETE: rows remain for reserved keys {keys}"
    if reserved.expected_rows is not None:
        assert len(deleted) == reserved.expected_rows, (
            f"cleanup deleted {len(deleted)} row(s), expected {reserved.expected_rows}; "
            f"reserved keys: {keys}")


@pytest.fixture
def committed(migrated_engine):
    """(session factory, reserved keys); deletes exactly the reserved keys afterwards."""
    _assert_test_database(migrated_engine)
    factory = get_sessionmaker()
    assert factory.kw["bind"] is migrated_engine
    reserved = ReservedKeys()
    try:
        yield factory, reserved
    finally:
        _cleanup(migrated_engine, reserved)


def _pid(session) -> int:
    return session.scalar(text("SELECT pg_backend_pid()"))


def _bound_lock_wait(session) -> str:
    """Bound lock waits for the session's current transaction; returns the setting.

    `SET LOCAL` lasts until that transaction ends. The session has autobegun it,
    and `create_analysis_job` commits that same transaction (`transaction()`
    does not begin a new one), so the bound covers the service's INSERT.
    """
    session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
    return session.scalar(text("SHOW lock_timeout"))


def _wait_until_blocked(engine, blocked_pid: int, blocker_pid: int, future) -> None:
    """Return once PostgreSQL reports `blocked_pid` waiting on `blocker_pid`."""
    deadline = time.monotonic() + BLOCK_TIMEOUT
    with engine.connect() as conn:
        while time.monotonic() < deadline:
            if future.done():
                future.result()  # surface its exception
                raise AssertionError("the concurrent request finished without waiting")
            blocked = conn.execute(text("SELECT CAST(:a AS int) = ANY(pg_blocking_pids(:b))"),
                                   {"a": blocker_pid, "b": blocked_pid}).scalar_one()
            conn.rollback()
            if blocked:
                return
            time.sleep(0.01)
    raise AssertionError(f"pid {blocked_pid} never waited on pid {blocker_pid}")


def _service_call_in_thread(executor, factory, req, key):
    """Start create_analysis_job in its own session; returns (future, pid)."""
    pid_ready: list[int] = []
    lock_timeout: list[str] = []
    started = threading.Event()

    def call():
        session = factory()
        try:
            pid_ready.append(_pid(session))
            lock_timeout.append(_bound_lock_wait(session))
            started.set()
            return create_analysis_job(session, req, key)
        finally:
            session.close()

    future = executor.submit(call)
    assert started.wait(RESULT_TIMEOUT), "request thread did not start"
    assert lock_timeout == [LOCK_TIMEOUT], f"B's lock_timeout is {lock_timeout}"
    return future, pid_ready[0]


def _race(factory, engine, reserved, label, *, first_payload, second_request, finish):
    """A inserts (uncommitted) via the repository; B calls the service and must block
    on the unique key; then A `finish`es ("commit" or "rollback").

    A's lock is released inside the thread-pool block, also when starting B or
    waiting for it to block fails: otherwise the pool's exit would wait for B,
    B for A's lock, and A's rollback would never run."""
    key = reserved.new(label)
    session_a = factory()
    try:
        pid_a = _pid(session_a)
        row_a = insert_job_if_absent(session_a, idempotency_key=key, job_type=JOB_TYPE,
                                     payload=first_payload)
        assert row_a is not None
        public_id_a = row_a.public_id
        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                future, pid_b = _service_call_in_thread(executor, factory, second_request, key)
                _wait_until_blocked(engine, pid_b, pid_a, future)
                getattr(session_a, finish)()
            finally:
                session_a.rollback()  # no-op after the finish; releases A's lock on failure
            outcome = future.exception(timeout=RESULT_TIMEOUT) or future.result()
    finally:
        session_a.rollback()
        session_a.close()
    return key, public_id_a, outcome


def _row(engine, key):
    with engine.connect() as conn:
        return conn.execute(text(
            "SELECT public_id, status, payload, analysis_id, result FROM jobs "
            "WHERE idempotency_key = :k"), {"k": key}).one()


def test_sessions_use_read_committed(committed):
    factory, _ = committed
    with factory() as session:
        assert session.scalar(text("SHOW transaction_isolation")) == "read committed"


def test_lock_timeout_is_transaction_local(committed):
    factory, _ = committed
    with factory() as session:
        default = session.scalar(text("SHOW lock_timeout"))
        assert _bound_lock_wait(session) == LOCK_TIMEOUT
        session.commit()
        assert session.scalar(text("SHOW lock_timeout")) == default  # never leaks to the pool


def test_commit_race_replays_the_committed_job(committed, migrated_engine):
    factory, reserved = committed
    key, public_id_a, outcome = _race(
        factory, migrated_engine, reserved, "commit",
        first_payload=canonical_payload(request()), second_request=request(), finish="commit")
    reserved.expected_rows = 1
    assert outcome.created is False  # A was the new request, B the replay
    assert outcome.job.public_id == public_id_a
    assert _count(migrated_engine, [key]) == 1


def test_conflict_race_rejects_a_different_payload(committed, migrated_engine):
    factory, reserved = committed
    original = canonical_payload(request())
    key, public_id_a, outcome = _race(
        factory, migrated_engine, reserved, "conflict",
        first_payload=original, second_request=request(lookback=500), finish="commit")
    reserved.expected_rows = 1
    assert isinstance(outcome, IdempotencyConflictError)
    row = _row(migrated_engine, key)
    assert (row.public_id, row.status, row.payload) == (public_id_a, "QUEUED", original)
    assert row.analysis_id is None and row.result is None
    assert _count(migrated_engine, [key]) == 1


def test_rollback_race_lets_the_waiting_request_create_the_job(committed, migrated_engine):
    factory, reserved = committed
    key, public_id_a, outcome = _race(
        factory, migrated_engine, reserved, "rollback",
        first_payload=canonical_payload(request()), second_request=request(),
        finish="rollback")
    reserved.expected_rows = 1
    assert outcome.created is True
    assert outcome.job.public_id != public_id_a  # A's row never became visible
    assert _row(migrated_engine, key).public_id == outcome.job.public_id
    assert _count(migrated_engine, [key]) == 1


def test_barrier_race_creates_exactly_one_job(committed, migrated_engine):
    factory, reserved = committed
    key = reserved.new("barrier")
    workers = 8
    barrier = threading.Barrier(workers, timeout=RESULT_TIMEOUT)

    def call():
        session = factory()
        try:
            _pid(session)  # hold an open connection before the barrier
            assert _bound_lock_wait(session) == LOCK_TIMEOUT
            barrier.wait()
            return create_analysis_job(session, request(), key)
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(call) for _ in range(workers)]
        outcomes = [f.result(timeout=RESULT_TIMEOUT) for f in futures]
    reserved.expected_rows = 1

    assert sum(o.created for o in outcomes) == 1
    assert sum(not o.created for o in outcomes) == workers - 1
    assert len({o.job.public_id for o in outcomes}) == 1
    assert _count(migrated_engine, [key]) == 1
    assert _row(migrated_engine, key).public_id == outcomes[0].job.public_id
