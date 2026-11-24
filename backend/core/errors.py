"""Domain exception hierarchy.

Lower layers raise these; the API layer (later phase) maps them to HTTP errors.
Messages must never contain credentials or raw upstream response bodies.
"""

import math


class AnalysinError(Exception):
    """Base class for all application errors.

    `code` is the stable, machine-readable error code the API layer returns;
    subclasses override it for more specific cases.
    """

    code = "internal_error"
    # Optional safe, structured detail for clients (API `error.details`); 4xx only.
    details: list[dict[str, str]] | None = None


class ValidationError(AnalysinError):
    """Input data failed domain validation."""

    code = "validation_error"


class NotFoundError(AnalysinError):
    """A requested entity does not exist."""

    code = "not_found"


class ConflictError(AnalysinError):
    """The request conflicts with the current state of a resource (HTTP 409)."""

    code = "conflict"


class PayloadTooLargeError(AnalysinError):
    """The request body, or an uploaded file, exceeds a size limit (HTTP 413)."""

    code = "payload_too_large"


class UnsupportedMediaTypeError(AnalysinError):
    """The request body, or an uploaded file, has a type the endpoint does not accept (HTTP 415)."""

    code = "unsupported_media_type"


class AuthenticationError(AnalysinError):
    """Missing or invalid client credentials (HTTP 401)."""

    code = "unauthorized"


class ForbiddenError(AnalysinError):
    """Valid credentials, but not allowed to perform this action (HTTP 403)."""

    code = "forbidden"


class ServiceNotConfiguredError(AnalysinError):
    """A required server-side setting is missing; the request cannot be served (HTTP 503)."""

    code = "service_not_configured"


class ExternalServiceError(AnalysinError):
    """An upstream service (exchange, data provider, LLM) failed."""

    def __init__(self, message: str, *, service: str, status_code: int | None = None):
        super().__init__(message)
        self.service = service
        self.status_code = status_code


class RateLimitedError(ExternalServiceError):
    """Upstream rejected the request because of rate limiting."""

    def __init__(
        self,
        message: str,
        *,
        service: str,
        status_code: int | None = None,
        retry_after: float | None = None,
        retry_after_malformed: bool = False,
    ):
        super().__init__(message, service=service, status_code=status_code)
        # Seconds the server asked us to wait (None: no usable Retry-After header).
        self.retry_after = retry_after
        # True when a Retry-After header was present but invalid: callers must not
        # guess a delay (T6.5 fails such a job closed instead of retrying early).
        self.retry_after_malformed = retry_after_malformed


class ExchangeCooldownError(RateLimitedError):
    """No request was sent: the exchange is in a rate-limit cooldown (TD-61).

    Raised by the worker's market-data refresh (backend/jobs/cooldown.py) instead of
    contacting an exchange that recently rate-limited it. `original_error_code` is
    the job-failure classification of the rate limit that started the cooldown
    (`upstream_rate_limited`, `upstream_retry_after_exceeded` or `upstream_banned`),
    which backend/jobs/policy.classify() keeps; `retry_after` is the remaining
    cooldown in seconds.
    """

    def __init__(self, exchange: str, remaining: float, *, status_code: int | None,
                 original_error_code: str):
        super().__init__(
            f"{exchange} requests paused by a rate-limit cooldown ({original_error_code}, "
            f"{math.ceil(remaining)} s left); no request sent",
            service=exchange, status_code=status_code, retry_after=remaining)
        self.remaining = remaining
        self.original_error_code = original_error_code
