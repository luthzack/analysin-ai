"""/api/v1/workflow-runs: Website -> UiPath robot -> backend -> website (docs/WORKFLOW_RUNS.md).

Website endpoints (`Authorization: Bearer <SERVICE_TOKEN>`):

| Method | Path                              | Effect                                       |
|--------|-----------------------------------|----------------------------------------------|
| POST   | /workflow-runs                    | create a PENDING run (201; 200 on replay)    |
| POST   | /workflow-runs/{run_id}/confirm   | record the confirmed market (once)           |
| POST   | /workflow-runs/{run_id}/cancel    | cancel a non-terminal run                    |
| GET    | /workflow-runs/{run_id}/report    | the unified report of a COMPLETED run        |

Robot endpoints (`Authorization: Bearer <ROBOT_SERVICE_TOKEN>`; after the claim also
`X-Workflow-Claim-Token: <claim_token>`):

| Method | Path                                   | Effect                                  |
|--------|----------------------------------------|-----------------------------------------|
| POST   | /workflow-runs/claim-next              | claim the oldest PENDING run (200; 204 none) |
| POST   | /workflow-runs/{run_id}/claim          | claim this PENDING run                  |
| POST   | /workflow-runs/{run_id}/extraction     | record the vision outcome (once)        |
| GET    | /workflow-runs/{run_id}/confirmation   | poll: confirmed market + job request    |
| POST   | /workflow-runs/{run_id}/analysis-job   | link the submitted analysis job (verified) |
| POST   | /workflow-runs/{run_id}/stage          | data-free stage change (see StageRequest) |
| POST   | /workflow-runs/{run_id}/fail           | FAILED with a safe error code and message |
| POST   | /workflow-runs/{run_id}/intelligence   | start/observe server collection (202/200) |
| GET    | /workflow-runs/{run_id}/intelligence   | poll the collection (no facts returned) |
| POST   | /workflow-runs/{run_id}/interpretation | start/observe server AI interpretation  |
| GET    | /workflow-runs/{run_id}/interpretation | poll the interpretation (no text)       |
| POST   | /workflow-runs/{run_id}/report         | persist the unified report -> COMPLETED |

The report's intelligence sections come only from the backend's own collection, and its
AI interpretation from the backend's own interpretation when one was started.

Both tokens: GET /workflow-runs/{run_id} (current state; never the claim token).

Errors use the standard envelope. Main codes: 401 unauthorized; 403
workflow_run_claim_invalid; 404 workflow_run_not_found, screenshot_not_found,
job_not_found; 409 invalid_workflow_transition, workflow_run_already_confirmed,
workflow_extraction_already_recorded, workflow_report_not_ready,
workflow_report_exists, analysis_job_mismatch, analysis_job_state_mismatch,
idempotency_conflict, intelligence_collection_not_allowed, intelligence_collection_running;
404 intelligence_collection_not_started, interpretation_not_started; 409
interpretation_not_allowed, interpretation_running; 422 robot_intelligence_not_accepted,
robot_interpretation_not_accepted,
invalid_request, invalid_workflow_run_id, validation_error;
503 service_auth_not_configured, robot_auth_not_configured,
workflow_storage_unavailable, screenshot_storage_unavailable.
"""

import logging
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, StrictStr
from pydantic import ValidationError as PydanticValidationError
from pydantic import model_validator
from sqlalchemy.orm import Session

