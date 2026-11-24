"""Stored AI interpretation record of a workflow run (`<run_id>.interpretation.json`).

Operations are in `backend/workflows/ai_interpretation.py`; this module only defines the
record and how report completion reads it (no dependency on the service module).
"""

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_serializer,
)
from pydantic import ValidationError as PydanticValidationError
from pydantic import model_validator

from backend.ai.diagnostics import CODES, FIELD_PATH, MAX_DIAGNOSTICS, SCHEMA_ERRORS, summary
from backend.ai.multi_interpreter import SAFE_MESSAGES
from backend.ai.providers import FAILOVER_CODES
from backend.core.errors import ConflictError
from backend.workflows.report import AiInterpretationSection
from backend.workflows.schema import Code, Label, WorkflowRun
from backend.workflows.store import WorkflowRunStore, WorkflowStateCorruptError

RECORD_VERSION = 1
MAX_ATTEMPTS = 2
# > the longest provider chain: Gemini (max 120 s) + DeepSeek (max 120 s) with failover
# (MA-18), plus evidence building; < the robot's 600 s interpretation poll timeout.
LEASE_SECONDS = 300



class RejectionDiagnostic(BaseModel):
    """One stable rejection code (backend.ai.diagnostics) and the answer field it concerns."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: StrictStr
    field: StrictStr | None = None
    schema_error: StrictStr | None = None  # Pydantic error type, schema_invalid only

    @model_validator(mode="after")
    def _known(self) -> "RejectionDiagnostic":
        if self.code not in CODES:
            raise ValueError("unknown rejection code")
        if self.field is not None and not FIELD_PATH.match(self.field):
            raise ValueError("rejection field is not an answer-schema path")
        if self.schema_error is not None and (
                self.code != "schema_invalid" or self.schema_error not in SCHEMA_ERRORS):
            raise ValueError("schema_error is a known Pydantic type of a schema_invalid code")
        return self

    @model_serializer(mode="wrap")
    def _omit_unset_schema_error(self, handler):
        """Stored and exposed as {code, field}; schema_error only when set (older records
        and every non-schema code keep their exact shape)."""
        data = handler(self)
        if data.get("schema_error") is None:
            data.pop("schema_error", None)
        return data

    def as_dict(self) -> dict[str, str | None]:
        return self.model_dump()


class ProviderAttempt(BaseModel):
    """One provider asked for this interpretation (MA-18): names and safe codes only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Label
    model: Label | None = None
    outcome: Literal["available", "failed"]
    code: Code | None = None
    request_sent: StrictBool
    cached: StrictBool = False

    @model_validator(mode="after")
    def _consistent(self) -> "ProviderAttempt":
        if (self.outcome == "available") != (self.code is None):
            raise ValueError("a failed attempt has a code; an available one has none")
        if self.code is not None and self.code not in SAFE_MESSAGES:
            raise ValueError("unknown attempt code")
        if self.cached and (self.request_sent or self.outcome != "available"):
            raise ValueError("a cached attempt reused an available answer without a request")
        return self


