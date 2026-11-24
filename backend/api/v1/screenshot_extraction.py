"""POST /api/v1/screenshots/{screenshot_id}/extraction: Gemini chart extraction (T8.6).

Reads the stored screenshot, asks Gemini (the only enabled vision provider) for
the chart metadata it can see, validates the reply against VisionExtraction and
returns it with a deterministic, *unconfirmed* market candidate. It never creates
an analysis job: the user confirms or corrects the values and then submits
POST /api/v1/analysis-jobs with `screenshot_id` (see docs/SCREENSHOTS.md).

    200  extraction (fresh, or the stored one: `cached`)    ?refresh=true forces a call
    401  unauthorized                  422  invalid_screenshot_id | invalid_vision_input
    404  screenshot_not_found          429  vision_request_limit_reached (local daily cap)
    500  internal_error (stored file does not match its id)
    502  vision_output_invalid | vision_output_blocked | vision_provider_auth_failed |
         vision_model_not_found | vision_request_rejected | vision_upstream_unavailable |
         vision_provider_error
    503  vision_provider_unavailable (disabled / not configured) | vision_rate_limited |
         vision_quota_exhausted | screenshot_storage_unavailable   (+ Retry-After if known)
    504  vision_timeout

Every vision failure carries `details: [{"fallback": "manual_entry"}]`: the
client then asks the user for the values instead. No other provider is tried.
"""

import logging
import math
from datetime import datetime
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from backend.api.auth import require_service_or_robot_token
from backend.api.errors import ErrorBody, ErrorResponse, request_id
from backend.core.config import Settings, get_settings
from backend.core.errors import AnalysinError, ExternalServiceError, RateLimitedError
from backend.screenshots.storage import (
    InvalidScreenshotIdError,
    is_valid_screenshot_id,
    open_store,
)
from backend.vision.config import gemini_config
from backend.vision.gemini import GeminiVisionProvider
from backend.vision.limits import VisionRequestGuard, shared_gemini_guard
from backend.vision.normalize import market_candidate
from backend.vision.provider import MANUAL_FALLBACK, VisionError, VisionInputError
from backend.vision.schema import EXTRACTION_SCHEMA_VERSION, VisionExtraction
from backend.vision.service import run_extraction

logger = logging.getLogger(__name__)

JOBS_PATH = "/api/v1/analysis-jobs"
CONFIRMATION_FIELDS = ("exchange", "market_type", "symbol", "interval")

router = APIRouter(
    prefix="/screenshots",
    tags=["screenshots"],
    dependencies=[Depends(require_service_or_robot_token)],
)

def get_vision_guard() -> VisionRequestGuard:
    """The process-wide Gemini guard shared with every other Gemini caller
    (`shared_gemini_guard()`); overridable in tests."""
    return shared_gemini_guard()


def get_gemini_transport() -> httpx.BaseTransport | None:
    """None: the real network transport. Tests override this with a MockTransport."""
    return None


class MarketCandidateOut(BaseModel):
    exchange: str | None
    market_type: Literal["SPOT"] | None
    symbol: str | None
    base: str | None
    quote: str | None
    interval: str | None
    confidence: dict[str, float]
    issues: list[str]
    is_complete: bool
    confirmed: Literal[False] = False


class ConfirmationContract(BaseModel):
    required: Literal[True] = True
    submit_to: str = JOBS_PATH
    fields: list[str] = list(CONFIRMATION_FIELDS)
    note: str = ("Candidate values only. Show them to the user, let the user confirm or "
                 "correct exchange, market_type, symbol and interval, then submit "
                 f"POST {JOBS_PATH} with those values and this screenshot_id.")


class ScreenshotExtractionResponse(BaseModel):
    screenshot_id: str
    extraction_schema_version: int
    extraction: VisionExtraction
    candidate: MarketCandidateOut
    provider: str
    model: str
    prompt_version: str
    extracted_at: datetime
    cached: bool
    stored: bool
    requires_confirmation: Literal[True] = True
    confirmation: ConfirmationContract = ConfirmationContract()


