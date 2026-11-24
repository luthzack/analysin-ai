"""Server-side AI interpretation of a workflow run (Phase 2C), stored per run.

The robot stages INTERPRETING (after the intelligence collection finished), then
triggers and observes; the backend builds the evidence pack v2 from the stored job
result and the stored intelligence sections, runs the multi-source interpreter at most
once per evidence fingerprint and prompt version, and stores the outcome in
`<run_id>.interpretation.json`:

    RUNNING ──finished──► COMPLETED (outcome available | unavailable | failed)
    RUNNING ──run cancelled/failed meanwhile──► ABANDONED
    RUNNING, lease expired (API restarted) ──next trigger──► RUNNING (attempt + 1, at most
            MAX_ATTEMPTS), then COMPLETED failed `interpretation_abandoned`

Retries of the trigger never send a second provider request: a live or finished record
is returned as is, and the provider outcome (including quota/rate-limit failures) is
final for that fingerprint. With failover enabled (MA-18) that one outcome covers both
providers: at most one request each, recorded in `provider_routing`. `unavailable`
(Gemini off, the default) and `failed` are stored as safe codes and messages; nothing
is invented, and the report is completed with the technical analysis either way.

Report completion takes the AI section from this record when it exists (409 while
RUNNING); a robot-supplied `ai_interpretation` is then refused. Without a record (robot
packages before Phase 2C) the previous behaviour is unchanged.
"""

import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from backend.ai.multi_evidence import MultiEvidencePack, build_multi_pack
from backend.ai.multi_interpreter import (
    PROMPT_VERSION,
    InterpretationOutcome,
    multi_evidence_sha256,
)
from backend.core.errors import ConflictError, NotFoundError
from backend.workflows.ai_record import (
    LEASE_SECONDS,
    MAX_ATTEMPTS,
    InterpretationRecord,
    InterpretationStatus,
    load_interpretation,
)
from backend.jobs.policy import JobStatus
from backend.workflows.collection import CollectionStatus, load_record, report_sections
from backend.workflows.collection import IntelligenceRunningError as _CollectionRunning
from backend.workflows.schema import TERMINAL, RunStatus, WorkflowRun
from backend.workflows.service import (
    AnalysisJobGateway,
    AnalysisJobStateError,
    Clock,
    _check_claim,
    _utc_now,
)
from backend.workflows.store import WorkflowRunStore

logger = logging.getLogger(__name__)

# (pack, analysis_job_id) -> outcome. Must not raise (run_multi_interpretation never does).
Interpreter = Callable[[MultiEvidencePack, str], InterpretationOutcome]


class InterpretationNotAllowedError(ConflictError):
    code = "interpretation_not_allowed"


class InterpretationNotStartedError(NotFoundError):
    code = "interpretation_not_started"


class IntelligenceStillRunningError(ConflictError):
    code = "intelligence_collection_running"


def _save(store: WorkflowRunStore, record: InterpretationRecord) -> None:
    store.save_interpretation(record.run_id, record.model_dump(mode="json"))


def _with(record: InterpretationRecord, **fields: Any) -> InterpretationRecord:
    return InterpretationRecord.model_validate({**record.model_dump(), **fields})


def _pack_for(store: WorkflowRunStore, run: WorkflowRun,
              gateway: AnalysisJobGateway) -> tuple[MultiEvidencePack | None, str | None]:
    """The run's evidence pack, from stored data only; (None, code) when unusable."""
    assert run.analysis_job_id is not None
    job = gateway.job(run.analysis_job_id)
    if job.status is not JobStatus.SUCCEEDED or job.result is None:
        raise AnalysisJobStateError(
            f"The analysis job is {job.status}; interpretation needs a SUCCEEDED job")
    collection = load_record(store, run.run_id)
    if collection is not None and collection.status is CollectionStatus.RUNNING:
        raise IntelligenceStillRunningError(
            "Intelligence collection is still running; interpret after it finished")
    try:
        sections = report_sections(store, run)
    except _CollectionRunning:
        raise IntelligenceStillRunningError("Intelligence collection is still running") from None
    try:
        return build_multi_pack(job.result, sections), None
    except Exception as exc:  # InvalidStoredEvidenceError and anything unexpected
        logger.warning("interpretation evidence unusable: %s", type(exc).__name__,
                       extra={"run_id": run.run_id})
        return None, "invalid_stored_evidence"


