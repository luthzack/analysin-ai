"""Stored intelligence collection of a workflow run (`<run_id>.intelligence.json`).

One record per run, written only by the backend (never from a robot request body):

    RUNNING ──collector finished──► COMPLETED   (four report v1 sections, write-once)
    RUNNING ──run cancelled/failed meanwhile──► ABANDONED (no sections)
    RUNNING, lease expired (process restarted) ──next trigger──► RUNNING (attempt + 1),
            or, after MAX_ATTEMPTS, COMPLETED with every section `failed`

`outcome` summarises the sections honestly: `collected` (every section has data),
`partial` (some data), `nothing_collected` (no section has data: collectors off,
identity not verified, sources failed). `nothing_collected` is a successful
collection run, not collected evidence.
"""

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, StrictStr
from pydantic import ValidationError as PydanticValidationError
from pydantic import model_validator

from backend.workflows.report import (
    SECTION_NAMES,
    IntelligenceSection,
    not_collected,
)
from backend.workflows.schema import Code, WorkflowRun
from backend.workflows.store import WorkflowRunStore, WorkflowStateCorruptError

RECORD_VERSION = 1
MAX_ATTEMPTS = 3
LEASE_SECONDS = 180  # > the collector's own 90 s deadline

SectionName = Literal["project_intelligence", "x_intelligence", "news_intelligence",
                      "geopolitical_intelligence"]


class CollectionStatus(StrEnum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    ABANDONED = "ABANDONED"


Outcome = Literal["collected", "partial", "nothing_collected"]


class CollectionMarket(BaseModel):
    """The confirmed market the collection was run for (copied from the run)."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    exchange: StrictStr
    market_type: StrictStr
    symbol: StrictStr


class IntelligenceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    record_version: Literal[1] = RECORD_VERSION
    run_id: StrictStr
    analysis_job_id: StrictStr
    market: CollectionMarket
    status: CollectionStatus
    attempt: StrictInt = Field(ge=1, le=MAX_ATTEMPTS)
    started_at: AwareDatetime
    lease_expires_at: AwareDatetime
    finished_at: AwareDatetime | None = None
    outcome: Outcome | None = None
    error_code: Code | None = None
    sections: dict[SectionName, IntelligenceSection] | None = None

    @model_validator(mode="after")
    def _consistent(self) -> "IntelligenceRecord":
        if self.status is CollectionStatus.COMPLETED:
            if self.sections is None or set(self.sections) != set(SECTION_NAMES):
                raise ValueError("a completed collection has all four sections")
            if self.finished_at is None or self.outcome is None:
                raise ValueError("a completed collection has finished_at and outcome")
            if self.outcome != outcome_of(self.sections):
                raise ValueError("outcome does not match the sections")
        else:
            if self.sections is not None or self.outcome is not None:
                raise ValueError(f"a {self.status} collection has no sections")
        if self.status is CollectionStatus.ABANDONED and (
                self.error_code is None or self.finished_at is None):
            raise ValueError("an abandoned collection has error_code and finished_at")
        if self.status is CollectionStatus.RUNNING and self.finished_at is not None:
            raise ValueError("a running collection has no finished_at")
        return self

    def lease_expired(self, now: datetime) -> bool:
        return self.status is CollectionStatus.RUNNING and now >= self.lease_expires_at

    def matches(self, run: WorkflowRun) -> bool:
        m = run.confirmed_metadata
        return (m is not None and self.run_id == run.run_id
                and self.analysis_job_id == run.analysis_job_id
                and (self.market.exchange, self.market.market_type, self.market.symbol)
                == (m.exchange, m.market_type, m.symbol))


def outcome_of(sections: dict[str, IntelligenceSection]) -> Outcome:
    with_data = [s for s in sections.values() if s.status in ("available", "partial")]
    if not with_data:
        return "nothing_collected"
    if len(with_data) == len(sections) and all(s.status == "available" for s in with_data):
        return "collected"
    return "partial"


def load_record(store: WorkflowRunStore, run_id: str) -> IntelligenceRecord | None:
    data = store.load_intelligence(run_id)
    if data is None:
        return None
    try:
        record = IntelligenceRecord.model_validate(data)
    except PydanticValidationError:
        raise WorkflowStateCorruptError("stored intelligence record is invalid") from None
    if record.run_id != run_id:
        raise WorkflowStateCorruptError("stored intelligence record is invalid")
    return record


class IntelligenceRunningError(Exception):
    """Collection is still RUNNING; mapped to 409 by the service."""


def report_sections(store: WorkflowRunStore,
                    run: WorkflowRun) -> dict[str, IntelligenceSection]:
    """The intelligence sections a report of `run` must contain.

    - no record (collection never triggered, e.g. an older robot package): every section
      `unavailable`, `queried: false`, "Not collected in this workflow run." (technical-only);
    - COMPLETED for this run's job and confirmed market: the stored sections, unchanged;
    - RUNNING: IntelligenceRunningError (the report waits for the collection);
    - anything else (ABANDONED, or a record for another job/market): corrupt state.
    """
    record = load_record(store, run.run_id)
    if record is None:
        return {name: not_collected() for name in SECTION_NAMES}
    if record.status is CollectionStatus.RUNNING:
        raise IntelligenceRunningError()
    if record.status is not CollectionStatus.COMPLETED or not record.matches(run):
        raise WorkflowStateCorruptError("stored intelligence record does not match the run")
    assert record.sections is not None
    return dict(record.sections)

