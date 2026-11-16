"""Version 1 of the HTTP API (`/api/v1`)."""

from fastapi import APIRouter

from backend.api.v1 import analysis_jobs


router = APIRouter(prefix="/api/v1")
router.include_router(analysis_jobs.router)