class ProviderRouting(BaseModel):
    """Primary provider, providers asked, final provider and why failover did (not) happen."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    primary_provider: Label
    final_provider: Label | None = None
    fallback_reason: Code | None = None  # the primary's failure code that triggered it
    fallback_skipped: Literal["not_eligible", "no_alternate", "secondary_unavailable",
                              "secondary_paid_refused", "same_provider"] | None = None
    requests_sent: StrictInt = Field(ge=0, le=2)
    attempts: list[ProviderAttempt] = Field(min_length=1, max_length=2)

    @model_validator(mode="after")
    def _consistent(self) -> "ProviderRouting":
        names = [a.provider for a in self.attempts]
        if names[0] != self.primary_provider or len(set(names)) != len(names):
            raise ValueError("the first attempt is the primary; no provider is asked twice")
        if self.requests_sent != sum(a.request_sent for a in self.attempts):
            raise ValueError("requests_sent counts the attempts that sent a request")
        if self.fallback_reason is not None and self.fallback_reason not in FAILOVER_CODES:
            raise ValueError("fallback_reason is a failover code")
        if len(self.attempts) == 2 and (self.fallback_reason is None
                                        or self.fallback_skipped is not None):
            raise ValueError("a second provider is asked only after an eligible failure")
        available = [a.provider for a in self.attempts if a.outcome == "available"]
        if self.final_provider != (available[-1] if available else None):
            raise ValueError("final_provider is the provider that answered")
        return self

    def limitation(self) -> str | None:
        """One safe report line when a second provider was involved."""
        if len(self.attempts) < 2:
            return None
        first, second = self.attempts
        why = _SHORT.get(first.code or "", "failed")
        if self.final_provider == second.provider:
            return (f"The primary AI provider ({first.provider}) {why}; this interpretation "
                    f"is from the fallback provider ({second.provider}).")
        tail = (_SHORT.get(second.code or "", "failed") if second.request_sent
                else "was not asked (its local request limit or cooldown applies)")
        return (f"The primary AI provider ({first.provider}) {why}; the fallback provider "
                f"({second.provider}) {tail}.")


_SHORT = {
    "interpretation_rate_limited": "was rate limited",
    "interpretation_quota_exhausted": "had no quota or balance left",
    "interpretation_request_limit_reached": "reached its local daily request limit",
    "interpretation_timeout": "did not answer in time",
    "interpretation_upstream_unavailable": "could not be reached",
    "interpretation_output_rejected": "gave an answer that failed the evidence checks",
    "interpretation_output_invalid": "returned no usable answer",
    "interpretation_output_blocked": "blocked the answer",
}


class InterpretationStatus(StrEnum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    ABANDONED = "ABANDONED"


class InterpretationRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    record_version: Literal[1] = RECORD_VERSION
    run_id: StrictStr
    analysis_job_id: StrictStr
    evidence_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    prompt_version: Label
    status: InterpretationStatus
    attempt: StrictInt = Field(ge=1, le=MAX_ATTEMPTS)
    started_at: AwareDatetime
    lease_expires_at: AwareDatetime
    finished_at: AwareDatetime | None = None
    outcome: Literal["available", "unavailable", "failed"] | None = None
    error_code: Code | None = None
    provider: Label | None = None
    model: Label | None = None
    rejected_issues: StrictInt = Field(default=0, ge=0)
    # Added in Phase 2F.5; records written before have none (still valid).
    rejection_diagnostics: list[RejectionDiagnostic] = Field(default_factory=list,
                                                             max_length=MAX_DIAGNOSTICS)
    result: dict[str, Any] | None = None
    # Added in MA-18, only when failover is enabled; absent otherwise (older records and
    # single-provider installations keep their exact shape).
    provider_routing: ProviderRouting | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_routing(self, handler):
        data = handler(self)
        if data.get("provider_routing") is None:
            data.pop("provider_routing", None)
        return data

    @model_validator(mode="after")
    def _consistent(self) -> "InterpretationRecord":
        if self.status is InterpretationStatus.COMPLETED:
            if self.outcome is None or self.finished_at is None:
                raise ValueError("a completed interpretation has an outcome and finished_at")
            if (self.outcome == "available") != (self.result is not None):
                raise ValueError("only an available interpretation has a result")
            if self.outcome != "available" and self.error_code is None:
                raise ValueError("an unavailable/failed interpretation has an error_code")
        elif self.result is not None or self.outcome is not None:
            raise ValueError(f"a {self.status} interpretation has no outcome")
        if self.status is InterpretationStatus.RUNNING and self.finished_at is not None:
            raise ValueError("a running interpretation has no finished_at")
        if self.status is InterpretationStatus.ABANDONED and self.error_code is None:
            raise ValueError("an abandoned interpretation has an error_code")
        if self.rejection_diagnostics and self.outcome != "failed":
            raise ValueError("only a failed interpretation has rejection diagnostics")
        if self.result is not None and (
                self.result.get("analysis_job_id") != self.analysis_job_id
                or (self.result.get("provenance") or {}).get("evidence_sha256")
                != self.evidence_sha256):
            raise ValueError("the stored result belongs to other evidence")
        if self.provider_routing is not None:
            if self.status is not InterpretationStatus.COMPLETED or self.outcome == "unavailable":
                raise ValueError("provider routing belongs to a completed, queried interpretation")
            final = self.provider_routing.final_provider
            if (self.outcome == "available") != (final is not None) or (
                    final is not None and final != self.provider):
                raise ValueError("provider routing does not match the stored provider")
        return self

    def lease_expired(self, now: datetime) -> bool:
        return self.status is InterpretationStatus.RUNNING and now >= self.lease_expires_at

    def section(self) -> AiInterpretationSection:
        """The report's `ai_interpretation` for a COMPLETED record."""
        routed = self.provider_routing.limitation() if self.provider_routing else None
        if self.outcome == "available":
            assert self.result is not None
            return AiInterpretationSection(
                status="available", queried=True, provider=self.provider, model=self.model,
                prompt_version=self.prompt_version, interpretation=self.result,
                generated_at=self.finished_at, limitations=[routed] if routed else [])
        message = SAFE_MESSAGES.get(self.error_code or "", SAFE_MESSAGES["interpretation_error"])
        if self.outcome == "unavailable":
            return AiInterpretationSection(status="unavailable", queried=False,
                                           limitations=[message])
        limitations = [message] + ([routed] if routed else [])
        if self.rejection_diagnostics:
            limitations.append(summary([d.as_dict() for d in self.rejection_diagnostics],
                                       max(self.rejected_issues, len(self.rejection_diagnostics))))
        return AiInterpretationSection(status="failed", queried=True, provider=self.provider,
                                       model=self.model, limitations=limitations)


class InterpretationRunningError(ConflictError):
    code = "interpretation_running"


def load_interpretation(store: WorkflowRunStore, run_id: str) -> InterpretationRecord | None:
    data = store.load_interpretation(run_id)
    if data is None:
        return None
    try:
        record = InterpretationRecord.model_validate(data)
    except PydanticValidationError:
        raise WorkflowStateCorruptError("stored interpretation record is invalid") from None
    if record.run_id != run_id:
        raise WorkflowStateCorruptError("stored interpretation record is invalid")
    return record


def report_ai_section(store: WorkflowRunStore, run: WorkflowRun) -> AiInterpretationSection | None:
    """The stored AI section for the report; None when the run has no interpretation record."""
    record = load_interpretation(store, run.run_id)
    if record is None:
        return None
    if record.status is InterpretationStatus.RUNNING:
        raise InterpretationRunningError("AI interpretation is still running; poll "
                                         "GET /api/v1/workflow-runs/{run_id}/interpretation")
    if record.status is not InterpretationStatus.COMPLETED or \
            record.analysis_job_id != run.analysis_job_id:
        raise WorkflowStateCorruptError("stored interpretation record does not match the run")
    return record.section()
