"""Shared HTTP client for exchange adapters: timeouts, retries, rate limiting.

Retries apply to transport errors, 5xx and 429 (honouring Retry-After).
HTTP 418 (Binance IP ban) and other 4xx are not retried. A 429 whose
Retry-After header is present but malformed is not retried either: the delay
the server wants is unknown, so the error is raised with
`retry_after_malformed=True` (fail closed, T6.5).
A 429 asking for more than `max_retry_after_wait` seconds (default 60) is
raised at once instead of slept on inside the request, so the caller can defer
the work (e.g. a T6.5 job is requeued no earlier than Retry-After) instead of
being blocked. Three independent limits, not to be confused:
  - this client's in-request wait for Retry-After: `max_retry_after_wait` (60 s);
  - this client's exponential backoff between attempts: `backoff_max` (30 s);
  - jobs (backend/jobs/policy.py): backoff capped at 30 min, and Retry-After
    honoured as a minimum up to the 6 h operational maximum.
Error messages never include response bodies or query strings.
"""

import logging
import math
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from backend.core.errors import ExternalServiceError, RateLimitedError

logger = logging.getLogger(__name__)


class ExchangeHttpClient:
    def __init__(
        self,
        service: str,
        base_url: str,
        *,
        timeout: float = 10.0,
        max_attempts: int = 4,
        backoff_base: float = 0.5,
        backoff_max: float = 30.0,
        max_retry_after_wait: float = 60.0,
        min_request_interval: float = 0.1,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if not math.isfinite(max_retry_after_wait) or max_retry_after_wait < 0:
            raise ValueError("max_retry_after_wait must be a finite number >= 0")
        self.service = service
        self._client = httpx.Client(base_url=base_url, timeout=timeout, transport=transport)
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._max_retry_after_wait = max_retry_after_wait
        self._min_interval = min_request_interval
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_request_at: float | None = None

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "ExchangeHttpClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _throttle(self) -> None:
        if self._last_request_at is not None and self._min_interval > 0:
            wait = self._min_interval - (self._monotonic() - self._last_request_at)
            if wait > 0:
                self._sleep(wait)
        self._last_request_at = self._monotonic()

    def _backoff(self, attempt: int) -> float:
        return min(self._backoff_max, self._backoff_base * (2 ** (attempt - 1)))

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        last_error: ExternalServiceError | None = None

        for attempt in range(1, self._max_attempts + 1):
            self._throttle()
            try:
                response = self._client.get(path, params=params)
            except httpx.TransportError as exc:
                last_error = ExternalServiceError(
                    f"{self.service} request to {path} failed: {type(exc).__name__}",
                    service=self.service,
                )
                delay = self._backoff(attempt)
            else:
                status = response.status_code
                if status < 400:
                    try:
                        return response.json()
                    except ValueError:
                        raise ExternalServiceError(
                            f"{self.service} returned invalid JSON for {path}",
                            service=self.service,
                            status_code=status,
                        ) from None

                try:
                    retry_after = parse_retry_after(response.headers.get("Retry-After"))
                    malformed = False
                except InvalidRetryAfterError:
                    retry_after, malformed = None, True
                if status == 418:
                    raise RateLimitedError(
                        f"{self.service} has banned this IP (HTTP 418) for {path}",
                        service=self.service,
                        status_code=status,
                        retry_after=retry_after,
                    )
                if status == 429 and malformed:
                    raise RateLimitedError(
                        f"{self.service} rate limit exceeded for {path} "
                        f"(malformed Retry-After header)",
                        service=self.service,
                        status_code=status,
                        retry_after_malformed=True,
                    )
                if status == 429:
                    last_error = RateLimitedError(
                        f"{self.service} rate limit exceeded for {path}",
                        service=self.service,
                        status_code=status,
                        retry_after=retry_after,
                    )
                    if retry_after is not None and retry_after > self._max_retry_after_wait:
                        raise last_error  # never retry earlier, never block for long
                    delay = retry_after if retry_after is not None else self._backoff(attempt)
                elif status >= 500:
                    last_error = ExternalServiceError(
                        f"{self.service} server error {status} for {path}",
                        service=self.service,
                        status_code=status,
                    )
                    delay = self._backoff(attempt)
                else:
                    raise ExternalServiceError(
                        f"{self.service} rejected request to {path} (HTTP {status})",
                        service=self.service,
                        status_code=status,
                    )

            if attempt < self._max_attempts:
                logger.warning(
                    "Retrying %s %s after %s (attempt %d/%d, sleeping %.2fs)",
                    self.service, path, last_error, attempt, self._max_attempts, delay,
                )
                self._sleep(delay)

        assert last_error is not None
        raise last_error


class InvalidRetryAfterError(ValueError):
    """A Retry-After header is present but is neither delay-seconds nor an HTTP-date."""


_DELAY_SECONDS = re.compile(r"[0-9]+")
# asctime-date (RFC 9110 5.6.7): "Sun Nov  6 08:49:37 1994", implicitly GMT.
_ASCTIME = re.compile(
    r"[A-Z][a-z]{2} [A-Z][a-z]{2} [ 0-9][0-9] [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}")


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Seconds to wait from a Retry-After header (RFC 9110 section 10.2.3).

    None when the header is absent. Accepted forms: non-negative integer
    delay-seconds ("120"), or an HTTP-date in one of the three RFC 9110 formats
    (IMF-fixdate / RFC 850 ending in "GMT", or asctime, which is implicitly GMT);
    a date in the past means 0. Anything else (fractions, signs, NaN, Infinity,
    other zones or offsets, unparsable dates) raises InvalidRetryAfterError: a
    present but malformed header is never treated as missing.
    """
    if value is None:
        return None
    text = value.strip()
    if _DELAY_SECONDS.fullmatch(text):
        seconds = int(text)
        return float(seconds) if seconds < 10**15 else math.inf  # absurd but well-formed
    asctime = _ASCTIME.fullmatch(text) is not None
    if not (asctime or text.endswith(" GMT")):
        raise InvalidRetryAfterError("Retry-After is not delay-seconds or an HTTP-date")
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        raise InvalidRetryAfterError("Retry-After is not delay-seconds or an HTTP-date") from None
    if when is None:
        raise InvalidRetryAfterError("Retry-After is not delay-seconds or an HTTP-date")
    if when.tzinfo is None:
        if not asctime:
            raise InvalidRetryAfterError("Retry-After HTTP-date has no valid zone")
        when = when.replace(tzinfo=UTC)  # asctime-date is GMT by definition
    reference = datetime.now(UTC) if now is None else now
    return max(0.0, (when - reference).total_seconds())