from backend.api.auth import (
    require_robot_token,
    require_service_or_robot_token,
    require_service_token,
)
from backend.api.errors import ErrorResponse
from backend.api.v1.interpretation import JobInterpretationOut
from backend.core.config import Settings, get_settings
from backend.core.errors import ValidationError
from backend.database.dependencies import get_db
from backend.jobs.payload import DEFAULT_LOOKBACK, validate_idempotency_key
from backend.screenshots.storage import is_valid_screenshot_id, open_store
from backend.intelligence.config import intelligence_config
from backend.intelligence.service import IntelligenceService, shared_result_cache
from backend.ai.multi_interpreter import run_multi_interpretation
from backend.workflows import ai_interpretation as ai_ops
from backend.workflows import intelligence as collection_ops
from backend.workflows.ai_record import InterpretationRecord, InterpretationStatus
from backend.workflows import service
from backend.workflows.collection import CollectionStatus, IntelligenceRecord
from backend.workflows.jobs import DatabaseJobGateway
from backend.vision.service import load_cached, sidecar_path
from backend.workflows.report import ReportSubmission, ScreenshotExchange, UnifiedReport
from backend.workflows.schema import (
    AnalysisStatus,
    Code,
    ConfirmationStatus,
    ConfirmedMetadata,
    ExtractionCandidate,
    ExtractionRecord,
    ExtractionStatus,
    Label,
    ReportStatus,
    RunStatus,
    WorkflowRun,
    validate_market,
)
from backend.workflows.service import AnalysisJobGateway
from backend.workflows.store import WorkflowRunStore, open_workflow_store

logger = logging.getLogger(__name__)
PATH = "/api/v1/workflow-runs"
CLAIM_HEADER = "X-Workflow-Claim-Token"
REPLAYED_HEADER = "Idempotent-Replayed"

_COMMON = {
    401: {"model": ErrorResponse, "description": "Missing or invalid bearer token"},
    404: {"model": ErrorResponse, "description": "workflow_run_not_found"},
    409: {"model": ErrorResponse, "description": "Not allowed in the run's current state"},
    422: {"model": ErrorResponse, "description": "Invalid request"},
    503: {"model": ErrorResponse, "description": "Authentication or storage not configured"},
}
_ROBOT = {**_COMMON, 403: {"model": ErrorResponse, "description": "workflow_run_claim_invalid"}}

router = APIRouter(prefix="/workflow-runs", tags=["workflow-runs"])


def get_workflow_store(settings: Settings = Depends(get_settings)) -> WorkflowRunStore:
    return open_workflow_store(settings.WORKFLOW_RUN_STORAGE_DIR)


def get_job_gateway(db: Session = Depends(get_db)) -> AnalysisJobGateway:
    """Read-only job lookups (overridable in tests)."""
    return DatabaseJobGateway(db)


class IntelligenceRunner:
    """Runs collections off the request thread (bounded pool; never on the event loop)."""

    def __init__(self, max_workers: int = 2):
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="wfr-intel")

    def submit(self, fn) -> None:
        self._pool.submit(fn)


_runner = IntelligenceRunner()
_ai_runner = IntelligenceRunner(max_workers=1)  # one AI request at a time in this process


def get_intelligence_runner() -> IntelligenceRunner:
    return _runner


def get_interpretation_runner() -> IntelligenceRunner:
    return _ai_runner


def get_interpreter(settings: Settings = Depends(get_settings)) -> ai_ops.Interpreter:
    """Multi-source interpreter from the API settings (Gemini off by default: no request)."""
    def interpret(pack, analysis_job_id: str):
        return run_multi_interpretation(pack, analysis_job_id=analysis_job_id,
                                        settings=settings,
                                        now=lambda: datetime.now(UTC))
    return interpret


def get_intelligence_collector(settings: Settings = Depends(get_settings),
                               ) -> collection_ops.Collector:
    """Server-side collectors from the API's settings (all off by default: no requests)."""
    config = intelligence_config(settings)

    def collect(exchange: str, market_type: str, symbol: str):
        service_ = IntelligenceService(config, cache=shared_result_cache())
        return service_.collect(exchange, market_type, symbol).sections()
    return collect


# --- schemas -------------------------------------------------------------------------------

class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateRunRequest(_Body):
    screenshot_id: StrictStr

    @model_validator(mode="after")
    def _screenshot(self) -> "CreateRunRequest":
        if not is_valid_screenshot_id(self.screenshot_id):
            raise ValueError("screenshot_id must be 64 lowercase hexadecimal characters")
        return self


