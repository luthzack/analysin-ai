"""T6.5 step 1: failure classification, Retry-After policy and storable messages (no database).

Database errors are built exactly as SQLAlchemy builds them from psycopg errors
(`DBAPIError.instance`), so the SQLSTATE and wrapper classes are the real ones.
tests/integration/test_job_failure_classification_db.py repeats the key cases
with errors raised by PostgreSQL itself.
"""

import math
import re
from datetime import timedelta

import psycopg
import psycopg.errors as pg_errors
import pytest
from sqlalchemy import exc as sa_exc

from backend.core.errors import (
    AnalysinError,
    ExternalServiceError,
    NotFoundError,
    RateLimitedError,
    ValidationError,
)
from backend.jobs.payload import InvalidStoredPayloadError
from backend.jobs.policy import (
    MAX_RETRY_AFTER,
    TRANSIENT_SQLSTATES,
    JobStatus,
    LeaseExpiredError,
    RetryPolicy,
    classify,
    decide_failure,
    storable_message,
)
from backend.jobs.result import ResultSerializationError

NO_JITTER = RetryPolicy(jitter_ratio=0)
SQL = "UPDATE jobs SET result = %(result)s WHERE secret_column = %(token)s"
PARAMS = {"result": "{...}", "token": "hunter2-token"}
CODE = re.compile(r"[a-z][a-z0-9_]{0,49}")


def db_error(state=None, *, base=psycopg.OperationalError, invalidated=False, message="boom"):
    orig = pg_errors.lookup(state)(message) if state else base(message)
    return sa_exc.DBAPIError.instance(SQL, PARAMS, orig, psycopg.Error,
                                      connection_invalidated=invalidated)


def limited(retry_after=None, *, status=429, malformed=False):
    return RateLimitedError("BINANCE rate limit exceeded for /api/v3/klines", service="BINANCE",
                            status_code=status, retry_after=retry_after,
                            retry_after_malformed=malformed)


def assert_storable(failure):
    assert CODE.fullmatch(failure.error_code)
    assert len(failure.message) <= 500 and "\x00" not in failure.message


# --- the classification table ------------------------------------------------------------

@pytest.mark.parametrize("error, code, retryable", [
    (InvalidStoredPayloadError("bad payload"), "invalid_payload", False),
    (ValidationError("No closed candles"), "analysis_failed", False),
    (NotFoundError("missing"), "analysis_failed", False),
    (AnalysinError("domain"), "analysis_failed", False),
    (ResultSerializationError("rsi: non-finite"), "result_serialization_error", False),
    (limited(status=418, retry_after=120.0), "upstream_banned", False),
    (limited(status=418), "upstream_banned", False),
    (limited(status=418, malformed=True), "upstream_banned", False),
    (limited(), "upstream_rate_limited", True),
    (limited(retry_after=60.0), "upstream_rate_limited", True),
    (limited(malformed=True), "upstream_retry_after_exceeded", False),
    (limited(retry_after=MAX_RETRY_AFTER.total_seconds() + 1), "upstream_retry_after_exceeded",
     False),
    (limited(retry_after=math.inf), "upstream_retry_after_exceeded", False),
    (limited(retry_after=math.nan), "upstream_retry_after_exceeded", False),
    (limited(retry_after=-1.0), "upstream_retry_after_exceeded", False),
    (ExternalServiceError("x", service="BYBIT", status_code=503), "upstream_unavailable", True),
    (ExternalServiceError("x", service="BYBIT", status_code=500), "upstream_unavailable", True),
    (ExternalServiceError("transport", service="OKX"), "upstream_unavailable", True),
    (ExternalServiceError("x", service="BYBIT", status_code=400), "upstream_rejected", False),
    (ExternalServiceError("x", service="BYBIT", status_code=404), "upstream_rejected", False),
    (ExternalServiceError("x", service="BYBIT", status_code=451), "upstream_rejected", False),
    (TimeoutError("read timed out"), "upstream_unavailable", True),
    (ConnectionResetError("reset"), "upstream_unavailable", True),
    (LeaseExpiredError("no heartbeat"), "lease_expired", True),
    (KeyError("bug"), "internal_error", False),
    (RuntimeError("bug"), "internal_error", False),
])
def test_classification_table(error, code, retryable):
    failure = classify(error)
    assert (failure.error_code, failure.retryable) == (code, retryable)
    assert_storable(failure)


