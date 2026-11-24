"""Workflow-run operations: who may do what, in which state.

Roles (enforced by the API's authentication, see backend/api/auth.py):

- website (SERVICE_TOKEN): create, read, confirm the market, cancel, read the report;
- robot (ROBOT_SERVICE_TOKEN): claim, then, presenting the claim token returned by
  the claim (`X-Workflow-Claim-Token`), post the extraction, read the
  confirmation, link the analysis job, advance stages, fail the run, post the
  report. Without the matching claim token every robot write is 403
  `workflow_run_claim_invalid`, so a second robot cannot hijack a run.

Integrity rules beyond the state machine (backend/workflows/schema.py):

- the extraction is recorded once; the confirmation is recorded once and only by
  the website, so neither the robot nor a repeated request can change the
  confirmed market;
- the linked analysis job must exist and its payload must be exactly the
  canonical payload of the confirmed market plus the run's screenshot;
- COLLECTING_INTELLIGENCE requires that job to have SUCCEEDED, and the report's
  technical section is built from that job's stored result, never from the robot;
- the report's intelligence sections come only from the backend's own collection
  (`backend/workflows/intelligence.py`, stored per run); a report request that carries
  intelligence sections is refused (422 robot_intelligence_not_accepted), and while a
  collection is RUNNING the report waits (409 intelligence_collection_running). Without
  any collection (older robot packages) the sections are `unavailable`, not collected;
- likewise the AI interpretation comes from the backend's stored interpretation when the
  run has one (`backend/workflows/ai_interpretation.py`; 409 interpretation_running while
  it runs, 422 robot_interpretation_not_accepted for a robot-supplied one); without one,
  a robot-supplied interpretation is used as before;
- error messages are bounded, single-line text with configured secrets redacted.
"""

import hashlib
import hmac
import json
import logging
import re
import secrets
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import ValidationError as PydanticValidationError

from backend.core.errors import ConflictError, ForbiddenError, ValidationError
from backend.jobs.payload import DEFAULT_LOOKBACK, canonical_payload
from backend.jobs.policy import JobStatus
from backend.workflows.ai_record import load_interpretation, report_ai_section
from backend.workflows.collection import IntelligenceRunningError, report_sections
from backend.workflows.report import (
    SECTION_NAMES,
    ReportSubmission,
    ScreenshotExchange,
    UnifiedReport,
    build_report,
    interpretation_not_collected,
    not_collected,
)
from backend.workflows.schema import (
    MAX_ERROR_MESSAGE,
    TERMINAL,
    AnalysisStatus,
    ConfirmationStatus,
    ConfirmedMetadata,
    ExtractionCandidate,
    ExtractionRecord,
    ExtractionStatus,
    InvalidWorkflowTransitionError,
    ReportStatus,
    RunStatus,
    WorkflowRun,
    check_transition,
)
from backend.workflows.store import (
    WorkflowRunStore,
    WorkflowStateCorruptError,
)

logger = logging.getLogger(__name__)

IDEMPOTENCY_PREFIX = "workflow-run:"
ROBOT_STAGES = frozenset({RunStatus.EXTRACTING, RunStatus.ANALYSIS_RUNNING,
                          RunStatus.COLLECTING_INTELLIGENCE, RunStatus.INTERPRETING})
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class WorkflowClaimInvalidError(ForbiddenError):
    code = "workflow_run_claim_invalid"


class WorkflowRunAlreadyConfirmedError(InvalidWorkflowTransitionError):
    code = "workflow_run_already_confirmed"


class WorkflowExtractionAlreadyRecordedError(InvalidWorkflowTransitionError):
    code = "workflow_extraction_already_recorded"


class WorkflowReportNotReadyError(ConflictError):
    code = "workflow_report_not_ready"


class IdempotencyConflictError(ConflictError):
    code = "idempotency_conflict"


class AnalysisJobMismatchError(ConflictError):
    code = "analysis_job_mismatch"


class AnalysisJobStateError(ConflictError):
    code = "analysis_job_state_mismatch"


class IntelligenceCollectionRunningError(ConflictError):
    code = "intelligence_collection_running"


class RobotIntelligenceNotAcceptedError(ValidationError):
    code = "robot_intelligence_not_accepted"


