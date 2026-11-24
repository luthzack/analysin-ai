"""Server-side intelligence collection for a workflow run (Phase 2B).

The robot triggers and observes; the backend collects. Nothing the robot sends is
used as intelligence: the market comes from the run's `confirmed_metadata`, the
collectors run in the API process (`backend/intelligence`), the result is stored
in `<run_id>.intelligence.json` (`collection.py`), and report completion reads it
from there.

`start_collection` (POST /api/v1/workflow-runs/{run_id}/intelligence) is
idempotent and safe to repeat after a lost response:

- the record is created under the run's lock, so concurrent triggers start at most
  one collection;
- a RUNNING record with a live lease, or a COMPLETED/ABANDONED one, is returned as
  is (no second collection);
- a RUNNING record whose lease expired (the API process stopped mid-collection) is
  restarted (attempt + 1, at most MAX_ATTEMPTS); after the last attempt it is
  COMPLETED with every section `failed`, so the report can still be built with the
  technical analysis.

Starting requires: valid claim token, run in COLLECTING_INTELLIGENCE, linked
analysis job SUCCEEDED. The collection itself runs off the request thread
(`IntelligenceRunner`); no analysis job is created or changed.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from backend.core.errors import ConflictError, NotFoundError
from backend.jobs.policy import JobStatus
from backend.workflows.collection import (
    LEASE_SECONDS,
    MAX_ATTEMPTS,
    CollectionMarket,
    CollectionStatus,
    IntelligenceRecord,
    load_record,
    outcome_of,
)
from backend.workflows.report import SECTION_NAMES, IntelligenceSection
from backend.workflows.schema import TERMINAL, RunStatus
from backend.workflows.service import (
    AnalysisJobGateway,
    AnalysisJobStateError,
    Clock,
    _check_claim,
    _utc_now,
)
from backend.workflows.store import WorkflowRunStore

logger = logging.getLogger(__name__)

# (exchange, market_type, symbol) -> the four report v1 sections. Must not raise for
# collector problems (IntelligenceService never does); any exception is recorded as failed.
Collector = Callable[[str, str, str], dict[str, IntelligenceSection]]


class IntelligenceNotAllowedError(ConflictError):
    code = "intelligence_collection_not_allowed"


class IntelligenceNotStartedError(NotFoundError):
    code = "intelligence_collection_not_started"


def _failed_sections(message: str) -> dict[str, IntelligenceSection]:
    return {name: IntelligenceSection(status="failed", queried=True, limitations=[message])
            for name in SECTION_NAMES}


def _completed(record: IntelligenceRecord, sections: dict[str, IntelligenceSection],
               at: datetime) -> IntelligenceRecord:
    return IntelligenceRecord.model_validate({
        **record.model_dump(), "status": CollectionStatus.COMPLETED, "finished_at": at,
        "sections": sections, "outcome": outcome_of(sections)})


def _abandoned(record: IntelligenceRecord, code: str, at: datetime) -> IntelligenceRecord:
    return IntelligenceRecord.model_validate({
        **record.model_dump(), "status": CollectionStatus.ABANDONED, "finished_at": at,
        "error_code": code})


def _save(store: WorkflowRunStore, record: IntelligenceRecord) -> None:
    store.save_intelligence(record.run_id, record.model_dump(mode="json"))


def _check_startable(status: RunStatus, *, restart: bool) -> None:
    # A new collection starts only in COLLECTING_INTELLIGENCE; an interrupted one may also be
    # restarted after the robot moved on to INTERPRETING (the report still needs it).
    allowed = {RunStatus.COLLECTING_INTELLIGENCE} | ({RunStatus.INTERPRETING} if restart
                                                     else set())
    if status not in allowed:
        raise IntelligenceNotAllowedError(
            f"Intelligence is collected only in COLLECTING_INTELLIGENCE (run is {status})")


def start_collection(store: WorkflowRunStore, run_id: str, claim_token: str | None,
                     gateway: AnalysisJobGateway, *, now: Clock = _utc_now,
                     ) -> tuple[IntelligenceRecord, bool]:
    """The run's collection record and whether a collection attempt must now be started."""
    run = store.load(run_id)
    _check_claim(run, claim_token)
    existing = load_record(store, run_id)
    if existing is None or (existing.lease_expired(now()) and run.status not in TERMINAL):
        # Checks for starting (or restarting) a collection; the job lookup stays outside
        # the run lock (database I/O).
        _check_startable(run.status, restart=existing is not None)
        assert run.analysis_job_id is not None  # guaranteed by the status invariants
        job = gateway.job(run.analysis_job_id)
        if job.status is not JobStatus.SUCCEEDED or job.job_id != run.analysis_job_id:
            raise AnalysisJobStateError(
                f"The analysis job is {job.status}; intelligence needs a SUCCEEDED job")

    with store.locked(run_id):
        run = store.load(run_id)
        _check_claim(run, claim_token)
        record = load_record(store, run_id)
        at = now()
        if record is not None and not record.lease_expired(at):
            return record, False  # running with a live lease, or finished: reuse
        if record is not None and run.status in TERMINAL:
            record = _abandoned(record, f"run_{run.status.lower()}", at)
            _save(store, record)
            return record, False
        _check_startable(run.status, restart=record is not None)
        assert run.confirmed_metadata is not None and run.analysis_job_id is not None
        lease = at + timedelta(seconds=LEASE_SECONDS)
        if record is None:
            m = run.confirmed_metadata
            record = IntelligenceRecord(
                run_id=run_id, analysis_job_id=run.analysis_job_id,
                market=CollectionMarket(exchange=m.exchange, market_type=m.market_type,
                                        symbol=m.symbol),
                status=CollectionStatus.RUNNING, attempt=1, started_at=at,
                lease_expires_at=lease)
        elif record.attempt >= MAX_ATTEMPTS:
            record = _completed(record, _failed_sections(
                "Collection was started but did not finish after "
                f"{MAX_ATTEMPTS} attempts; no data is shown."), at)
            _save(store, record)
            return record, False
        else:
            record = IntelligenceRecord.model_validate({
                **record.model_dump(), "attempt": record.attempt + 1, "started_at": at,
                "lease_expires_at": lease})
        _save(store, record)
        return record, True


