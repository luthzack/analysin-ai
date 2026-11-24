"""Version 1 of the HTTP API (`/api/v1`)."""

from fastapi import APIRouter

from backend.api.v1 import (
    analysis_jobs,
    interpretation,
    screenshot_extraction,
    screenshots,
    workflow_runs,
)


router = APIRouter(prefix="/api/v1")
router.include_router(analysis_jobs.router)
router.include_router(interpretation.router)
router.include_router(screenshots.router)
router.include_router(screenshot_extraction.router)
router.include_router(workflow_runs.router)
