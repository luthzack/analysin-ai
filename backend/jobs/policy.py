"""Job lifecycle rules: status transitions, retry decisions, lease expiry.

Pure functions shared by the worker and the API. The status values match the
existing `jobs.status` column (default "QUEUED").

Failures are classified by `classify()` (error code, retryable, storable
message) and decided by `decide_failure()` (T6.5).

Lifecycle:
    QUEUED ──claim──► RUNNING ──► SUCCEEDED
      ▲                  │
      └──retryable error─┤ (run_after = now + backoff, retry_count + 1)
                         └──► FAILED  (permanent error or retries exhausted)
    QUEUED/RUNNING ──► CANCELLED
    RUNNING with an expired lease ──reclaim──► QUEUED
"""

import math
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy import exc as sa_exc
from sqlalchemy.exc import SQLAlchemyError

from backend.core.errors import (
    AnalysinError,
    ExchangeCooldownError,
    ExternalServiceError,
    RateLimitedError,
)


class JobStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL = frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED})

_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.QUEUED: frozenset({JobStatus.RUNNING, JobStatus.CANCELLED}),
    JobStatus.RUNNING: frozenset(
        {JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.QUEUED, JobStatus.CANCELLED}
    ),
    JobStatus.SUCCEEDED: frozenset(),
    JobStatus.FAILED: frozenset(),
    JobStatus.CANCELLED: frozenset(),
}


class InvalidTransitionError(AnalysinError):
    pass


def check_transition(current: JobStatus, new: JobStatus) -> None:
    if new not in _TRANSITIONS[current]:
        raise InvalidTransitionError(f"Job cannot move from {current} to {new}")


# Analysin AI operational policy (not an HTTP or exchange limit): the longest
# server-requested delay (Retry-After) a job waits for automatically. A longer,
# non-finite or malformed request fails the job closed (intervention needed)
# instead of retrying earlier than the server asked.
MAX_RETRY_AFTER = timedelta(hours=6)

ERROR_MESSAGE_MAX = 500

# Lease and recovery (T6.5, J-2/J-7). `locked_at` is the last renewal by the
# lease holder (database clock); a RUNNING job whose `locked_at` is older than
# LEASE_DURATION is presumed abandoned and recovered.
LEASE_DURATION = timedelta(seconds=120)
HEARTBEAT_INTERVAL = timedelta(seconds=30)  # four renewals per lease
RECOVERY_INTERVAL = timedelta(seconds=60)
RECOVERY_BATCH_MAX = 100  # jobs recovered per transaction

# PostgreSQL SQLSTATEs that a later attempt can succeed on (T6.5, J-4). Class 08
# (connection exception) is transient as a whole; see _database_error().
TRANSIENT_SQLSTATES = frozenset({
    "40001",  # serialization_failure
    "40P01",  # deadlock_detected
    "55P03",  # lock_not_available (lock_timeout)
    "57P01",  # admin_shutdown
    "57P02",  # crash_shutdown
    "57P03",  # cannot_connect_now
    "57P05",  # idle_session_timeout
    "25P03",  # idle_in_transaction_session_timeout
    "53300",  # too_many_connections
})


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff for retryable failures; `max_delay` caps the backoff only."""

    base_delay: timedelta = timedelta(seconds=30)
    max_delay: timedelta = timedelta(minutes=30)
    jitter_ratio: float = 0.1  # +/- 10% to avoid synchronized retries

    def __post_init__(self) -> None:
        if self.base_delay <= timedelta(0) or self.max_delay < self.base_delay:
            raise ValueError("Require 0 < base_delay <= max_delay")
        if not 0 <= self.jitter_ratio < 1:
            raise ValueError("jitter_ratio must be in [0, 1)")

    def backoff(self, retry_count: int, rng: Callable[[], float] = random.random) -> timedelta:
        """Jittered `base_delay * 2**retry_count`, never above `max_delay`."""
        # float seconds: base * 2**n would overflow timedelta for large n
        cap = self.max_delay.total_seconds()
        seconds = min(cap, self.base_delay.total_seconds() * 2.0 ** min(retry_count, 64))
        if self.jitter_ratio:
            seconds *= 1 + self.jitter_ratio * (2 * rng() - 1)
        return timedelta(seconds=min(cap, seconds))


class LeaseExpiredError(Exception):
    """A RUNNING job's lease expired: its worker stopped renewing it (crash, stall)."""


