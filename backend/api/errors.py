"""Structured API errors and request IDs.

Every error response under /api/ has the same shape, which clients such as
UiPath can rely on:

    {"error": {"code": "not_found", "message": "...", "request_id": "...",
               "details": [...] | null}}

Each response carries an `X-Request-ID` header (the client's own if it sent a
valid one). Unexpected exceptions return a generic 500 without internals and are
logged with the request ID. Routes outside /api/ keep FastAPI's default
behaviour.
"""

import logging
import math
import re
import uuid
from typing import Any

from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.core.errors import (
    AnalysinError,
    AuthenticationError,
    ConflictError,
    ExternalServiceError,
    ForbiddenError,
    NotFoundError,
    PayloadTooLargeError,
    RateLimitedError,
    ServiceNotConfiguredError,
    UnsupportedMediaTypeError,
    ValidationError,
)
from fastapi import FastAPI, Request
from pydantic import BaseModel

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
API_PREFIX = "/api/"

_STATUS_CODES = {
    400: "bad_request", 401: "unauthorized", 403: "forbidden", 404: "not_found",
    405: "method_not_allowed", 409: "conflict", 413: "payload_too_large",
    415: "unsupported_media_type", 422: "invalid_request",
    429: "rate_limited", 500: "internal_error", 503: "service_unavailable",
}


class ErrorBody(BaseModel):
    code: str
    message: str
    request_id: str
    details: list[dict[str, Any]] | None = None


class ErrorResponse(BaseModel):
    """Documented in OpenAPI for every /api/ route."""

    error: ErrorBody


def request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "unknown")


def _error(request: Request, status: int, code: str, message: str,
           details: list[dict[str, Any]] | None = None,
           headers: dict[str, str] | None = None) -> JSONResponse:
    body = ErrorResponse(error=ErrorBody(code=code, message=message,
                                         request_id=request_id(request), details=details))
    return JSONResponse(body.model_dump(), status_code=status, headers=headers)


def _is_api(request: Request) -> bool:
    return request.url.path.startswith(API_PREFIX)


def _map_domain_error(exc: AnalysinError) -> tuple[int, str, str, dict[str, str] | None]:
    # Specific subclasses carry their own `code` (e.g. "job_not_found",
    # "idempotency_conflict"); the base classes keep their historical codes.
    if isinstance(exc, ValidationError):
        return 422, exc.code, str(exc), None
    if isinstance(exc, NotFoundError):
        return 404, exc.code, str(exc), None
    if isinstance(exc, ConflictError):
        return 409, exc.code, str(exc), None
    if isinstance(exc, PayloadTooLargeError):
        return 413, exc.code, str(exc), None
    if isinstance(exc, UnsupportedMediaTypeError):
        return 415, exc.code, str(exc), None
    if isinstance(exc, AuthenticationError):
        return 401, exc.code, str(exc), {"WWW-Authenticate": "Bearer"}
    if isinstance(exc, ForbiddenError):
        return 403, exc.code, str(exc), None
    if isinstance(exc, ServiceNotConfiguredError):
        return 503, exc.code, str(exc), None
    if isinstance(exc, RateLimitedError):
        seconds = _retry_after_seconds(exc.retry_after)
        headers = {"Retry-After": str(seconds)} if seconds is not None else None
        return 503, "upstream_rate_limited", f"{exc.service} is rate limiting requests", headers
    if isinstance(exc, ExternalServiceError):
        return 502, "upstream_error", f"{exc.service} request failed", None
    return 500, "internal_error", "Internal server error", None


def _retry_after_seconds(value: object) -> int | None:
    """Whole seconds for a Retry-After header, rounded up; None if not a finite value >= 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return math.ceil(value)


def install_error_handling(app: FastAPI) -> None:
    @app.middleware("http")
    async def assign_request_id(request: Request, call_next):
        incoming = request.headers.get(REQUEST_ID_HEADER, "")
        rid = incoming if _VALID_REQUEST_ID.match(incoming) else uuid.uuid4().hex
        request.state.request_id = rid
        try:
            response = await call_next(request)
        except Exception:
            # Unhandled errors raised inside the app; FastAPI's handler for
            # Exception does not run before middleware, so map them here.
            logger.exception("Unhandled error", extra={"request_id": rid,
                                                       "path": request.url.path})
            if not _is_api(request):
                raise
            response = _error(request, 500, "internal_error", "Internal server error")
        response.headers[REQUEST_ID_HEADER] = rid
        return response

    @app.exception_handler(AnalysinError)
    async def handle_domain_error(request: Request, exc: AnalysinError):
        status, code, message, headers = _map_domain_error(exc)
        if status >= 500:
            logger.error("Request failed: %s", type(exc).__name__,
                         extra={"request_id": request_id(request), "path": request.url.path})
        details = getattr(exc, "details", None) if status < 500 else None
        return _error(request, status, code, message, details=details, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request: Request, exc: RequestValidationError):
        if not _is_api(request):
            return await request_validation_exception_handler(request, exc)
        details = [
            {"location": ".".join(str(p) for p in e.get("loc", ())), "message": e.get("msg", "")}
            for e in exc.errors()
        ]
        return _error(request, 422, "invalid_request", "Request validation failed", details)

    @app.exception_handler(StarletteHTTPException)
    async def handle_http(request: Request, exc: StarletteHTTPException):
        if not _is_api(request):
            return await http_exception_handler(request, exc)
        code = _STATUS_CODES.get(exc.status_code, "error")
        message = exc.detail if isinstance(exc.detail, str) else code.replace("_", " ")
        return _error(request, exc.status_code, code, message,
                      headers=getattr(exc, "headers", None))
