"""Read-only access to analysis jobs for workflow runs (no job is created or changed)."""

import uuid

from sqlalchemy.orm import Session

from backend.database.repositories.job_repository import get_job_by_public_id
from backend.database.unit_of_work import transaction
from backend.jobs.payload import JOB_TYPE
from backend.jobs.policy import JobStatus
from backend.jobs.service import JobNotFoundError
from backend.workflows.service import JobView


class DatabaseJobGateway:
    def __init__(self, session: Session):
        self._session = session

    def job(self, job_id: str) -> JobView:
        try:
            public_id = uuid.UUID(job_id)
        except (ValueError, TypeError, AttributeError):
            raise JobNotFoundError("Analysis job not found") from None
        with transaction(self._session):
            job = get_job_by_public_id(self._session, public_id, job_type=JOB_TYPE)
            if job is None:
                raise JobNotFoundError("Analysis job not found")
            return JobView(job_id=str(job.public_id), status=JobStatus(job.status),
                           payload=dict(job.payload), result=job.result,
                           completed_at=job.completed_at)
