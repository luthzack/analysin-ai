"""POST /api/v1/analysis-jobs/{job_id}/interpretation: on-demand AI interpretation.

Takes a job id only (no body). Interprets the stored evidence of a SUCCEEDED
analysis job with Gemini text (backend.ai.service.interpret_job); never creates or
changes a job or its result, never reads the screenshot, never fetches market data.
One Gemini request at most per call (no retry); validated answers are cached per
job + evidence + provider + model + prompt + schema (process-local).

The response keeps the backend's facts and known gaps (`evidence`) apart from the
model's output (`interpretation`, `uncertainties`, `missing_evidence`) and names
the provider, model and versions (`metadata`).

Errors (always the standard error envelope; never the key, raw Gemini responses
or transport details):

| HTTP | code                                                                  |
|------|-----------------------------------------------------------------------|
| 401  | unauthorized (service token)                                          |
| 404  | job_not_found                                                         |
| 409  | job_not_finished, job_failed, job_cancelled                           |
| 429  | interpretation_request_limit_reached              (+ Retry-After)     |
| 500  | invalid_stored_evidence                                               |
| 502  | interpretation_upstream_unavailable, interpretation_provider_auth_failed, |
|      | interpretation_model_not_found, interpretation_request_rejected,      |
|      | interpretation_output_blocked, interpretation_output_invalid,         |
|      | interpretation_rejected (schema or grounding check failed)            |
| 503  | interpretation_provider_unavailable, interpretation_rate_limited,     |
|      | interpretation_quota_exhausted, service_auth_not_configured (+ Retry-After when known) |
| 504  | interpretation_timeout                                                |

Retry-After is sent only with 429/503, only for a finite, non-negative number of
seconds, rounded up and capped at 21600 (6 h); anything else is dropped.
"""

import logging
import math
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.ai.evidence import Fact
from backend.ai.gemini_text import InterpretationProviderError, InterpretationUnavailableError
from backend.ai.interpreter import InterpretationError
from backend.ai.providers import interpretation_provider
from backend.ai.schema import InterpretationItem, Scenario
from backend.ai.service import (
    INTERPRETATION_RESPONSE_VERSION,
    InterpretationCache,
    JobInterpretation,
    ProviderFactory,
    interpret_job,
    shared_interpretation_cache,
)
from backend.api.auth import require_service_or_robot_token
from backend.api.errors import ErrorBody, ErrorResponse, request_id
from backend.core.config import Settings, get_settings
from backend.database.dependencies import get_db
from backend.jobs.result import InvalidStoredEvidenceError, utc_z

logger = logging.getLogger(__name__)

MAX_RETRY_AFTER_SECONDS = 21_600  # 6 h, the guard's longest cooldown
MAX_ISSUES, MAX_ISSUE_LENGTH = 10, 200

STATUS_BY_CODE: dict[str, int] = {
    "interpretation_provider_unavailable": 503,
    "interpretation_request_limit_reached": 429,
    "interpretation_rate_limited": 503,
    "interpretation_quota_exhausted": 503,
    "interpretation_upstream_unavailable": 502,
    "interpretation_timeout": 504,
    "interpretation_provider_auth_failed": 502,
    "interpretation_model_not_found": 502,
    "interpretation_request_rejected": 502,
    "interpretation_output_blocked": 502,
    "interpretation_output_invalid": 502,
    "interpretation_rejected": 502,
    "invalid_stored_evidence": 500,
}
MESSAGES: dict[str, str] = {
    "interpretation_provider_unavailable": "AI interpretation is not enabled on this server",
    "interpretation_request_limit_reached": "Today's AI request limit is used up",
    "interpretation_rate_limited": "The AI provider is limiting requests",
    "interpretation_quota_exhausted": "The AI provider's quota is used up",
    "interpretation_upstream_unavailable": "The AI provider could not be reached",
    "interpretation_timeout": "The AI provider did not answer in time",
    "interpretation_provider_auth_failed": "The AI provider rejected the server's credentials",
    "interpretation_model_not_found": "The configured AI model was not found",
    "interpretation_request_rejected": "The AI provider rejected the request",
    "interpretation_output_blocked": "The AI provider blocked its answer",
    "interpretation_output_invalid": "The AI provider returned no usable answer",
    "interpretation_rejected": "The AI answer did not pass the schema or grounding checks",
    "invalid_stored_evidence": "The stored analysis evidence could not be read",
}

router = APIRouter(
    prefix="/analysis-jobs",
    tags=["interpretation"],
    dependencies=[Depends(require_service_or_robot_token)],
    responses={
        401: {"model": ErrorResponse, "description": "Missing or invalid bearer token"},
        503: {"model": ErrorResponse, "description": "Service authentication not configured"},
    },
)


def get_text_provider_factory() -> ProviderFactory:
    """Production: the configured text provider (Gemini by default; overridable in tests)."""
    return interpretation_provider


def get_interpretation_cache() -> InterpretationCache:
    """The process-wide interpretation cache (overridable in tests)."""
    return shared_interpretation_cache()


class MarketOut(BaseModel):
    exchange: str
    market_type: str
    symbol: str
    interval: str
    as_of: str  # open time of the last analysed candle (ISO 8601 UTC, "Z")
    candle_count: int