def start_interpretation(store: WorkflowRunStore, run_id: str, claim_token: str | None,
                         gateway: AnalysisJobGateway, *, now: Clock = _utc_now,
                         ) -> tuple[InterpretationRecord, MultiEvidencePack | None]:
    """The run's interpretation record and the pack to interpret when one must start now."""
    run = store.load(run_id)
    _check_claim(run, claim_token)
    existing = load_interpretation(store, run_id)
    if existing is not None and not existing.lease_expired(now()):
        return existing, None
    if run.status is not RunStatus.INTERPRETING:
        if existing is not None and run.status in TERMINAL:
            with store.locked(run_id):
                current = load_interpretation(store, run_id)
                if current is not None and current.status is InterpretationStatus.RUNNING:
                    current = _with(current, status=InterpretationStatus.ABANDONED,
                                    finished_at=now(), error_code=f"run_{run.status.lower()}")
                    _save(store, current)
                return current or existing, None
        raise InterpretationNotAllowedError(
            f"Interpretation runs only in INTERPRETING (run is {run.status})")
    pack, problem = _pack_for(store, run, gateway)  # outside the lock (database I/O)
    fingerprint = multi_evidence_sha256(pack) if pack is not None else "0" * 64

    with store.locked(run_id):
        run = store.load(run_id)
        _check_claim(run, claim_token)
        record = load_interpretation(store, run_id)
        at = now()
        if record is not None and not record.lease_expired(at):
            return record, None
        if run.status is not RunStatus.INTERPRETING:
            raise InterpretationNotAllowedError(
                f"Interpretation runs only in INTERPRETING (run is {run.status})")
        assert run.analysis_job_id is not None
        lease = at + timedelta(seconds=LEASE_SECONDS)
        if problem is not None:
            record = InterpretationRecord(
                run_id=run_id, analysis_job_id=run.analysis_job_id, evidence_sha256=fingerprint,
                prompt_version=PROMPT_VERSION, status=InterpretationStatus.COMPLETED,
                attempt=record.attempt if record else 1, started_at=at, lease_expires_at=lease,
                finished_at=at, outcome="failed", error_code=problem)
            _save(store, record)
            return record, None
        if record is None:
            record = InterpretationRecord(
                run_id=run_id, analysis_job_id=run.analysis_job_id, evidence_sha256=fingerprint,
                prompt_version=PROMPT_VERSION, status=InterpretationStatus.RUNNING, attempt=1,
                started_at=at, lease_expires_at=lease)
        elif record.attempt >= MAX_ATTEMPTS:
            record = _with(record, status=InterpretationStatus.COMPLETED, finished_at=at,
                           outcome="failed", error_code="interpretation_abandoned")
            _save(store, record)
            return record, None
        else:
            record = _with(record, attempt=record.attempt + 1, started_at=at,
                           lease_expires_at=lease, evidence_sha256=fingerprint,
                           prompt_version=PROMPT_VERSION)
        _save(store, record)
        return record, pack


def run_interpretation(store: WorkflowRunStore, run_id: str, attempt: int,
                       pack: MultiEvidencePack, interpreter: Interpreter, *,
                       now: Clock = _utc_now) -> InterpretationRecord | None:
    """Interpret and finish the record (background; never raises)."""
    try:
        record = load_interpretation(store, run_id)
        if record is None or record.status is not InterpretationStatus.RUNNING \
                or record.attempt != attempt:
            return record
        if store.load(run_id).status in TERMINAL:
            return _finish(store, run_id, attempt, now, None)
        try:
            outcome = interpreter(pack, record.analysis_job_id)
        except Exception as exc:  # isolation
            logger.warning("interpretation failed: %s", type(exc).__name__,
                           extra={"run_id": run_id})
            outcome = InterpretationOutcome("failed", "interpretation_error")
        return _finish(store, run_id, attempt, now, outcome)
    except Exception as exc:
        logger.error("interpretation could not be recorded: %s", type(exc).__name__,
                     extra={"run_id": run_id})
        return None  # the lease expires; the next trigger restarts (bounded)


def _finish(store: WorkflowRunStore, run_id: str, attempt: int, now: Clock,
            outcome: InterpretationOutcome | None) -> InterpretationRecord | None:
    with store.locked(run_id):
        current = load_interpretation(store, run_id)
        if current is None or current.status is not InterpretationStatus.RUNNING \
                or current.attempt != attempt:
            return current
        run = store.load(run_id)
        at = now()
        if outcome is None or run.status in (RunStatus.CANCELLED, RunStatus.FAILED):
            finished = _with(current, status=InterpretationStatus.ABANDONED, finished_at=at,
                             error_code=f"run_{run.status.lower()}")
        else:
            finished = _with(current, status=InterpretationStatus.COMPLETED, finished_at=at,
                             outcome=outcome.status, error_code=outcome.code,
                             provider=outcome.provider, model=outcome.model,
                             rejected_issues=outcome.issues, result=outcome.result,
                             rejection_diagnostics=[dict(d) for d in outcome.diagnostics],
                             provider_routing=outcome.routing)
        try:
            _save(store, finished)
        except Exception:
            finished = _with(current, status=InterpretationStatus.COMPLETED, finished_at=at,
                             outcome="failed", error_code="interpretation_error")
            _save(store, finished)
        return finished


def read_interpretation(store: WorkflowRunStore, run_id: str,
                        claim_token: str | None) -> InterpretationRecord:
    run = store.load(run_id)
    _check_claim(run, claim_token)
    record = load_interpretation(store, run_id)
    if record is None:
        raise InterpretationNotStartedError("AI interpretation has not been started")
    return record