def test_f1_client_errors_are_permanent_but_429_is_not():
    for status in range(400, 500):
        error = ExternalServiceError("x", service="BINANCE", status_code=status)
        assert classify(error).retryable is False, status
    assert classify(limited(status=429)).retryable is True


# --- database errors (J-4) ----------------------------------------------------------------

@pytest.mark.parametrize("state", sorted(TRANSIENT_SQLSTATES) + [
    "08000", "08001", "08003", "08004", "08006", "08007", "08P01"])
def test_transient_sqlstates_are_retryable(state):
    failure = classify(db_error(state))
    assert (failure.error_code, failure.retryable) == ("database_unavailable", True)
    assert f"SQLSTATE {state}" in failure.message


@pytest.mark.parametrize("state, wrapper", [
    ("57014", sa_exc.OperationalError),  # statement timeout / cancel: an OperationalError...
    ("53100", sa_exc.OperationalError),  # disk full
    ("53200", sa_exc.OperationalError),  # out of memory
    ("42601", sa_exc.ProgrammingError),  # syntax error
    ("42P01", sa_exc.ProgrammingError),  # undefined table
    ("22012", sa_exc.DataError),  # division by zero
    ("22P05", sa_exc.DataError),  # untranslatable character
    ("23505", sa_exc.IntegrityError),  # unique violation
    ("23514", sa_exc.IntegrityError),  # check violation
    ("XX000", sa_exc.InternalError),
])
def test_other_sqlstates_are_permanent_even_for_operational_errors(state, wrapper):
    error = db_error(state)
    assert isinstance(error, wrapper)  # the real SQLAlchemy wrapper class
    failure = classify(error)
    assert (failure.error_code, failure.retryable) == ("internal_error", False)
    assert f"SQLSTATE {state}" in failure.message


def test_operational_error_is_not_transient_by_class_alone():
    canceled = db_error("57014")
    assert isinstance(canceled, sa_exc.OperationalError)
    assert classify(canceled).retryable is False
    assert classify(db_error("40001")).retryable is True  # same class, different SQLSTATE


def test_lost_connection_without_sqlstate_is_transient():
    for error in (db_error(), db_error(base=psycopg.InterfaceError),
                  db_error(base=psycopg.OperationalError, invalidated=True)):
        assert error.orig.sqlstate is None
        assert classify(error).error_code == "database_unavailable"


def test_invalidated_connection_is_transient_whatever_the_sqlstate():
    assert classify(db_error("42601", invalidated=True)).retryable is True


def test_pool_and_disconnection_errors_are_transient():
    assert classify(sa_exc.TimeoutError("QueuePool limit reached")).retryable is True
    assert classify(sa_exc.DisconnectionError("dead connection")).retryable is True


def test_programming_error_without_sqlstate_and_orm_errors_are_permanent():
    assert classify(db_error(base=psycopg.ProgrammingError)).retryable is False
    assert classify(sa_exc.MultipleResultsFound("2 rows")).error_code == "internal_error"
    assert classify(sa_exc.InvalidRequestError("misuse")).retryable is False


@pytest.mark.parametrize("error", [db_error("40001"), db_error("42601"), db_error(),
                                   db_error("23505", message="Key (token)=(hunter2-token)")])
def test_database_messages_never_contain_sql_parameters_or_driver_text(error):
    assert "hunter2" in str(error) and "UPDATE jobs" in str(error)  # what we must not store
    message = classify(error).message
    for leak in ("hunter2", "UPDATE", "secret_column", "%(", "boom", "Key (", "sqlalche.me"):
        assert leak not in message, (leak, message)
    assert message.endswith("; see worker log")
    assert type(error).__name__ in message


