"""Workflow-run state: versioned record, status enums and the allowed transitions.

A workflow run is one screenshot-to-report journey. The website creates it
(PENDING); the UiPath robot claims it and drives it; the website user confirms
the market in between; the robot finishes it with a report (COMPLETED).

State machine (`TRANSITIONS`; anything else is rejected with 409
`invalid_workflow_transition`, nothing is overwritten):

    PENDING ──claim──► CLAIMED ──► EXTRACTING ──► AWAITING_CONFIRMATION
                          └────────────────────────────┘ (extraction may be posted directly)
    AWAITING_CONFIRMATION ──confirm (website)──► CONFIRMED
    CONFIRMED ──link job──► ANALYSIS_SUBMITTED ──► ANALYSIS_RUNNING ──► COLLECTING_INTELLIGENCE
    ANALYSIS_SUBMITTED ─────────────────────────────────────────────► COLLECTING_INTELLIGENCE
    COLLECTING_INTELLIGENCE ──► INTERPRETING ──report──► COMPLETED
    COLLECTING_INTELLIGENCE ──report──► COMPLETED

    Every non-terminal state ──► CANCELLED (website)
    Every non-terminal state except PENDING ──► FAILED (robot)
    COMPLETED, FAILED, CANCELLED are terminal.

Who may cause which transition is decided by the service (backend/workflows/service.py).
"""

import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr
from pydantic import ValidationError as PydanticValidationError
from pydantic import field_validator, model_validator

from backend.core.errors import ConflictError
from backend.jobs.payload import AnalysisJobRequest
from backend.screenshots.storage import is_valid_screenshot_id

RUN_RECORD_VERSION = 1

# Canonical lowercase UUID4, the only form a run id ever has (checked before any path is built).
RUN_ID_PATTERN = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
JOB_ID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CODE_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
LABEL_PATTERN = r"^[A-Za-z0-9._:-]{1,100}$"
MAX_ERROR_MESSAGE = 300


def is_valid_run_id(value: object) -> bool:
    return isinstance(value, str) and RUN_ID_PATTERN.fullmatch(value) is not None


class RunStatus(StrEnum):
    PENDING = "PENDING"
    CLAIMED = "CLAIMED"
    EXTRACTING = "EXTRACTING"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    CONFIRMED = "CONFIRMED"
    ANALYSIS_SUBMITTED = "ANALYSIS_SUBMITTED"
    ANALYSIS_RUNNING = "ANALYSIS_RUNNING"
    COLLECTING_INTELLIGENCE = "COLLECTING_INTELLIGENCE"
    INTERPRETING = "INTERPRETING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL = frozenset({RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED})

_FORWARD: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.PENDING: frozenset({RunStatus.CLAIMED}),
    RunStatus.CLAIMED: frozenset({RunStatus.EXTRACTING, RunStatus.AWAITING_CONFIRMATION}),
    RunStatus.EXTRACTING: frozenset({RunStatus.AWAITING_CONFIRMATION}),
    RunStatus.AWAITING_CONFIRMATION: frozenset({RunStatus.CONFIRMED}),
    RunStatus.CONFIRMED: frozenset({RunStatus.ANALYSIS_SUBMITTED}),
    RunStatus.ANALYSIS_SUBMITTED: frozenset({RunStatus.ANALYSIS_RUNNING,
                                             RunStatus.COLLECTING_INTELLIGENCE}),
    RunStatus.ANALYSIS_RUNNING: frozenset({RunStatus.COLLECTING_INTELLIGENCE}),
    RunStatus.COLLECTING_INTELLIGENCE: frozenset({RunStatus.INTERPRETING, RunStatus.COMPLETED}),
    RunStatus.INTERPRETING: frozenset({RunStatus.COMPLETED}),
}

TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    status: _FORWARD.get(status, frozenset())
    | ({RunStatus.CANCELLED} if status not in TERMINAL else frozenset())
    | ({RunStatus.FAILED} if status not in TERMINAL and status is not RunStatus.PENDING
       else frozenset())
    for status in RunStatus
}

