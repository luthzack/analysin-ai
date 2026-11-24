"""/api/v1/analysis-jobs: submit an analysis job, read its status and result (T6.1).

Jobs are only queued here; executing them is the worker's job (T6.2/T6.5). Until
a worker has finished a job, its result endpoint answers 409.

`error_code` in the status response (T6.5, J-1):
- QUEUED or RUNNING with a non-null `error_code`: the previous attempt failed with
  a retryable error and the job is waiting for, or running, its retry;
- FAILED with a non-null `error_code`: the job failed permanently (permanent error
  or retries exhausted);
- SUCCEEDED: always null (cleared on success).

Screenshot reference (T-SS2): an optional `screenshot_id` (from POST
/api/v1/screenshots) must be 64 lowercase hex characters (422 invalid_request)
and must exist in the configured screenshot storage (404 screenshot_not_found;
503 screenshot_storage_unavailable when storage is not usable). It is checked
before the job is created or an idempotent replay is looked up. Without a
screenshot, nothing here touches screenshot storage.
"""

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.api.auth import require_service_or_robot_token
from backend.api.errors import ErrorResponse
from backend.core.config import Settings, get_settings
from backend.database.dependencies import get_db
from backend.jobs.payload import AnalysisJobRequest
from backend.jobs.policy import JobStatus
from backend.jobs.service import (
    JobSnapshot,
    create_analysis_job,
    get_analysis_job,
    get_analysis_job_result,
)
from backend.screenshots.storage import open_store


PATH = "/api/v1/analysis-jobs"
REPLAYED_HEADER = "Idempotent-Replayed"

router = APIRouter(
    prefix="/analysis-jobs",
    tags=["analysis-jobs"],
    dependencies=[Depends(require_service_or_robot_token)],
    responses={
        401: {"model": ErrorResponse, "description": "Missing or invalid bearer token"},
        422: {"model": ErrorResponse, "description": "Invalid request"},
        503: {"model": ErrorResponse, "description": "Service authentication not configured"},
    },
)


class AnalysisJobStatus(BaseModel):
    job_id: uuid.UUID
    status: JobStatus
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    # FAILED: why it failed permanently. QUEUED/RUNNING: why the previous attempt
    # failed (a retry is pending or running). SUCCEEDED: always None.
    error_code: str | None


class AnalysisJobResult(BaseModel):
    job_id: uuid.UUID
    status: JobStatus
    completed_at: datetime | None
    result: dict[str, Any]


def _status(job: JobSnapshot) -> AnalysisJobStatus:
    return AnalysisJobStatus(
        job_id=job.public_id, status=job.status, created_at=job.created_at,
        started_at=job.started_at, completed_at=job.completed_at, error_code=job.error_code)


@router.post(
    "",
    status_code=202,
    response_model=AnalysisJobStatus,
    responses={
        200: {"model": AnalysisJobStatus,
              "description": f"Idempotent replay ({REPLAYED_HEADER}: true)"},
        404: {"model": ErrorResponse, "description": "screenshot_not_found"},
        409: {"model": ErrorResponse, "description": "idempotency_conflict"},
    },
)
def submit_analysis_job(
    request: AnalysisJobRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AnalysisJobStatus:
    if request.screenshot_id is not None:
        # Raises ScreenshotNotFoundError (404) or ScreenshotStorageUnavailableError (503).
        open_store(settings.SCREENSHOT_STORAGE_DIR).get(request.screenshot_id)
    creation = create_analysis_job(db, request, idempotency_key)
    if creation.created:
        response.status_code = 202
        response.headers["Location"] = f"{PATH}/{creation.job.public_id}"
    else:
        response.status_code = 200
        response.headers[REPLAYED_HEADER] = "true"
    return _status(creation.job)


@router.get(
    "/{job_id}",
    response_model=AnalysisJobStatus,
    responses={404: {"model": ErrorResponse, "description": "job_not_found"}},
)
def read_analysis_job(job_id: str, db: Session = Depends(get_db)) -> AnalysisJobStatus:
    return _status(get_analysis_job(db, job_id))


@router.get(
    "/{job_id}/result",
    response_model=AnalysisJobResult,
    responses={
        404: {"model": ErrorResponse, "description": "job_not_found"},
        409: {"model": ErrorResponse,
              "description": "job_not_finished, job_failed or job_cancelled"},
    },
)
def read_analysis_job_result(job_id: str, db: Session = Depends(get_db)) -> AnalysisJobResult:
    job = get_analysis_job_result(db, job_id)
    return AnalysisJobResult(job_id=job.public_id, status=job.status,
                             completed_at=job.completed_at, result=job.result)
