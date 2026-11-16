"""Domain exception hierarchy.

Lower layers raise these; the API layer (later phase) maps them to HTTP errors.
Messages must never contain credentials or raw upstream response bodies.
"""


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


class AuthenticationError(AnalysinError):
    """Missing or invalid client credentials (HTTP 401)."""

    code = "unauthorized"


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