# --- Retry-After policy (J-6) -------------------------------------------------------------

def test_retry_after_is_a_minimum_never_capped_downward():
    six_hours = MAX_RETRY_AFTER.total_seconds()
    for seconds, expected in [(None, 30), (0.0, 30), (10.0, 30), (600.0, 600),
                              (3 * 3600.0, 3 * 3600), (six_hours, six_hours)]:
        d = decide_failure(limited(retry_after=seconds), retry_count=0, max_retries=3,
                           policy=NO_JITTER)
        assert d.status is JobStatus.QUEUED and d.delay == timedelta(seconds=expected), seconds


def test_retry_after_above_the_backoff_cap_is_kept():
    d = decide_failure(limited(retry_after=2 * 3600.0), retry_count=5, max_retries=9,
                       policy=NO_JITTER)
    assert d.delay == timedelta(hours=2) > NO_JITTER.max_delay  # cap is for backoff only


def test_retry_after_never_lowered_by_jitter():
    for rng in (lambda: 0.0, lambda: 0.999):
        d = decide_failure(limited(retry_after=29.0), retry_count=0, max_retries=3, rng=rng)
        assert d.delay >= timedelta(seconds=29)


@pytest.mark.parametrize("error", [
    limited(retry_after=MAX_RETRY_AFTER.total_seconds() + 0.5), limited(retry_after=math.inf),
    limited(malformed=True)])
def test_excessive_or_malformed_retry_after_fails_closed(error):
    d = decide_failure(error, retry_count=0, max_retries=3)
    assert (d.status, d.error_code, d.delay, d.retry_count) == (
        JobStatus.FAILED, "upstream_retry_after_exceeded", None, 0)
    assert "not retried" in d.error_message


def test_ban_is_never_retried_even_with_budget_left():
    d = decide_failure(limited(status=418, retry_after=1.0), retry_count=0, max_retries=3)
    assert (d.status, d.error_code) == (JobStatus.FAILED, "upstream_banned")


def test_rate_limit_retries_exhaust_the_budget():
    d = decide_failure(limited(retry_after=5.0), retry_count=3, max_retries=3)
    assert (d.status, d.error_code, d.retry_count) == (JobStatus.FAILED,
                                                       "upstream_rate_limited", 3)


def test_lease_expiry_is_an_attempt_then_fails_when_exhausted():
    retry = decide_failure(LeaseExpiredError("lease expired"), retry_count=1, max_retries=3,
                           policy=NO_JITTER)
    assert (retry.status, retry.retry_count, retry.error_code, retry.delay) == (
        JobStatus.QUEUED, 2, "lease_expired", timedelta(seconds=60))
    done = decide_failure(LeaseExpiredError("lease expired"), retry_count=3, max_retries=3)
    assert (done.status, done.retry_count, done.error_code) == (JobStatus.FAILED, 3,
                                                                "lease_expired")


def test_transient_database_error_is_retried_with_backoff():
    d = decide_failure(db_error("08006"), retry_count=0, max_retries=3, policy=NO_JITTER)
    assert (d.status, d.retry_count, d.error_code, d.delay) == (
        JobStatus.QUEUED, 1, "database_unavailable", timedelta(seconds=30))


# --- storable messages -------------------------------------------------------------------

def test_storable_message_escapes_nul_and_truncates():
    assert storable_message("a\x00b") == "a\\x00b"
    assert len(storable_message("x" * 900)) == 500
    assert storable_message("ok") == "ok"


def test_nul_in_any_error_text_is_escaped():
    for error in (ValidationError("bad\x00symbol"), ExternalServiceError("x\x00", service="X"),
                  limited(retry_after=5.0), TimeoutError("t\x00")):
        assert "\x00" not in classify(error).message


def test_unexpected_exception_text_is_never_stored():
    failure = classify(RuntimeError("password=hunter2"))
    assert failure.message == "RuntimeError (see worker log)"