class RobotInterpretationNotAcceptedError(ValidationError):
    code = "robot_interpretation_not_accepted"


@dataclass(frozen=True)
class JobView:
    """What the workflow needs to know about an analysis job."""

    job_id: str  # canonical lowercase UUID
    status: JobStatus
    payload: dict[str, Any]
    result: dict[str, Any] | None
    completed_at: datetime | None


class AnalysisJobGateway(Protocol):
    def job(self, job_id: str) -> JobView:
        """The job, or JobNotFoundError (404 job_not_found)."""
        ...


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _next(run: WorkflowRun, now: datetime, *, status: RunStatus | None = None,
          **fields: Any) -> WorkflowRun:
    """The next revision of `run`, validated as a whole (invariants included)."""
    data = run.model_dump()
    data.update(fields)
    data["revision"] = run.revision + 1
    data["updated_at"] = now
    if status is not None:
        check_transition(run.status, status)
        data["status"] = status
        data["stage_timestamps"] = run.stamped(status, now)
    return WorkflowRun.model_validate(data)


# --- website -------------------------------------------------------------------------------

def create_run(store: WorkflowRunStore, screenshot_id: str, *,
               idempotency_key: str | None = None, now: Clock = _utc_now,
               new_id: Callable[[], str] = lambda: str(uuid.uuid4())) -> tuple[WorkflowRun, bool]:
    """A new PENDING run (created=True), or the run an Idempotency-Key already created."""
    at = now()
    run = WorkflowRun(run_id=new_id(), revision=1, status=RunStatus.PENDING, created_at=at,
                      updated_at=at, screenshot_id=screenshot_id,
                      stage_timestamps={RunStatus.PENDING: at})
    if idempotency_key is None:
        store.create(run)
        return run, True
    key_hash = _sha256(idempotency_key)
    with store.exclusive():
        bound = store.bound_run(key_hash)
        if bound is None:
            store.create(run)
            bound = store.bind_key(key_hash, run.run_id)
            if bound == run.run_id:
                return run, True
        existing = store.load(bound)
    if existing.screenshot_id != screenshot_id:
        raise IdempotencyConflictError(
            "This Idempotency-Key was already used for a different screenshot")
    return existing, False


def get_run(store: WorkflowRunStore, run_id: str) -> WorkflowRun:
    return store.load(run_id)


def confirm(store: WorkflowRunStore, run_id: str, *, exchange: str, market_type: str,
            symbol: str, interval: str, lookback: int = DEFAULT_LOOKBACK,
            now: Clock = _utc_now) -> WorkflowRun:
    """Record the user's market once (AWAITING_CONFIRMATION -> CONFIRMED)."""
    def change(run: WorkflowRun) -> WorkflowRun:
        if run.confirmation_status is ConfirmationStatus.CONFIRMED:
            raise WorkflowRunAlreadyConfirmedError(
                run.status, RunStatus.CONFIRMED, "The market of this run is already confirmed")
        at = now()
        try:
            metadata = ConfirmedMetadata(exchange=exchange, market_type=market_type,
                                         symbol=symbol, interval=interval, lookback=lookback,
                                         confirmed_at=at)
            metadata.job_request(run.screenshot_id)  # same rules as POST /api/v1/analysis-jobs
        except PydanticValidationError as exc:
            first = exc.errors()[0]
            raise ValidationError(f"Invalid market: {first.get('msg', 'invalid')}") from None
        return _next(run, at, status=RunStatus.CONFIRMED,
                     confirmation_status=ConfirmationStatus.CONFIRMED,
                     confirmed_metadata=metadata)
    return store.update(run_id, change)


def cancel(store: WorkflowRunStore, run_id: str, *, now: Clock = _utc_now) -> WorkflowRun:
    """Website: stop a run (any non-terminal state). A linked analysis job is not cancelled."""
    return store.update(run_id, lambda run: _next(run, now(), status=RunStatus.CANCELLED))


def get_report(store: WorkflowRunStore, run_id: str) -> UnifiedReport:
    run = store.load(run_id)
    if run.status is not RunStatus.COMPLETED:
        raise WorkflowReportNotReadyError("The report of this workflow run is not ready")
    try:
        return UnifiedReport.model_validate(store.load_report(run_id))
    except ValueError:
        logger.error("Stored workflow report invalid", extra={"run_id": run_id})
        raise WorkflowStateCorruptError("stored workflow report is invalid") from None