@dataclass(frozen=True)
class FailureClass:
    error_code: str  # matches ck_jobs_error_code_format
    retryable: bool
    message: str  # safe to store: no SQL, parameters, bodies or NUL; <= 500 chars
    min_delay: timedelta | None = None  # server-requested minimum (Retry-After)


def storable_message(text: str) -> str:
    """NUL escaped (PostgreSQL text cannot store it), truncated to ERROR_MESSAGE_MAX."""
    return text.replace("\x00", "\\x00")[:ERROR_MESSAGE_MAX]


def _sqlstate(error: BaseException) -> str | None:
    state = getattr(getattr(error, "orig", None), "sqlstate", None)
    return state if isinstance(state, str) and len(state) == 5 else None


def _database_error(error: SQLAlchemyError) -> FailureClass:
    """Transient only when a later attempt can succeed (J-4); never stores SQL text."""
    state = _sqlstate(error)
    kind = type(error).__name__
    if isinstance(error, (sa_exc.TimeoutError, sa_exc.DisconnectionError)):
        transient = True  # pool exhausted / connection checked out dead
    elif isinstance(error, sa_exc.DBAPIError):
        if error.connection_invalidated:
            transient = True  # SQLAlchemy saw the connection drop
        elif state is not None:
            transient = state.startswith("08") or state in TRANSIENT_SQLSTATES
        else:  # no server response at all: connect failure or lost connection
            transient = isinstance(error, (sa_exc.OperationalError, sa_exc.InterfaceError))
    else:
        transient = False  # e.g. MultipleResultsFound: a bug, not an outage
    detail = f" (SQLSTATE {state})" if state else ""
    origin = type(getattr(error, "orig", None)).__name__ if getattr(error, "orig", None) else ""
    where = f" from {origin}" if origin else ""
    message = storable_message(f"{kind}{where}{detail}; see worker log")
    if transient:
        return FailureClass("database_unavailable", True, message)
    return FailureClass("internal_error", False, message)


def _retry_after(error: RateLimitedError) -> FailureClass | timedelta | None:
    """The server's minimum delay, or the fail-closed classification."""
    if error.retry_after_malformed:
        return FailureClass("upstream_retry_after_exceeded", False, storable_message(
            f"{type(error).__name__}: {error} (malformed Retry-After; not retried)"))
    if error.retry_after is None:
        return None
    seconds = error.retry_after
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or not math.isfinite(
            seconds) or seconds < 0 or seconds > MAX_RETRY_AFTER.total_seconds():
        return FailureClass("upstream_retry_after_exceeded", False, storable_message(
            f"{type(error).__name__}: {error} (Retry-After {seconds!r} s exceeds the "
            f"{MAX_RETRY_AFTER} operational maximum or is invalid; not retried)"))
    return timedelta(seconds=seconds)


