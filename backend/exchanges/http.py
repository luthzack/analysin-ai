"""Shared HTTP client for exchange adapters: timeouts, retries, rate limiting.

Retries apply to transport errors, 5xx and 429 (honouring Retry-After).
HTTP 418 (Binance IP ban) and other 4xx are not retried.
Error messages never include response bodies or query strings.
"""

import logging
import time
from collections.abc import Callable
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
        min_request_interval: float = 0.1,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        self.service = service
        self._client = httpx.Client(base_url=base_url, timeout=timeout, transport=transport)
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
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

                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                if status == 418:
                    raise RateLimitedError(
                        f"{self.service} has banned this IP (HTTP 418) for {path}",
                        service=self.service,
                        status_code=status,
                        retry_after=retry_after,
                    )
                if status == 429:
                    last_error = RateLimitedError(
                        f"{self.service} rate limit exceeded for {path}",
                        service=self.service,
                        status_code=status,
                        retry_after=retry_after,
                    )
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


def _parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None