# --- robot ---------------------------------------------------------------------------------

def claim(store: WorkflowRunStore, run_id: str, robot_id: str, *, now: Clock = _utc_now,
          new_token: Callable[[], str] = lambda: secrets.token_urlsafe(32),
          ) -> tuple[WorkflowRun, str]:
    """PENDING -> CLAIMED. Returns the run and its claim token (shown only here)."""
    token = new_token()

    def change(run: WorkflowRun) -> WorkflowRun:
        return _next(run, now(), status=RunStatus.CLAIMED, robot_id=robot_id,
                     claim_token_sha256=_sha256(token))
    return store.update(run_id, change), token


MAX_LIST_LIMIT = 100


def list_runs(store: WorkflowRunStore, limit: int) -> tuple[list[WorkflowRun], int, int]:
    """(newest runs first, readable total, skipped count). Read-only; bad records skipped.

    Ordered by created_at, then run_id, both descending (deterministic).
    """
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise ValueError("limit out of range")
    runs: list[WorkflowRun] = []
    skipped = 0
    for run_id in store.run_ids():
        try:
            runs.append(store.load(run_id))
        except Exception as exc:  # noqa: BLE001 - one bad record must not hide the others
            skipped += 1
            logger.warning("Workflow run skipped while listing: %s", type(exc).__name__,
                           extra={"run_id": run_id})
    runs.sort(key=lambda r: (r.created_at, r.run_id), reverse=True)
    return runs[:limit], len(runs), skipped


def claim_next(store: WorkflowRunStore, robot_id: str, *, now: Clock = _utc_now,
               new_token: Callable[[], str] = lambda: secrets.token_urlsafe(32),
               ) -> tuple[WorkflowRun, str] | None:
    """Claim the oldest PENDING run, or None. Unreadable records are skipped (logged)."""
    pending: list[WorkflowRun] = []
    for run_id in store.run_ids():
        try:
            run = store.load(run_id)
        except Exception as exc:  # noqa: BLE001 - a bad record must not block the queue
            logger.warning("Workflow run skipped while claiming: %s", type(exc).__name__,
                           extra={"run_id": run_id})
            continue
        if run.status is RunStatus.PENDING:
            pending.append(run)
    for run in sorted(pending, key=lambda r: (r.created_at, r.run_id)):
        try:
            return claim(store, run.run_id, robot_id, now=now, new_token=new_token)
        except InvalidWorkflowTransitionError:
            continue  # claimed or cancelled meanwhile
    return None


def _check_claim(run: WorkflowRun, claim_token: str | None) -> None:
    stored = run.claim_token_sha256
    if (stored is None or not claim_token
            or not hmac.compare_digest(_sha256(claim_token), stored)):
        raise WorkflowClaimInvalidError("Missing or invalid workflow claim token")


def _robot_update(store: WorkflowRunStore, run_id: str, claim_token: str | None,
                  change: Callable[[WorkflowRun], WorkflowRun]) -> WorkflowRun:
    def guarded(run: WorkflowRun) -> WorkflowRun:
        _check_claim(run, claim_token)
        return change(run)
    return store.update(run_id, guarded)


def submit_extraction(store: WorkflowRunStore, run_id: str, claim_token: str | None, *,
                      succeeded: bool, candidate: ExtractionCandidate | None,
                      provider: str | None = None, model: str | None = None,
                      prompt_version: str | None = None, failure_code: str | None = None,
                      now: Clock = _utc_now) -> WorkflowRun:
    """Record the vision outcome once (CLAIMED/EXTRACTING -> AWAITING_CONFIRMATION)."""
    def change(run: WorkflowRun) -> WorkflowRun:
        if run.extraction is not None:
            raise WorkflowExtractionAlreadyRecordedError(
                run.status, RunStatus.AWAITING_CONFIRMATION,
                "The extraction of this run is already recorded")
        at = now()
        record = ExtractionRecord(
            status=ExtractionStatus.SUCCEEDED if succeeded else ExtractionStatus.FAILED,
            candidate=candidate, provider=provider, model=model, prompt_version=prompt_version,
            failure_code=failure_code, submitted_at=at)
        return _next(run, at, status=RunStatus.AWAITING_CONFIRMATION,
                     extraction_status=record.status, extraction=record)
    return _robot_update(store, run_id, claim_token, change)