class ConfirmRequest(_Body):
    exchange: StrictStr
    market_type: StrictStr = "SPOT"
    symbol: StrictStr
    interval: StrictStr
    lookback: StrictInt = DEFAULT_LOOKBACK

    @model_validator(mode="after")
    def _market(self) -> "ConfirmRequest":
        validate_market(self.exchange, self.market_type, self.symbol, self.interval,
                        self.lookback)
        return self


class ClaimRequest(_Body):
    robot_id: Label  # e.g. the UiPath robot or machine name, for traceability


class ExtractionRequest(_Body):
    status: Literal["SUCCEEDED", "FAILED"]
    candidate: ExtractionCandidate | None = None
    provider: Label | None = None
    model: Label | None = None
    prompt_version: Label | None = None
    failure_code: Code | None = None

    @model_validator(mode="after")
    def _consistent(self) -> "ExtractionRequest":
        if self.status == "SUCCEEDED" and (self.candidate is None or self.failure_code):
            raise ValueError("SUCCEEDED needs a candidate and no failure_code")
        if self.status == "FAILED" and (self.candidate is not None or not self.failure_code):
            raise ValueError("FAILED needs a failure_code (e.g. the extraction error code) "
                             "and no candidate")
        return self


class LinkJobRequest(_Body):
    analysis_job_id: uuid.UUID


class StageRequest(_Body):
    status: Literal["EXTRACTING", "ANALYSIS_RUNNING", "COLLECTING_INTELLIGENCE", "INTERPRETING"]


class FailRequest(_Body):
    error_code: Code
    error_message: Annotated[StrictStr, Field(max_length=2000)] | None = None


class WorkflowRunOut(BaseModel):
    """A run as clients see it: everything except the claim token's hash."""

    record_version: int
    run_id: str
    revision: int
    status: RunStatus
    created_at: datetime
    updated_at: datetime
    screenshot_id: str
    robot_id: str | None
    claimed: bool
    extraction_status: ExtractionStatus
    extraction: ExtractionRecord | None
    confirmation_status: ConfirmationStatus
    confirmed_metadata: ConfirmedMetadata | None
    analysis_job_id: str | None
    analysis_status: AnalysisStatus
    report_status: ReportStatus
    error_code: str | None
    error_message: str | None
    stage_timestamps: dict[RunStatus, AwareDatetime]


class WorkflowRunSummary(BaseModel):
    """List view of a run: metadata only (no claim token or hash, extraction, report or AI)."""

    run_id: str
    created_at: datetime
    updated_at: datetime
    status: RunStatus
    confirmed_metadata: ConfirmedMetadata | None
    robot_id: str | None
    analysis_job_id: str | None
    analysis_status: AnalysisStatus
    report_status: ReportStatus
    error_code: str | None
    stage_timestamps: dict[RunStatus, AwareDatetime]


class WorkflowRunListOut(BaseModel):
    runs: list[WorkflowRunSummary]
    total: int  # readable runs in the store
    skipped: int  # unreadable records left out
    limit: int


class ClaimOut(BaseModel):
    run: WorkflowRunOut
    claim_token: str  # shown only in this response; send it as X-Workflow-Claim-Token
    claim_header: str = CLAIM_HEADER


class ConfirmationOut(BaseModel):
    run_id: str
    status: RunStatus
    confirmation_status: ConfirmationStatus
    confirmed_metadata: ConfirmedMetadata | None
    # Body for POST /api/v1/analysis-jobs once confirmed, with the Idempotency-Key to use.
    analysis_job_request: dict[str, Any] | None
    idempotency_key: str


class TriggerIntelligenceRequest(_Body):
    """Empty: the market comes from the run's confirmed metadata, never from the robot."""


class SectionSummary(BaseModel):
    status: str
    queried: bool
    facts: int
    sources: int
    collected_at: datetime | None


class IntelligenceOut(BaseModel):
    run_id: str
    run_status: RunStatus
    collection_status: CollectionStatus
    terminal: bool  # COMPLETED or ABANDONED: stop polling
    attempt: int
    started_at: datetime
    finished_at: datetime | None
    outcome: str | None  # collected | partial | nothing_collected
    error_code: str | None
    sections: dict[str, SectionSummary]  # counts only; facts appear in the report