def run_collection(store: WorkflowRunStore, run_id: str, attempt: int, collect: Collector, *,
                   now: Clock = _utc_now) -> IntelligenceRecord | None:
    """Collect for the stored market and finish the record (background; never raises)."""
    try:
        record = load_record(store, run_id)
        if record is None or record.status is not CollectionStatus.RUNNING \
                or record.attempt != attempt:
            return record
        run = store.load(run_id)
        if run.status in TERMINAL:
            return _finish_abandoned(store, run_id, attempt, now)
        try:
            sections = collect(record.market.exchange, record.market.market_type,
                               record.market.symbol)
            if set(sections) != set(SECTION_NAMES) or not all(
                    isinstance(s, IntelligenceSection) for s in sections.values()):
                raise ValueError("collector returned unexpected sections")
        except Exception as exc:  # isolation: the technical report must not depend on this
            logger.warning("intelligence collection failed", extra={
                "run_id": run_id, "intel_error": type(exc).__name__})
            sections = _failed_sections("The intelligence collection failed unexpectedly; "
                                        "no data is shown.")
        with store.locked(run_id):
            current = load_record(store, run_id)
            if current is None or current.status is not CollectionStatus.RUNNING \
                    or current.attempt != attempt:
                return current  # superseded by a restart, or already finished
            run = store.load(run_id)
            at = now()
            if run.status in (RunStatus.CANCELLED, RunStatus.FAILED):
                finished = _abandoned(current, f"run_{run.status.lower()}", at)
            else:
                finished = _completed(current, sections, at)
            try:
                _save(store, finished)
            except Exception:  # too large or storage error: record failure instead
                finished = _completed(current, _failed_sections(
                    "The collected intelligence could not be stored; no data is shown."), at)
                _save(store, finished)
            return finished
    except Exception as exc:
        logger.error("intelligence collection could not be recorded: %s",
                     type(exc).__name__, extra={"run_id": run_id})
        return None  # the lease expires and the next trigger restarts it


def _finish_abandoned(store: WorkflowRunStore, run_id: str, attempt: int,
                      now: Clock) -> IntelligenceRecord | None:
    with store.locked(run_id):
        current = load_record(store, run_id)
        if current is None or current.status is not CollectionStatus.RUNNING \
                or current.attempt != attempt:
            return current
        run = store.load(run_id)
        finished = _abandoned(current, f"run_{run.status.lower()}", now())
        _save(store, finished)
        return finished


def read_collection(store: WorkflowRunStore, run_id: str,
                    claim_token: str | None) -> IntelligenceRecord:
    run = store.load(run_id)
    _check_claim(run, claim_token)
    record = load_record(store, run_id)
    if record is None:
        raise IntelligenceNotStartedError("Intelligence collection has not been started")
    return record
