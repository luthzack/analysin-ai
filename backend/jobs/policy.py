"""Job lifecycle rules: status transitions, retry decisions, lease expiry.

Pure functions shared by the worker and the API. The status values match the
existing `jobs.status` column (default "QUEUED").

Lifecycle:
    QUEUED ──claim──► RUNNING ──► SUCCEEDED
      ▲                  │
      └──retryable error─┤ (run_after = now + backoff, retry_count + 1)
                         └──► FAILED  (permanent error or retries exhausted)
    QUEUED/RUNNING ──► CANCELLED
    RUNNING with an expired lease ──reclaim──► QUEUED
"""

import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from backend.core.errors import AnalysinError, ExternalServiceError, RateLimitedError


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


@dataclass(frozen=True)
class RetryPolicy:
    base_delay: timedelta = timedelta(seconds=30)
    max_delay: timedelta = timedelta(minutes=30)
    jitter_ratio: float = 0.1  # +/- 10% to avoid synchronized retries

    def __post_init__(self) -> None:
        if self.base_delay <= timedelta(0) or self.max_delay < self.base_delay:
            raise ValueError("Require 0 < base_delay <= max_delay")
        if not 0 <= self.jitter_ratio < 1:
            raise ValueError("jitter_ratio must be in [0, 1)")


@dataclass(frozen=True)
class FailureDecision:
    status: JobStatus  # QUEUED (retry) or FAILED
    retry_count: int
    run_after: datetime | None
    error_message: str
    retryable: bool


def is_retryable(error: BaseException) -> bool:
    """Transient upstream problems are retried; everything else fails fast
    (validation errors, bugs and invalid state do not fix themselves)."""
    return isinstance(error, (ExternalServiceError, TimeoutError, ConnectionError))


def decide_failure(
    error: BaseException,
    *,
    retry_count: int,
    max_retries: int,
    now: datetime,
    policy: RetryPolicy = RetryPolicy(),
    rng: Callable[[], float] = random.random,
) -> FailureDecision:
    """What to do with a job whose attempt `retry_count + 1` just failed."""
    if retry_count < 0 or max_retries < 0:
        raise ValueError("retry_count and max_retries must be >= 0")
    message = f"{type(error).__name__}: {error}"[:2000]
    retryable = is_retryable(error)
    if not retryable or retry_count >= max_retries:
        return FailureDecision(JobStatus.FAILED, retry_count, None, message, retryable)

    delay = min(policy.max_delay, policy.base_delay * (2**retry_count))
    if policy.jitter_ratio:
        delay *= 1 + policy.jitter_ratio * (2 * rng() - 1)
    if isinstance(error, RateLimitedError) and error.retry_after is not None:
        delay = max(delay, timedelta(seconds=error.retry_after))
    return FailureDecision(JobStatus.QUEUED, retry_count + 1, now + delay, message, True)


def lease_expired(locked_at: datetime | None, now: datetime, lease: timedelta) -> bool:
    """A RUNNING job whose worker has not renewed its lock within `lease` is
    presumed dead and may be reclaimed."""
    return locked_at is not None and now - locked_at > lease