def intelligence_out(record: IntelligenceRecord, run: WorkflowRun) -> IntelligenceOut:
    sections = {name: SectionSummary(status=s.status, queried=s.queried, facts=len(s.facts),
                                     sources=len(s.sources), collected_at=s.collected_at)
                for name, s in (record.sections or {}).items()}
    return IntelligenceOut(
        run_id=record.run_id, run_status=run.status, collection_status=record.status,
        terminal=record.status is not CollectionStatus.RUNNING, attempt=record.attempt,
        started_at=record.started_at, finished_at=record.finished_at, outcome=record.outcome,
        error_code=record.error_code, sections=sections)


class InterpretationOut(BaseModel):
    run_id: str
    run_status: RunStatus
    interpretation_status: InterpretationStatus
    terminal: bool  # COMPLETED or ABANDONED: stop polling
    attempt: int
    outcome: str | None  # available | unavailable | failed
    error_code: str | None
    message: str | None  # safe text for unavailable/failed; never provider output
    provider: str | None
    model: str | None
    prompt_version: str
    evidence_sha256: str
    started_at: datetime
    finished_at: datetime | None
    rejected_issues: int = 0
    # Stable codes and answer-schema field paths only (never rejected text); schema
    # rejections may add a schema_error (Pydantic error type).
    rejection_diagnostics: list[dict[str, str | None]] = []


def interpretation_out(record: InterpretationRecord, run: WorkflowRun) -> InterpretationOut:
    section = record.section() if record.status is InterpretationStatus.COMPLETED else None
    return InterpretationOut(
        run_id=record.run_id, run_status=run.status, interpretation_status=record.status,
        terminal=record.status is not InterpretationStatus.RUNNING, attempt=record.attempt,
        outcome=record.outcome, error_code=record.error_code,
        message=(section.limitations[0] if section and section.limitations else None),
        provider=record.provider, model=record.model, prompt_version=record.prompt_version,
        evidence_sha256=record.evidence_sha256, started_at=record.started_at,
        finished_at=record.finished_at, rejected_issues=record.rejected_issues,
        rejection_diagnostics=[d.as_dict() for d in record.rejection_diagnostics])


def run_out(run: WorkflowRun) -> WorkflowRunOut:
    data = run.model_dump(exclude={"claim_token_sha256"})
    return WorkflowRunOut(**data, claimed=run.claim_token_sha256 is not None)


def analysis_job_body(run: WorkflowRun) -> dict[str, Any] | None:
    metadata = run.confirmed_metadata
    if metadata is None:
        return None
    return {"exchange": metadata.exchange, "market_type": metadata.market_type,
            "symbol": metadata.symbol, "interval": metadata.interval,
            "lookback": metadata.lookback, "include_open": False,
            "screenshot_id": run.screenshot_id}


def _secrets(settings: Settings) -> list[str]:
    values = [settings.SERVICE_TOKEN or ""]
    for name in ("ROBOT_SERVICE_TOKEN", "GEMINI_API_KEY", "COINGECKO_API_KEY",
                 "X_API_BEARER_TOKEN"):
        secret = getattr(settings, name, None)
        if secret is not None:
            values.append(secret.get_secret_value())
    return [v for v in values if v]


ClaimToken = Annotated[str | None, Header(alias=CLAIM_HEADER)]


# --- website -------------------------------------------------------------------------------

@router.post("", status_code=201, response_model=WorkflowRunOut, responses=_COMMON,
             dependencies=[Depends(require_service_token)])
def create_workflow_run(
    body: CreateRunRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    settings: Settings = Depends(get_settings),
    store: WorkflowRunStore = Depends(get_workflow_store),
) -> WorkflowRunOut:
    key = validate_idempotency_key(idempotency_key) if idempotency_key is not None else None
    open_store(settings.SCREENSHOT_STORAGE_DIR).get(body.screenshot_id)  # 404 / 503
    run, created = service.create_run(store, body.screenshot_id, idempotency_key=key)
    response.headers["Location"] = f"{PATH}/{run.run_id}"
    if not created:
        response.status_code = 200
        response.headers[REPLAYED_HEADER] = "true"
    return run_out(run)


