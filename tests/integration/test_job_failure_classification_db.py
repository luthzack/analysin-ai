"""T6.5 step 1: classify() on errors raised by PostgreSQL itself (analysin_test).

Each test triggers one real error on a connection of its own: no table is
read or written and no DDL is run (statements are SELECTs, session-local SET
LOCAL and advisory locks, which leave nothing behind). The SQLAlchemy wrapper,
the psycopg error and its SQLSTATE are therefore exactly what the worker sees.
"""

import uuid

import pytest
from sqlalchemy import exc as sa_exc
from sqlalchemy import text

from backend.jobs.policy import classify

pytestmark = pytest.mark.integration

TEST_DATABASE = "analysin_test"


@pytest.fixture
def engine(migrated_engine):
    assert migrated_engine.url.database == TEST_DATABASE
    with migrated_engine.connect() as conn:
        assert conn.execute(text("SELECT current_database()")).scalar_one() == TEST_DATABASE
    return migrated_engine


def raised(engine, *statements):
    with engine.connect() as conn:
        with pytest.raises(sa_exc.SQLAlchemyError) as info:
            for statement in statements:
                conn.execute(text(statement))
        conn.rollback()
    return info.value


def assert_safe(failure, *forbidden):
    for leak in ("SELECT", "pg_", "[SQL", *forbidden):
        assert leak not in failure.message, (leak, failure.message)


def test_syntax_error_is_permanent(engine):
    error = raised(engine, "SELECT FROM WHERE")
    assert isinstance(error, sa_exc.ProgrammingError) and error.orig.sqlstate == "42601"
    failure = classify(error)
    assert (failure.error_code, failure.retryable) == ("internal_error", False)
    assert_safe(failure)


def test_division_by_zero_is_permanent(engine):
    error = raised(engine, "SELECT 1 / 0")
    assert isinstance(error, sa_exc.DataError) and error.orig.sqlstate == "22012"
    assert classify(error).retryable is False


def test_statement_timeout_is_an_operational_error_but_permanent(engine):
    error = raised(engine, "SET LOCAL statement_timeout = '50ms'", "SELECT pg_sleep(5)")
    assert isinstance(error, sa_exc.OperationalError) and error.orig.sqlstate == "57014"
    failure = classify(error)
    assert (failure.error_code, failure.retryable) == ("internal_error", False)
    assert "SQLSTATE 57014" in failure.message


def test_lock_timeout_is_transient(engine):
    key = uuid.uuid4().int % (2**62)  # an advisory-lock key nobody else uses
    with engine.connect() as holder:
        holder.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})
        with engine.connect() as waiter:
            with pytest.raises(sa_exc.OperationalError) as info:
                waiter.execute(text("SET LOCAL lock_timeout = '100ms'"))
                waiter.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})
            waiter.rollback()
        holder.rollback()  # releases the advisory lock
    assert info.value.orig.sqlstate == "55P03"
    failure = classify(info.value)
    assert (failure.error_code, failure.retryable) == ("database_unavailable", True)
    assert_safe(failure, str(key))


def test_terminated_session_is_transient(engine):
    """The backend terminates its own session: the connection is really lost."""
    with engine.connect() as conn:
        with pytest.raises(sa_exc.OperationalError) as info:
            conn.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))
            conn.execute(text("SELECT 1"))  # in case the termination is noticed late
    error = info.value
    assert error.connection_invalidated or error.orig.sqlstate in ("57P01", None)
    failure = classify(error)
    assert (failure.error_code, failure.retryable) == ("database_unavailable", True)
    assert_safe(failure)
    with engine.connect() as conn:  # the pool recovers with a fresh connection
        assert conn.execute(text("SELECT 1")).scalar_one() == 1