def read_confirmation(store: WorkflowRunStore, run_id: str,
                      claim_token: str | None) -> WorkflowRun:
    run = store.load(run_id)
    _check_claim(run, claim_token)
    return run


def idempotency_key_for(run_id: str) -> str:
    """The Idempotency-Key the robot uses for the run's analysis job (one job per run)."""
    return f"{IDEMPOTENCY_PREFIX}{run_id}"


def _analysis_status(status: JobStatus) -> AnalysisStatus:
    return AnalysisStatus(status.value)


def link_analysis_job(store: WorkflowRunStore, run_id: str, claim_token: str | None,
                      job_id: str, gateway: AnalysisJobGateway, *,
                      now: Clock = _utc_now) -> WorkflowRun:
    """CONFIRMED -> ANALYSIS_SUBMITTED, only for the job of exactly the confirmed market."""
    job = gateway.job(job_id)

    def change(run: WorkflowRun) -> WorkflowRun:
        check_transition(run.status, RunStatus.ANALYSIS_SUBMITTED)
        assert run.confirmed_metadata is not None  # guaranteed by the CONFIRMED invariant
        expected = canonical_payload(run.confirmed_metadata.job_request(run.screenshot_id))
        if _canonical(job.payload) != _canonical(expected):
            raise AnalysisJobMismatchError(
                "The analysis job does not match the confirmed market and screenshot")
        return _next(run, now(), status=RunStatus.ANALYSIS_SUBMITTED,
                     analysis_job_id=job.job_id, analysis_status=_analysis_status(job.status))
    return _robot_update(store, run_id, claim_token, change)


def advance(store: WorkflowRunStore, run_id: str, claim_token: str | None, target: RunStatus,
            gateway: AnalysisJobGateway, *, now: Clock = _utc_now) -> WorkflowRun:
    """Robot stage changes that carry no data: EXTRACTING, ANALYSIS_RUNNING,
    COLLECTING_INTELLIGENCE, INTERPRETING. The analysis status is read from the job."""
    if target not in ROBOT_STAGES:
        raise InvalidWorkflowTransitionError(
            RunStatus.PENDING, target, f"{target} is not reached through this endpoint")
    current = store.load(run_id)
    job: JobView | None = None
    if target in (RunStatus.ANALYSIS_RUNNING, RunStatus.COLLECTING_INTELLIGENCE):
        _check_claim(current, claim_token)
        if current.analysis_job_id is None:
            raise InvalidWorkflowTransitionError(current.status, target)
        job = gateway.job(current.analysis_job_id)
        allowed = ({JobStatus.SUCCEEDED} if target is RunStatus.COLLECTING_INTELLIGENCE
                   else {JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.SUCCEEDED})
        if job.status not in allowed:
            raise AnalysisJobStateError(
                f"The analysis job is {job.status}; the run cannot move to {target}")

    def change(run: WorkflowRun) -> WorkflowRun:
        fields: dict[str, Any] = {}
        if job is not None:
            if run.analysis_job_id != job.job_id:  # changed meanwhile (cannot, but be exact)
                raise InvalidWorkflowTransitionError(run.status, target)
            fields["analysis_status"] = _analysis_status(job.status)
        return _next(run, now(), status=target, **fields)
    return _robot_update(store, run_id, claim_token, change)


def safe_message(message: str | None, redact: Iterable[str] = ()) -> str | None:
    """One bounded line with configured secrets replaced; None if nothing is left."""
    if message is None:
        return None
    text = message
    for secret in redact:
        if secret and len(secret) >= 8:
            text = text.replace(secret, "[redacted]")
    text = " ".join(_CONTROL.sub(" ", text).split())
    if len(text) > MAX_ERROR_MESSAGE:
        text = text[:MAX_ERROR_MESSAGE - 1].rstrip() + "…"
    return text or None