class FactOut(BaseModel):
    id: str
    category: str
    statement: str
    source: str
    values: dict[str, float]


class EvidenceOut(BaseModel):
    """Backend facts, exactly as the analysis job stored them (not model output)."""

    source: str = "analysis_job_result"
    facts: list[FactOut]
    known_gaps: list[str]
    parameters: dict[str, int | float]


class InterpretationOut(BaseModel):
    """Model output that passed the schema and grounding checks; not facts."""

    source: str = "language_model"
    summary: str
    interpretations: list[InterpretationItem]
    scenarios: list[Scenario]


class MetadataOut(BaseModel):
    provider: str
    model: str
    prompt_version: str
    schema_sha256: str
    evidence_sha256: str
    response_version: int
    generated_at: datetime
    cached: bool


class JobInterpretationOut(BaseModel):
    job_id: uuid.UUID
    market: MarketOut
    evidence: EvidenceOut
    interpretation: InterpretationOut
    uncertainties: list[str]  # from the model
    missing_evidence: list[str]  # from the model
    metadata: MetadataOut


def to_response(record: JobInterpretation) -> JobInterpretationOut:
    pack, answer = record.evidence, record.interpretation
    return JobInterpretationOut(
        job_id=uuid.UUID(record.job_id),
        market=MarketOut(exchange=pack.exchange, market_type=pack.market_type,
                         symbol=pack.symbol, interval=pack.interval,
                         as_of=utc_z(pack.as_of, "evidence.as_of"),
                         candle_count=pack.candle_count),
        evidence=EvidenceOut(facts=[_fact(f) for f in pack.facts],
                             known_gaps=list(pack.known_gaps),
                             parameters=dict(pack.parameters)),
        interpretation=InterpretationOut(summary=answer.summary,
                                         interpretations=list(answer.interpretations),
                                         scenarios=list(answer.scenarios)),
        uncertainties=list(answer.uncertainties),
        missing_evidence=list(answer.missing_evidence),
        metadata=MetadataOut(provider=record.provider, model=record.model,
                             prompt_version=record.prompt_version,
                             schema_sha256=record.schema_sha256,
                             evidence_sha256=record.evidence_sha256,
                             response_version=INTERPRETATION_RESPONSE_VERSION,
                             generated_at=record.generated_at, cached=record.cached))


def _fact(fact: Fact) -> FactOut:
    return FactOut(id=fact.id, category=fact.category, statement=fact.statement,
                   source=fact.source, values=dict(fact.values))


def retry_after_header(value: object) -> str | None:
    """Whole seconds for Retry-After, or None for anything not a finite number >= 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return str(min(math.ceil(value), MAX_RETRY_AFTER_SECONDS))


def _safe_issues(issues: object) -> list[dict[str, str]]:
    if not isinstance(issues, list):
        return []
    return [{"issue": str(issue)[:MAX_ISSUE_LENGTH]} for issue in issues[:MAX_ISSUES]]


def _failure(request: Request, code: str, *, retry_after: object = None,
             issues: object = None) -> JSONResponse:
    status = STATUS_BY_CODE.get(code, 502)
    headers = None
    if status in (429, 503) and (seconds := retry_after_header(retry_after)) is not None:
        headers = {"Retry-After": seconds}
    details = _safe_issues(issues) or None
    logger.warning("Interpretation failed", extra={
        "request_id": request_id(request), "interpretation_error": code, "http_status": status})
    body = ErrorResponse(error=ErrorBody(code=code, message=MESSAGES.get(code, "AI request failed"),
                                         request_id=request_id(request), details=details))
    return JSONResponse(body.model_dump(mode="json"), status_code=status, headers=headers)


@router.post(
    "/{job_id}/interpretation",
    response_model=JobInterpretationOut,
    responses={
        404: {"model": ErrorResponse, "description": "job_not_found"},
        409: {"model": ErrorResponse,
              "description": "job_not_finished, job_failed or job_cancelled"},
        429: {"model": ErrorResponse, "description": "interpretation_request_limit_reached"},
        500: {"model": ErrorResponse, "description": "invalid_stored_evidence"},
        502: {"model": ErrorResponse, "description": "AI provider or answer failure"},
        503: {"model": ErrorResponse, "description": "AI unavailable or rate limited"},
        504: {"model": ErrorResponse, "description": "interpretation_timeout"},
    },
)
def interpret_analysis_job(
    request: Request,
    job_id: str,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    provider_factory: Callable[[Any], Any] = Depends(get_text_provider_factory),
    cache: InterpretationCache = Depends(get_interpretation_cache),
):
    try:
        record = interpret_job(db, job_id, settings=settings,
                               provider_factory=provider_factory, cache=cache)
    except InterpretationUnavailableError:
        return _failure(request, "interpretation_provider_unavailable")
    except InterpretationProviderError as error:
        return _failure(request, error.code, retry_after=error.retry_after,
                        issues=error.issues)
    except InterpretationError as error:
        return _failure(request, "interpretation_rejected", issues=error.issues)
    except InvalidStoredEvidenceError:
        logger.error("Stored evidence is invalid", extra={"request_id": request_id(request)})
        return _failure(request, "invalid_stored_evidence")
    # job_not_found (404) and job_not_finished / job_failed / job_cancelled (409)
    # propagate to the global handler, which maps them like the result endpoint.
    return to_response(record)
