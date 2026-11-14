"""Domain exception hierarchy.

Lower layers raise these; the API layer (later phase) maps them to HTTP errors.
Messages must never contain credentials or raw upstream response bodies.
"""


class AnalysinError(Exception):
    """Base class for all application errors."""


class ValidationError(AnalysinError):
    """Input data failed domain validation."""


class NotFoundError(AnalysinError):
    """A requested entity does not exist."""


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
    ):
        super().__init__(message, service=service, status_code=status_code)
        self.retry_after = retry_after
