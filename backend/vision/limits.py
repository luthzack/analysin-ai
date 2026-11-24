"""Process-local guard for outbound vision-provider requests (T8.6).

Every request the Gemini adapter sends passes `VisionRequestGuard.request()`,
which, while holding one process-wide lock:

1. refuses the request (nothing is sent) when
   - the configured daily cap is 0, negative or not an int
     (`vision_request_limit_reached`, fail closed);
   - the cap is already used up for the current UTC day
     (`vision_request_limit_reached`, retry after the next UTC midnight);
   - a cooldown from an earlier failure is still running (`VisionCooldownError`
     with that failure's code: `vision_rate_limited`, `vision_quota_exhausted` or
     `vision_upstream_unavailable`);
   - anything needed for this decision (the clocks) fails: the guard cannot
     establish that the request is allowed, so it refuses it;
2. counts the request *before* it is sent: an attempt that fails on the network
   still counts, so the count never undercounts what may have reached Google;
3. starts a bounded cooldown when the request fails with
   - a rate limit (HTTP 429): Retry-After / RetryInfo honoured, capped at 6 h,
     60 s without a usable value (`backend.jobs.cooldown.cooldown_seconds`);
   - daily quota exhaustion: as above, but 1 h without a usable value;
   - a transient upstream failure (HTTP 5xx, timeout, network): 30 s.

No request is ever retried here: one extraction request is at most one call.

One guard per process for every Gemini caller: `shared_gemini_guard()` returns the
single instance this process uses. Screenshot vision gets it through the
extraction route's `get_vision_guard()` dependency; any other Gemini caller (e.g.
a future AI-interpretation text adapter) must be given the same instance, never a
new guard, because all calls share one API key and one Google quota. So they share
one daily count (GEMINI_MAX_REQUESTS_PER_DAY in total, not per caller) and one
cooldown: a rate limit or outage seen by one caller pauses the others. Calls are
serialised across callers by the guard's lock.

Limitations (accepted for the single-process deployment): the count and the
cooldowns live in this process only. They reset when the process restarts and
are not shared between processes or hosts, so N processes may together send
N x GEMINI_MAX_REQUESTS_PER_DAY requests. The day is the UTC day, while Google
resets free-tier daily quotas at midnight Pacific time. This guard protects the
budget policy locally; it does NOT guarantee staying inside Google's quota,
which Google enforces itself (its 429 then starts a cooldown here).
"""

import math
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from backend.core.errors import ExternalServiceError, RateLimitedError
from backend.jobs.cooldown import cooldown_seconds
from backend.vision.provider import VisionError

TRANSIENT_COOLDOWN = timedelta(seconds=30)
DEFAULT_QUOTA_COOLDOWN = timedelta(hours=1)

RATE_LIMITED = "vision_rate_limited"
QUOTA_EXHAUSTED = "vision_quota_exhausted"
UPSTREAM_UNAVAILABLE = "vision_upstream_unavailable"


class VisionQuotaExhaustedError(RateLimitedError):
    """Gemini reported an exhausted (daily) quota, not a short-term rate limit."""

    code = QUOTA_EXHAUSTED


class VisionRequestLimitError(VisionError):
    """The local daily cap allows no further request (nothing was sent)."""

    code = "vision_request_limit_reached"

    def __init__(self, message: str, *, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class VisionCooldownError(VisionError):
    """A cooldown from an earlier failure is running (nothing was sent)."""

    def __init__(self, reason: str, remaining: float):
        super().__init__(f"Vision requests are paused after an upstream failure ({reason}, "
                         f"{math.ceil(remaining)} s left); no request sent")
        self.code = reason
        self.retry_after = remaining


class VisionRequestGuard:
    """Daily request cap plus failure cooldowns for one provider in one process."""

    def __init__(self, *, wall_clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic):
        self._wall_clock, self._monotonic = wall_clock, monotonic
        self._lock = threading.Lock()  # serialises admission, the request and its outcome
        self._day: str | None = None
        self._count = 0
        self._cooldown_until = 0.0
        self._cooldown_reason = UPSTREAM_UNAVAILABLE

    def used_today(self) -> int:
        with self._lock:
            return self._count if self._day == self._today() else 0

    def _today(self) -> str:
        return datetime.fromtimestamp(self._wall_clock(), UTC).date().isoformat()

    def _seconds_to_next_utc_day(self) -> float:
        now = datetime.fromtimestamp(self._wall_clock(), UTC)
        midnight = datetime(now.year, now.month, now.day, tzinfo=UTC) + timedelta(days=1)
        return max((midnight - now).total_seconds(), 1.0)

    def _admit(self, limit: object) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise VisionRequestLimitError(
                "Vision requests are not allowed (GEMINI_MAX_REQUESTS_PER_DAY)")
        remaining = self._cooldown_until - self._monotonic()
        if remaining > 0:
            raise VisionCooldownError(self._cooldown_reason, remaining)
        today = self._today()
        if self._day != today:
            self._day, self._count = today, 0
        if self._count >= limit:
            raise VisionRequestLimitError(
                "The local daily vision request limit is reached (GEMINI_MAX_REQUESTS_PER_DAY)",
                retry_after=self._seconds_to_next_utc_day())
        self._count += 1

    def _cool(self, reason: str, seconds: float) -> None:
        until = self._monotonic() + seconds
        if until > self._cooldown_until:  # never shortened
            self._cooldown_until, self._cooldown_reason = until, reason

    @contextmanager
    def request(self, limit: object) -> Iterator[None]:
        """Around exactly one outbound request (see the module docstring)."""
        with self._lock:
            try:
                self._admit(limit)
            except VisionError:
                raise
            except Exception:  # cannot establish that the request is allowed
                raise VisionRequestLimitError(
                    "Vision request allowance cannot be verified") from None
            try:
                yield
            except VisionQuotaExhaustedError as error:
                seconds = (cooldown_seconds(error) if error.retry_after is not None
                           else DEFAULT_QUOTA_COOLDOWN.total_seconds())
                self._cool(QUOTA_EXHAUSTED, seconds)
                raise
            except RateLimitedError as error:
                self._cool(RATE_LIMITED, cooldown_seconds(error))
                raise
            except ExternalServiceError as error:
                if error.status_code is None or error.status_code >= 500:
                    self._cool(UPSTREAM_UNAVAILABLE, TRANSIENT_COOLDOWN.total_seconds())
                raise
            except (TimeoutError, ConnectionError):
                self._cool(UPSTREAM_UNAVAILABLE, TRANSIENT_COOLDOWN.total_seconds())
                raise


# The single guard of this process (see the module docstring). Created at import,
# so it lives as long as the process: a restart starts a new count and no cooldown.
_SHARED_GUARD = VisionRequestGuard()


def shared_gemini_guard() -> VisionRequestGuard:
    """The process-wide guard every Gemini provider call must pass (vision and text)."""
    return _SHARED_GUARD