@router.get("", response_model=WorkflowRunListOut, responses=_COMMON,
            dependencies=[Depends(require_service_token)])
def list_workflow_runs(
    limit: Annotated[int, Query(ge=1, le=service.MAX_LIST_LIMIT)] = 50,
    store: WorkflowRunStore = Depends(get_workflow_store),
) -> WorkflowRunListOut:
    """Newest runs first (website role only; read-only, from the run store)."""
    runs, total, skipped = service.list_runs(store, limit)
    return WorkflowRunListOut(
        runs=[WorkflowRunSummary(**run.model_dump(include=set(WorkflowRunSummary.model_fields)))
              for run in runs],
        total=total, skipped=skipped, limit=limit)


@router.post("/{run_id}/confirm", response_model=WorkflowRunOut, responses=_COMMON,
             dependencies=[Depends(require_service_token)])
def confirm_workflow_run(run_id: str, body: ConfirmRequest,
                         store: WorkflowRunStore = Depends(get_workflow_store)) -> WorkflowRunOut:
    return run_out(service.confirm(store, run_id, exchange=body.exchange,
                                   market_type=body.market_type, symbol=body.symbol,
                                   interval=body.interval, lookback=body.lookback))


@router.post("/{run_id}/cancel", response_model=WorkflowRunOut, responses=_COMMON,
             dependencies=[Depends(require_service_token)])
def cancel_workflow_run(run_id: str,
                        store: WorkflowRunStore = Depends(get_workflow_store)) -> WorkflowRunOut:
    return run_out(service.cancel(store, run_id))


@router.get("/{run_id}/report", response_model=UnifiedReport, responses=_COMMON,
            dependencies=[Depends(require_service_token)])
def read_workflow_report(run_id: str,
                         store: WorkflowRunStore = Depends(get_workflow_store)) -> UnifiedReport:
    return service.get_report(store, run_id)


# --- shared --------------------------------------------------------------------------------

@router.get("/{run_id}", response_model=WorkflowRunOut, responses=_COMMON,
            dependencies=[Depends(require_service_or_robot_token)])
def read_workflow_run(run_id: str,
                      store: WorkflowRunStore = Depends(get_workflow_store)) -> WorkflowRunOut:
    return run_out(service.get_run(store, run_id))


# --- robot ---------------------------------------------------------------------------------

@router.post("/claim-next", response_model=ClaimOut, responses={**_ROBOT, 204: {
    "description": "No PENDING run"}}, dependencies=[Depends(require_robot_token)])
def claim_next_workflow_run(body: ClaimRequest,
                            store: WorkflowRunStore = Depends(get_workflow_store)):
    claimed = service.claim_next(store, body.robot_id)
    if claimed is None:
        return Response(status_code=204)
    run, token = claimed
    return ClaimOut(run=run_out(run), claim_token=token)


@router.post("/{run_id}/claim", response_model=ClaimOut, responses=_ROBOT,
             dependencies=[Depends(require_robot_token)])
def claim_workflow_run(run_id: str, body: ClaimRequest,
                       store: WorkflowRunStore = Depends(get_workflow_store)) -> ClaimOut:
    run, token = service.claim(store, run_id, body.robot_id)
    return ClaimOut(run=run_out(run), claim_token=token)


@router.post("/{run_id}/extraction", response_model=WorkflowRunOut, responses=_ROBOT,
             dependencies=[Depends(require_robot_token)])
def submit_workflow_extraction(run_id: str, body: ExtractionRequest,
                               claim_token: ClaimToken = None,
                               store: WorkflowRunStore = Depends(get_workflow_store),
                               ) -> WorkflowRunOut:
    return run_out(service.submit_extraction(
        store, run_id, claim_token, succeeded=body.status == "SUCCEEDED",
        candidate=body.candidate, provider=body.provider, model=body.model,
        prompt_version=body.prompt_version, failure_code=body.failure_code))