# Order of the forward path, used to check the record's invariants.
_ORDER = [RunStatus.PENDING, RunStatus.CLAIMED, RunStatus.EXTRACTING,
          RunStatus.AWAITING_CONFIRMATION, RunStatus.CONFIRMED, RunStatus.ANALYSIS_SUBMITTED,
          RunStatus.ANALYSIS_RUNNING, RunStatus.COLLECTING_INTELLIGENCE, RunStatus.INTERPRETING,
          RunStatus.COMPLETED]


class InvalidWorkflowTransitionError(ConflictError):
    code = "invalid_workflow_transition"

    def __init__(self, current: RunStatus, target: RunStatus, message: str | None = None):
        super().__init__(message or f"A workflow run cannot move from {current} to {target}")
        self.details = [{"from": str(current), "to": str(target)}]


def check_transition(current: RunStatus, target: RunStatus) -> None:
    if target not in TRANSITIONS[current]:
        raise InvalidWorkflowTransitionError(current, target)


class ExtractionStatus(StrEnum):
    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"  # vision failed: the user enters the market manually


class ConfirmationStatus(StrEnum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"


class AnalysisStatus(StrEnum):
    NOT_SUBMITTED = "NOT_SUBMITTED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ReportStatus(StrEnum):
    NOT_AVAILABLE = "NOT_AVAILABLE"
    AVAILABLE = "AVAILABLE"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


Code = Annotated[StrictStr, Field(pattern=CODE_PATTERN)]
Label = Annotated[StrictStr, Field(pattern=LABEL_PATTERN)]
Confidence = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]
ShortText = Annotated[StrictStr, Field(min_length=1, max_length=32)]


class ExtractionCandidate(_Strict):
    """The unconfirmed market candidate of POST /api/v1/screenshots/{id}/extraction."""

    exchange: ShortText | None = None
    market_type: Literal["SPOT"] | None = None
    symbol: ShortText | None = None
    base: ShortText | None = None
    quote: ShortText | None = None
    interval: Annotated[StrictStr, Field(min_length=1, max_length=8)] | None = None
    confidence: dict[Literal["symbol", "exchange", "market_type", "timeframe"], Confidence] = (
        Field(default_factory=dict))
    issues: list[Code] = Field(default_factory=list, max_length=20)
    # Also returned by the extraction endpoint, so the robot can forward its `candidate`
    # object unchanged. A candidate is never confirmed: only the website confirms (once).
    is_complete: StrictBool | None = None
    confirmed: Literal[False] = False


class ExtractionRecord(_Strict):
    status: ExtractionStatus  # SUCCEEDED or FAILED, never PENDING
    candidate: ExtractionCandidate | None = None
    provider: Label | None = None
    model: Label | None = None
    prompt_version: Label | None = None
    failure_code: Code | None = None
    submitted_at: AwareDatetime

    @model_validator(mode="after")
    def _consistent(self) -> "ExtractionRecord":
        if self.status is ExtractionStatus.PENDING:
            raise ValueError("a recorded extraction is SUCCEEDED or FAILED")
        if self.status is ExtractionStatus.SUCCEEDED:
            if self.candidate is None or self.failure_code is not None:
                raise ValueError("a succeeded extraction has a candidate and no failure_code")
        elif self.candidate is not None or self.failure_code is None:
            raise ValueError("a failed extraction has a failure_code and no candidate")
        return self


class ConfirmedMetadata(_Strict):
    """The market the website user confirmed; a valid analysis-job request with the screenshot."""

    exchange: StrictStr
    market_type: Literal["SPOT"]
    symbol: StrictStr
    interval: StrictStr
    lookback: StrictInt
    confirmed_at: AwareDatetime

    def job_request(self, screenshot_id: str) -> AnalysisJobRequest:
        return AnalysisJobRequest(exchange=self.exchange, market_type=self.market_type,
                                  symbol=self.symbol, interval=self.interval,
                                  lookback=self.lookback, screenshot_id=screenshot_id)


def validate_market(exchange: str, market_type: str, symbol: str, interval: str,
                    lookback: int) -> None:
    """Same rules as POST /api/v1/analysis-jobs; raises ValueError with the first problem."""
    try:
        AnalysisJobRequest(exchange=exchange, market_type=market_type, symbol=symbol,
                           interval=interval, lookback=lookback)
    except PydanticValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first.get("loc", ()))
        raise ValueError(f"{where + ': ' if where else ''}{first.get('msg', 'invalid')}") from None