def _seconds(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return math.ceil(value) if math.isfinite(value) and value >= 0 else None


def vision_failure(error: BaseException) -> tuple[int, str, str, int | None]:
    """HTTP status, error code, safe message and Retry-After seconds of a vision failure."""
    retry = _seconds(getattr(error, "retry_after", None))
    if isinstance(error, VisionInputError):
        return 422, error.code, str(error), None
    if isinstance(error, RateLimitedError):
        code = getattr(error, "code", "")
        code = code if code == "vision_quota_exhausted" else "vision_rate_limited"
        message = ("Gemini quota is exhausted" if code == "vision_quota_exhausted"
                   else "Gemini is rate limiting requests")
        return 503, code, message, retry
    if isinstance(error, ExternalServiceError):
        code = getattr(error, "code", "")
        code = code if code.startswith("vision_") else "vision_upstream_unavailable"
        return 502, code, str(error), None
    if isinstance(error, TimeoutError):
        return 504, "vision_timeout", "Gemini request timed out", None
    if isinstance(error, ConnectionError):
        return 502, "vision_upstream_unavailable", "Gemini could not be reached", None
    if isinstance(error, VisionError):
        status = {"vision_request_limit_reached": 429, "vision_rate_limited": 503,
                  "vision_quota_exhausted": 503, "vision_upstream_unavailable": 503,
                  "vision_provider_not_allowed": 503}.get(error.code, 502)
        return status, error.code, str(error), retry
    return 502, "vision_provider_error", "Vision provider failed", None


def _failure_response(request: Request, error: BaseException) -> JSONResponse:
    status, code, message, retry = vision_failure(error)
    logger.warning("Screenshot extraction failed", extra={
        "request_id": request_id(request), "vision_error": code, "http_status": status})
    details: list[dict[str, Any]] = [{"fallback": MANUAL_FALLBACK}]
    issues = getattr(error, "issues", None)
    if isinstance(issues, list):
        details += [{"issue": str(issue)[:200]} for issue in issues[:10]]
    body = ErrorResponse(error=ErrorBody(code=code, message=message,
                                         request_id=request_id(request), details=details))
    headers = {"Retry-After": str(retry)} if retry is not None and status in (429, 503) else None
    return JSONResponse(body.model_dump(), status_code=status, headers=headers)


def _vision_unavailable(request: Request, error: AnalysinError) -> JSONResponse:
    body = ErrorResponse(error=ErrorBody(code=error.code, message=str(error),
                                         request_id=request_id(request),
                                         details=[{"fallback": MANUAL_FALLBACK}]))
    return JSONResponse(body.model_dump(), status_code=503)


@router.post(
    "/{screenshot_id}/extraction",
    response_model=ScreenshotExtractionResponse,
    responses={status: {"model": ErrorResponse} for status in (401, 404, 422, 429, 500, 502,
                                                              503, 504)},
)
def extract_screenshot(
    request: Request,
    screenshot_id: str,
    refresh: bool = Query(False, description="Call the provider even if a stored "
                                             "extraction for this model exists"),
    settings: Settings = Depends(get_settings),
    guard: VisionRequestGuard = Depends(get_vision_guard),
    transport: httpx.BaseTransport | None = Depends(get_gemini_transport),
):
    if not is_valid_screenshot_id(screenshot_id):
        raise InvalidScreenshotIdError("screenshot_id must be 64 lowercase hexadecimal characters")
    store = open_store(settings.SCREENSHOT_STORAGE_DIR)
    store.get(screenshot_id)  # 404 before any provider check
    try:
        provider = GeminiVisionProvider(gemini_config(settings), guard, transport=transport)
    except AnalysinError as error:  # disabled, missing key/model, invalid model, cap 0
        return _vision_unavailable(request, error)
    try:
        outcome = run_extraction(store, screenshot_id, provider, refresh=refresh,
                                 max_bytes=getattr(settings, "SCREENSHOT_MAX_BYTES", None))
    except (VisionError, VisionInputError, ExternalServiceError, TimeoutError,
            ConnectionError) as error:
        return _failure_response(request, error)
    candidate = market_candidate(outcome.result.extraction)
    return ScreenshotExtractionResponse(
        screenshot_id=screenshot_id,
        extraction_schema_version=EXTRACTION_SCHEMA_VERSION,
        extraction=outcome.result.extraction,
        candidate=MarketCandidateOut(
            exchange=candidate.exchange, market_type=candidate.market_type,
            symbol=candidate.symbol, base=candidate.base, quote=candidate.quote,
            interval=candidate.interval, confidence=candidate.confidence,
            issues=list(candidate.issues), is_complete=candidate.is_complete),
        provider=outcome.result.provider, model=outcome.result.model,
        prompt_version=outcome.result.prompt_version, extracted_at=outcome.extracted_at,
        cached=outcome.cached, stored=outcome.stored)