@router.get("/{run_id}/confirmation", response_model=ConfirmationOut, responses=_ROBOT,
            dependencies=[Depends(require_robot_token)])
def read_workflow_confirmation(run_id: str, claim_token: ClaimToken = None,
                               store: WorkflowRunStore = Depends(get_workflow_store),
                               ) -> ConfirmationOut:
    run = service.read_confirmation(store, run_id, claim_token)
    return ConfirmationOut(run_id=run.run_id, status=run.status,
                           confirmation_status=run.confirmation_status,
                           confirmed_metadata=run.confirmed_metadata,
                           analysis_job_request=analysis_job_body(run),
                           idempotency_key=service.idempotency_key_for(run.run_id))


@router.post("/{run_id}/analysis-job", response_model=WorkflowRunOut, responses=_ROBOT,
             dependencies=[Depends(require_robot_token)])
def link_workflow_analysis_job(run_id: str, body: LinkJobRequest,
                               claim_token: ClaimToken = None,
                               store: WorkflowRunStore = Depends(get_workflow_store),
                               jobs: AnalysisJobGateway = Depends(get_job_gateway),
                               ) -> WorkflowRunOut:
    return run_out(service.link_analysis_job(store, run_id, claim_token,
                                             str(body.analysis_job_id), jobs))


@router.post("/{run_id}/stage", response_model=WorkflowRunOut, responses=_ROBOT,
             dependencies=[Depends(require_robot_token)])
def advance_workflow_run(run_id: str, body: StageRequest, claim_token: ClaimToken = None,
                         store: WorkflowRunStore = Depends(get_workflow_store),
                         jobs: AnalysisJobGateway = Depends(get_job_gateway)) -> WorkflowRunOut:
    return run_out(service.advance(store, run_id, claim_token, RunStatus(body.status), jobs))


@router.post("/{run_id}/fail", response_model=WorkflowRunOut, responses=_ROBOT,
             dependencies=[Depends(require_robot_token)])
def fail_workflow_run(run_id: str, body: FailRequest, claim_token: ClaimToken = None,
                      settings: Settings = Depends(get_settings),
                      store: WorkflowRunStore = Depends(get_workflow_store)) -> WorkflowRunOut:
    return run_out(service.fail(store, run_id, claim_token, error_code=body.error_code,
                                error_message=body.error_message, redact=_secrets(settings)))


@router.post("/{run_id}/intelligence", status_code=202, response_model=IntelligenceOut,
             responses={**_ROBOT, 200: {"description": "Collection already finished"}},
             dependencies=[Depends(require_robot_token)])
def trigger_workflow_intelligence(
    run_id: str, response: Response, body: TriggerIntelligenceRequest | None = None,
    claim_token: ClaimToken = None,
    store: WorkflowRunStore = Depends(get_workflow_store),
    jobs: AnalysisJobGateway = Depends(get_job_gateway),
    collector: collection_ops.Collector = Depends(get_intelligence_collector),
    runner: IntelligenceRunner = Depends(get_intelligence_runner),
) -> IntelligenceOut:
    record, start = collection_ops.start_collection(store, run_id, claim_token, jobs)
    if start:
        attempt = record.attempt
        runner.submit(lambda: collection_ops.run_collection(store, run_id, attempt, collector))
        logger.info("intelligence collection started",
                    extra={"run_id": run_id, "intel_attempt": attempt})
    record = collection_ops.load_record(store, run_id) or record  # may already be finished
    if record.status is not CollectionStatus.RUNNING:
        response.status_code = 200
    return intelligence_out(record, store.load(run_id))


@router.get("/{run_id}/intelligence", response_model=IntelligenceOut, responses=_ROBOT,
            dependencies=[Depends(require_robot_token)])
def read_workflow_intelligence(run_id: str, claim_token: ClaimToken = None,
                               store: WorkflowRunStore = Depends(get_workflow_store),
                               ) -> IntelligenceOut:
    record = collection_ops.read_collection(store, run_id, claim_token)
    return intelligence_out(record, store.load(run_id))