class WorkflowRun(_Strict):
    """The stored record (`<run_id>.run.json`). `revision` increases by one on every write."""

    record_version: Literal[1] = RUN_RECORD_VERSION
    run_id: StrictStr
    revision: StrictInt = Field(ge=1)
    status: RunStatus
    created_at: AwareDatetime
    updated_at: AwareDatetime
    screenshot_id: StrictStr
    robot_id: Label | None = None
    claim_token_sha256: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    extraction_status: ExtractionStatus = ExtractionStatus.PENDING
    extraction: ExtractionRecord | None = None
    confirmation_status: ConfirmationStatus = ConfirmationStatus.PENDING
    confirmed_metadata: ConfirmedMetadata | None = None
    analysis_job_id: StrictStr | None = None
    analysis_status: AnalysisStatus = AnalysisStatus.NOT_SUBMITTED
    report_status: ReportStatus = ReportStatus.NOT_AVAILABLE
    error_code: Code | None = None
    error_message: Annotated[StrictStr, Field(max_length=MAX_ERROR_MESSAGE)] | None = None
    stage_timestamps: dict[RunStatus, AwareDatetime] = Field(default_factory=dict)

    @field_validator("run_id")
    @classmethod
    def _run_id(cls, value: str) -> str:
        if not is_valid_run_id(value):
            raise ValueError("run_id must be a lowercase UUID4")
        return value

    @field_validator("screenshot_id")
    @classmethod
    def _screenshot_id(cls, value: str) -> str:
        if not is_valid_screenshot_id(value):
            raise ValueError("screenshot_id must be 64 lowercase hexadecimal characters")
        return value

    @field_validator("analysis_job_id")
    @classmethod
    def _job_id(cls, value: str | None) -> str | None:
        if value is not None and JOB_ID_PATTERN.fullmatch(value) is None:
            raise ValueError("analysis_job_id must be a lowercase UUID")
        return value

    @model_validator(mode="after")
    def _invariants(self) -> "WorkflowRun":
        """Reject records whose fields contradict their status (corrupt or hand-edited)."""
        if self.status is RunStatus.FAILED and self.error_code is None:
            raise ValueError("a FAILED run has an error_code")
        if self.status is not RunStatus.FAILED and self.error_code is not None:
            raise ValueError("only a FAILED run has an error_code")
        if (self.extraction is None) != (self.extraction_status is ExtractionStatus.PENDING):
            raise ValueError("extraction and extraction_status disagree")
        if self.extraction is not None and self.extraction.status is not self.extraction_status:
            raise ValueError("extraction and extraction_status disagree")
        if (self.confirmed_metadata is None) != (
                self.confirmation_status is ConfirmationStatus.PENDING):
            raise ValueError("confirmed_metadata and confirmation_status disagree")
        if (self.analysis_job_id is None) != (
                self.analysis_status is AnalysisStatus.NOT_SUBMITTED):
            raise ValueError("analysis_job_id and analysis_status disagree")
        if (self.robot_id is None) != (self.claim_token_sha256 is None):
            raise ValueError("robot_id and claim_token_sha256 disagree")
        if self.status in (RunStatus.FAILED, RunStatus.CANCELLED):
            return self
        rank = _ORDER.index(self.status)
        if (rank >= 1) != (self.claim_token_sha256 is not None):
            raise ValueError("only claimed runs carry a claim")
        if (rank >= _ORDER.index(RunStatus.AWAITING_CONFIRMATION)) != (self.extraction is not None):
            raise ValueError("the extraction does not match the status")
        if (rank >= _ORDER.index(RunStatus.CONFIRMED)) != (self.confirmed_metadata is not None):
            raise ValueError("the confirmation does not match the status")
        if (rank >= _ORDER.index(RunStatus.ANALYSIS_SUBMITTED)) != (
                self.analysis_job_id is not None):
            raise ValueError("the analysis job does not match the status")
        if (self.status is RunStatus.COMPLETED) != (self.report_status is ReportStatus.AVAILABLE):
            raise ValueError("report_status does not match the status")
        return self

    def stamped(self, status: RunStatus, at: datetime) -> dict[RunStatus, datetime]:
        return {**self.stage_timestamps, status: at}
