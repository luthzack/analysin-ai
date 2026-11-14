from datetime import UTC, datetime, timedelta

import pytest

from backend.core.errors import ExternalServiceError, RateLimitedError, ValidationError
from backend.jobs.policy import (
    TERMINAL,
    InvalidTransitionError,
    JobStatus,
    RetryPolicy,
    check_transition,
    decide_failure,
    is_retryable,
    lease_expired,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
NO_JITTER = RetryPolicy(jitter_ratio=0)


def upstream():
    return ExternalServiceError("binance down", service="BINANCE", status_code=503)


@pytest.mark.parametrize(
    ("current", "new"),
    [(JobStatus.QUEUED, JobStatus.RUNNING), (JobStatus.RUNNING, JobStatus.SUCCEEDED),
     (JobStatus.RUNNING, JobStatus.QUEUED), (JobStatus.QUEUED, JobStatus.CANCELLED)],
)
def test_allowed_transitions(current, new):
    check_transition(current, new)


@pytest.mark.parametrize("terminal", sorted(TERMINAL))
def test_terminal_states_are_final(terminal):
    for new in JobStatus:
        with pytest.raises(InvalidTransitionError):
            check_transition(terminal, new)


def test_cannot_skip_running():
    with pytest.raises(InvalidTransitionError):
        check_transition(JobStatus.QUEUED, JobStatus.SUCCEEDED)


def test_retryable_classification():
    assert is_retryable(upstream())
    assert is_retryable(RateLimitedError("slow down", service="X"))
    assert is_retryable(TimeoutError())
    assert not is_retryable(ValidationError("bad interval"))
    assert not is_retryable(KeyError("bug"))


def test_exponential_backoff_until_exhausted():
    delays = []
    for attempt in range(3):
        d = decide_failure(upstream(), retry_count=attempt, max_retries=3, now=NOW,
                           policy=NO_JITTER)
        assert d.status is JobStatus.QUEUED and d.retry_count == attempt + 1
        delays.append(d.run_after - NOW)
    assert delays == [timedelta(seconds=30), timedelta(seconds=60), timedelta(seconds=120)]

    final = decide_failure(upstream(), retry_count=3, max_retries=3, now=NOW, policy=NO_JITTER)
    assert final.status is JobStatus.FAILED and final.run_after is None and final.retryable


def test_delay_capped_and_jitter_bounded():
    capped = decide_failure(upstream(), retry_count=20, max_retries=50, now=NOW, policy=NO_JITTER)
    assert capped.run_after - NOW == timedelta(minutes=30)
    low = decide_failure(upstream(), retry_count=0, max_retries=3, now=NOW, rng=lambda: 0.0)
    high = decide_failure(upstream(), retry_count=0, max_retries=3, now=NOW, rng=lambda: 0.999)
    assert timedelta(seconds=27) <= low.run_after - NOW < high.run_after - NOW <= timedelta(
        seconds=33)


def test_rate_limit_retry_after_respected():
    error = RateLimitedError("429", service="BYBIT", retry_after=600)
    d = decide_failure(error, retry_count=0, max_retries=3, now=NOW, policy=NO_JITTER)
    assert d.run_after - NOW == timedelta(seconds=600)


def test_permanent_error_fails_immediately():
    d = decide_failure(ValidationError("bad"), retry_count=0, max_retries=5, now=NOW)
    assert d.status is JobStatus.FAILED and not d.retryable
    assert d.error_message == "ValidationError: bad"


def test_error_message_truncated():
    d = decide_failure(ValidationError("x" * 5000), retry_count=0, max_retries=0, now=NOW)
    assert len(d.error_message) == 2000


def test_invalid_inputs():
    with pytest.raises(ValueError):
        decide_failure(upstream(), retry_count=-1, max_retries=3, now=NOW)
    with pytest.raises(ValueError):
        RetryPolicy(base_delay=timedelta(0))
    with pytest.raises(ValueError):
        RetryPolicy(jitter_ratio=1.0)


def test_lease_expiry():
    lease = timedelta(minutes=5)
    assert lease_expired(NOW - timedelta(minutes=6), NOW, lease)
    assert not lease_expired(NOW - timedelta(minutes=4), NOW, lease)
    assert not lease_expired(None, NOW, lease)