@router.post("/{run_id}/interpretation", status_code=202, response_model=InterpretationOut,
             responses={**_ROBOT, 200: {"description": "Interpretation already finished"}},
             dependencies=[Depends(require_robot_token)])
def trigger_workflow_interpretation(
    run_id: str, response: Response, body: TriggerIntelligenceRequest | None = None,
    claim_token: ClaimToken = None,
    store: WorkflowRunStore = Depends(get_workflow_store),
    jobs: AnalysisJobGateway = Depends(get_job_gateway),
    interpreter: ai_ops.Interpreter = Depends(get_interpreter),
    runner: IntelligenceRunner = Depends(get_interpretation_runner),
) -> InterpretationOut:
    record, pack = ai_ops.start_interpretation(store, run_id, claim_token, jobs)
    if pack is not None:
        attempt = record.attempt
        runner.submit(lambda: ai_ops.run_interpretation(store, run_id, attempt, pack,
                                                        interpreter))
        logger.info("AI interpretation started",
                    extra={"run_id": run_id, "ai_attempt": attempt})
    record = ai_ops.load_interpretation(store, run_id) or record
    if record.status is not InterpretationStatus.RUNNING:
        response.status_code = 200
    return interpretation_out(record, store.load(run_id))


@router.get("/{run_id}/interpretation", response_model=InterpretationOut, responses=_ROBOT,
            dependencies=[Depends(require_robot_token)])
def read_workflow_interpretation(run_id: str, claim_token: ClaimToken = None,
                                 store: WorkflowRunStore = Depends(get_workflow_store),
                                 ) -> InterpretationOut:
    record = ai_ops.read_interpretation(store, run_id, claim_token)
    return interpretation_out(record, store.load(run_id))


_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def chart_exchange_reader(settings: Settings):
    """The exchange the run's chart showed, from its stored extraction sidecar.

    Local file reads only: the sidecar must match the provider, model and prompt version
    recorded on the run; nothing is requested from a vision provider. None when unknown.
    """
    def read(run: WorkflowRun) -> ScreenshotExchange | None:
        extraction = run.extraction
        if extraction is None or extraction.status is not ExtractionStatus.SUCCEEDED or \
                not (extraction.provider and extraction.model and extraction.prompt_version):
            return None
        shots = open_store(settings.SCREENSHOT_STORAGE_DIR)
        cached = load_cached(sidecar_path(shots, run.screenshot_id), run.screenshot_id,
                             provider=extraction.provider, model=extraction.model,
                             prompt_version=extraction.prompt_version)
        value = cached[0].extraction.exchange.value if cached is not None else None
        label = " ".join(_CONTROL.sub(" ", value).split())[:60] if isinstance(value, str) else ""
        if not label:
            return None
        candidate = extraction.candidate
        return ScreenshotExchange(label=label,
                                  normalized=candidate.exchange if candidate else None)
    return read


@router.post("/{run_id}/report", status_code=201, response_model=UnifiedReport,
             responses=_ROBOT, dependencies=[Depends(require_robot_token)])
def submit_workflow_report(run_id: str, body: ReportSubmission, claim_token: ClaimToken = None,
                           store: WorkflowRunStore = Depends(get_workflow_store),
                           jobs: AnalysisJobGateway = Depends(get_job_gateway),
                           settings: Settings = Depends(get_settings)) -> UnifiedReport:
    interpretation = body.ai_interpretation.interpretation
    if interpretation is not None:
        run = service.read_confirmation(store, run_id, claim_token)  # claim checked first
        try:
            parsed = JobInterpretationOut.model_validate(interpretation)
        except PydanticValidationError:
            raise ValidationError("ai_interpretation.interpretation is not an interpretation "
                                  "response of this API") from None
        if str(parsed.job_id) != run.analysis_job_id:
            raise ValidationError("ai_interpretation belongs to another analysis job")
    _, report = service.complete(store, run_id, claim_token, body, jobs,
                                 chart_exchange=chart_exchange_reader(settings))
    return report