def fail(store: WorkflowRunStore, run_id: str, claim_token: str | None, *, error_code: str,
         error_message: str | None, redact: Iterable[str] = (),
         now: Clock = _utc_now) -> WorkflowRun:
    message = safe_message(error_message, redact)

    def change(run: WorkflowRun) -> WorkflowRun:
        return _next(run, now(), status=RunStatus.FAILED, error_code=error_code,
                     error_message=message)
    return _robot_update(store, run_id, claim_token, change)


def complete(store: WorkflowRunStore, run_id: str, claim_token: str | None,
             submission: ReportSubmission, gateway: AnalysisJobGateway, *,
             now: Clock = _utc_now,
             chart_exchange: Callable[[WorkflowRun], ScreenshotExchange | None] | None = None,
             ) -> tuple[WorkflowRun, UnifiedReport]:
    """Persist the unified report once, then COLLECTING_INTELLIGENCE/INTERPRETING -> COMPLETED.

    `chart_exchange` (optional, local reads only) names the exchange the uploaded chart
    showed; any failure leaves it out of the report.
    """
    current = store.load(run_id)
    _check_claim(current, claim_token)
    check_transition(current.status, RunStatus.COMPLETED)
    assert current.analysis_job_id is not None and current.confirmed_metadata is not None
    robot_sections = [name for name in SECTION_NAMES
                      if getattr(submission, name) != not_collected()]
    if robot_sections:
        raise RobotIntelligenceNotAcceptedError(
            "Intelligence sections are collected by the backend "
            "(POST /api/v1/workflow-runs/{run_id}/intelligence); the report request must not "
            f"contain them: {', '.join(robot_sections)}")
    if submission.ai_interpretation != interpretation_not_collected() and \
            load_interpretation(store, run_id) is not None:
        raise RobotInterpretationNotAcceptedError(
            "The AI interpretation of this run is produced by the backend "
            "(POST /api/v1/workflow-runs/{run_id}/interpretation); the report request must "
            "not contain ai_interpretation")
    job = gateway.job(current.analysis_job_id)
    if job.status is not JobStatus.SUCCEEDED or job.result is None or job.completed_at is None:
        raise AnalysisJobStateError("The analysis job has no successful result")
    built: dict[str, UnifiedReport] = {}
    shown: ScreenshotExchange | None = None
    if chart_exchange is not None:
        try:
            shown = chart_exchange(current)
        except Exception as exc:  # noqa: BLE001 - optional detail; never blocks the report
            logger.warning("chart exchange not read: %s", type(exc).__name__,
                           extra={"run_id": run_id})

    def change(run: WorkflowRun) -> WorkflowRun:
        if run.status in TERMINAL or run.analysis_job_id != job.job_id:
            raise InvalidWorkflowTransitionError(run.status, RunStatus.COMPLETED)
        at = now()
        try:  # server-side intelligence only (collection.py); the robot supplies none
            sections = report_sections(store, run)
        except IntelligenceRunningError:
            raise IntelligenceCollectionRunningError(
                "Intelligence collection is still running; poll "
                "GET /api/v1/workflow-runs/{run_id}/intelligence") from None
        ai = report_ai_section(store, run)  # server-side interpretation (Phase 2C), if any
        if ai is None:
            ai = submission.ai_interpretation  # legacy robot packages: validated by the API
        final = ReportSubmission(**sections, ai_interpretation=ai)
        try:
            report = build_report(
                run_id=run.run_id, screenshot_id=run.screenshot_id,
                market=run.confirmed_metadata, analysis_job_id=job.job_id,
                job_completed_at=job.completed_at, job_result=job.result,
                submission=final, generated_at=at, screenshot_exchange=shown)
        except ValueError:
            raise AnalysisJobStateError("The analysis job result has no usable evidence") from None
        updated = _next(run, at, status=RunStatus.COMPLETED,
                        analysis_status=AnalysisStatus.SUCCEEDED,
                        report_status=ReportStatus.AVAILABLE)  # validated before any write
        store.save_report(run.run_id, report.model_dump(mode="json"))
        built["report"] = report
        return updated

    try:
        return store.update(run_id, change), built["report"]
    except Exception:
        if "report" in built:  # the state write failed: the report was never visible
            store.discard_report(run_id)
        raise