def classify(error: BaseException) -> FailureClass:
    """Error code, retryability and a storable message for one failed attempt (T6.5)."""
    if isinstance(error, LeaseExpiredError):
        return FailureClass("lease_expired", True, storable_message(f"LeaseExpiredError: {error}"))
    if isinstance(error, ExchangeCooldownError):  # before RateLimitedError, its base class
        return _cooldown(error)
    if isinstance(error, RateLimitedError):
        if error.status_code == 418:  # IP ban: never retried automatically
            return FailureClass("upstream_banned", False,
                                storable_message(f"{type(error).__name__}: {error}"))
        delay = _retry_after(error)
        if isinstance(delay, FailureClass):
            return delay
        return FailureClass("upstream_rate_limited", True,
                            storable_message(f"{type(error).__name__}: {error}"), delay)
    if isinstance(error, ExternalServiceError):
        message = storable_message(f"{type(error).__name__}: {error}")
        status = error.status_code
        if status is not None and 400 <= status < 500:  # F1: the request itself is wrong
            return FailureClass("upstream_rejected", False, message)
        return FailureClass("upstream_unavailable", True, message)
    if isinstance(error, SQLAlchemyError):
        return _database_error(error)
    if isinstance(error, (TimeoutError, ConnectionError)):
        return FailureClass("upstream_unavailable", True,
                            storable_message(f"{type(error).__name__}: {error}"))
    if isinstance(error, AnalysinError):  # domain errors: messages written by our code
        code = type(error).code
        if code not in _DOMAIN_CODES:
            code = "analysis_failed"
        return FailureClass(code, False, storable_message(f"{type(error).__name__}: {error}"))
    # A bug: deterministic. Its text may contain anything, so only the type is kept.
    return FailureClass("internal_error", False,
                        storable_message(f"{type(error).__name__} (see worker log)"))


# Domain error codes stored as-is; any other AnalysinError is "analysis_failed".
_DOMAIN_CODES = frozenset({"invalid_payload", "result_serialization_error"})

# The classifications a rate limit can have; an exchange cooldown keeps its own (TD-61).
RATE_LIMIT_CODES = frozenset({"upstream_rate_limited", "upstream_retry_after_exceeded",
                              "upstream_banned"})


def _cooldown(error: ExchangeCooldownError) -> FailureClass:
    """A refresh skipped by a cooldown fails like the rate limit that started it:
    `upstream_rate_limited` is retried no earlier than the cooldown's end;
    `upstream_retry_after_exceeded` and `upstream_banned` are not retried. Any
    other or invalid value fails closed (not retried)."""
    message = storable_message(f"{type(error).__name__}: {error}")
    code = error.original_error_code
    if code == "upstream_rate_limited":
        delay = _retry_after(error)  # the remaining cooldown, validated like a Retry-After
        if isinstance(delay, FailureClass):
            return delay
        return FailureClass(code, True, message, delay)
    if code not in RATE_LIMIT_CODES:
        code = "upstream_retry_after_exceeded"
    return FailureClass(code, False, message)


def is_retryable(error: BaseException) -> bool:
    return classify(error).retryable


@dataclass(frozen=True)
class FailureDecision:
    status: JobStatus  # QUEUED (retry) or FAILED
    retry_count: int
    delay: timedelta | None  # QUEUED only: run_after = database now() + delay (J-9)
    error_code: str
    error_message: str
    retryable: bool


def decide_failure(
    error: BaseException,
    *,
    retry_count: int,
    max_retries: int,
    policy: RetryPolicy = RetryPolicy(),
    rng: Callable[[], float] = random.random,
) -> FailureDecision:
    """What to do with a job whose attempt `retry_count + 1` just failed.

    Retryable and budget left: QUEUED with `retry_count + 1` after
    `max(backoff, Retry-After)`; the backoff is capped at `policy.max_delay`, a
    server-requested Retry-After is a minimum and is never capped downward.
    Otherwise FAILED with `retry_count` unchanged. The delay is relative: the
    caller applies it with the database clock (`now() + delay`).
    """
    if retry_count < 0 or max_retries < 0:
        raise ValueError("retry_count and max_retries must be >= 0")
    failure = classify(error)
    if not failure.retryable or retry_count >= max_retries:
        return FailureDecision(JobStatus.FAILED, retry_count, None, failure.error_code,
                               failure.message, failure.retryable)
    delay = policy.backoff(retry_count, rng)
    if failure.min_delay is not None:
        delay = max(delay, failure.min_delay)
    return FailureDecision(JobStatus.QUEUED, retry_count + 1, delay, failure.error_code,
                           failure.message, True)


def lease_expired(locked_at: datetime | None, now: datetime, lease: timedelta) -> bool:
    """A RUNNING job whose worker has not renewed its lock within `lease` is
    presumed dead and may be reclaimed."""
    return locked_at is not None and now - locked_at > lease
