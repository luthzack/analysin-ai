"""Unified report contract (report_schema_version 1).

The report a completed workflow run exposes to the website. Its parts and who
supplies them:

- `technical_analysis`: built by the backend from the stored result of the run's
  own SUCCEEDED analysis job, never taken from the robot's request;
- `project_intelligence`, `x_intelligence`, `news_intelligence`,
  `geopolitical_intelligence`: `IntelligenceSection`s posted by the robot.
  Each one that is not posted is recorded as `unavailable` with `queried: false`
  and a limitation saying it was not collected; nothing is invented;
- `ai_interpretation`: optional, posted by the robot (the body of
  POST /api/v1/analysis-jobs/{job_id}/interpretation), `unavailable` otherwise;
- `evidence`, `sources`, `data_availability`: derived by the backend from the
  parts above.

Section rules (`IntelligenceSection`), so a report cannot claim more than it has:

| status      | queried | facts | sources | limitations | collected_at |
|-------------|---------|-------|---------|-------------|--------------|
| available   | true    | >= 1  | >= 1    | any         | required     |
| partial     | true    | >= 1  | >= 1    | >= 1        | required     |
| failed      | true    | none  | none    | >= 1        | optional     |
| unavailable | any     | none  | none    | >= 1        | optional     |

Every fact cites at least one source id of its own section; ids are unique.
"""

import math
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    field_validator,
    model_serializer,
    model_validator,
)

from backend.workflows.schema import ConfirmedMetadata, Label, ShortText

REPORT_SCHEMA_VERSION = 1
SECTION_NAMES = ("project_intelligence", "x_intelligence", "news_intelligence",
                 "geopolitical_intelligence")
NOT_COLLECTED = "Not collected in this workflow run."

SectionStatus = Literal["available", "partial", "unavailable", "failed"]
Text300 = Annotated[StrictStr, Field(min_length=1, max_length=300)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SourceRef(_Strict):
    id: Annotated[StrictStr, Field(pattern=r"^S[0-9]{1,4}$")]
    title: Text300
    url: Annotated[StrictStr, Field(max_length=2000)] | None = None
    publisher: Annotated[StrictStr, Field(min_length=1, max_length=100)] | None = None
    published_at: AwareDatetime | None = None
    retrieved_at: AwareDatetime

    @field_validator("url")
    @classmethod
    def _http_url(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("https://", "http://")):
            raise ValueError("url must be an http(s) URL")
        if value is not None and any(ch.isspace() or ord(ch) < 32 for ch in value):
            raise ValueError("url must not contain whitespace or control characters")
        return value


class IntelFact(_Strict):
    id: Annotated[StrictStr, Field(pattern=r"^[A-Z]{1,4}[0-9]{1,4}$")]
    statement: Annotated[StrictStr, Field(min_length=1, max_length=600)]
    source_ids: list[StrictStr] = Field(min_length=1, max_length=20)
    observed_at: AwareDatetime | None = None
    values: dict[Annotated[StrictStr, Field(min_length=1, max_length=40)], float] = Field(
        default_factory=dict, max_length=20)

    @field_validator("values")
    @classmethod
    def _finite(cls, values: dict[str, float]) -> dict[str, float]:
        if not all(math.isfinite(v) for v in values.values()):
            raise ValueError("values must be finite numbers")
        return values


class IntelligenceSection(_Strict):
    status: SectionStatus
    queried: StrictBool = False
    facts: list[IntelFact] = Field(default_factory=list, max_length=50)
    sources: list[SourceRef] = Field(default_factory=list, max_length=50)
    limitations: list[Text300] = Field(default_factory=list, max_length=20)
    collected_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _honest(self) -> "IntelligenceSection":
        has_data = self.status in ("available", "partial")
        if has_data:
            if not self.queried or self.collected_at is None:
                raise ValueError(f"an {self.status} section was queried and has collected_at")
            if not self.facts or not self.sources:
                raise ValueError(f"an {self.status} section has facts and sources")
        elif self.facts or self.sources:
            raise ValueError(f"a {self.status} section has no facts or sources")
        if self.status == "failed" and not self.queried:
            raise ValueError("a failed section was queried")
        if self.status != "available" and not self.limitations:
            raise ValueError(f"a {self.status} section states its limitations")
        source_ids = [s.id for s in self.sources]
        if len(set(source_ids)) != len(source_ids):
            raise ValueError("source ids must be unique")
        fact_ids = [f.id for f in self.facts]
        if len(set(fact_ids)) != len(fact_ids):
            raise ValueError("fact ids must be unique")
        unknown = {i for f in self.facts for i in f.source_ids} - set(source_ids)
        if unknown:
            raise ValueError(f"facts cite unknown source ids: {', '.join(sorted(unknown))}")
        return self


def not_collected() -> IntelligenceSection:
    return IntelligenceSection(status="unavailable", queried=False, limitations=[NOT_COLLECTED])


class AiInterpretationSection(_Strict):
    status: Literal["available", "unavailable", "failed"]
    queried: StrictBool = False
    provider: Label | None = None
    model: Label | None = None
    prompt_version: Label | None = None
    # The body of POST /api/v1/analysis-jobs/{job_id}/interpretation; checked by the API layer.
    interpretation: dict[str, Any] | None = None
    limitations: list[Text300] = Field(default_factory=list, max_length=20)
    generated_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _honest(self) -> "AiInterpretationSection":
        if self.status == "available":
            if not self.queried or None in (self.provider, self.model, self.prompt_version,
                                            self.interpretation, self.generated_at):
                raise ValueError("an available interpretation names its provider, model, "
                                 "prompt_version, interpretation and generated_at")
        else:
            if self.interpretation is not None:
                raise ValueError(f"a {self.status} interpretation has no interpretation body")
            if not self.limitations:
                raise ValueError(f"a {self.status} interpretation states its limitations")
            if self.status == "failed" and not self.queried:
                raise ValueError("a failed interpretation was queried")
        return self


def interpretation_not_collected() -> AiInterpretationSection:
    return AiInterpretationSection(status="unavailable", queried=False,
                                   limitations=[NOT_COLLECTED])


class ReportSubmission(_Strict):
    """Robot request body of POST /api/v1/workflow-runs/{run_id}/report."""

    project_intelligence: IntelligenceSection = Field(default_factory=not_collected)
    x_intelligence: IntelligenceSection = Field(default_factory=not_collected)
    news_intelligence: IntelligenceSection = Field(default_factory=not_collected)
    geopolitical_intelligence: IntelligenceSection = Field(default_factory=not_collected)
    ai_interpretation: AiInterpretationSection = Field(
        default_factory=interpretation_not_collected)


class TechnicalAnalysisSection(_Strict):
    status: Literal["available"] = "available"
    source: Literal["analysis_job_result"] = "analysis_job_result"
    analysis_job_id: StrictStr
    completed_at: AwareDatetime
    result: dict[str, Any]  # exactly the stored job result (GET …/analysis-jobs/{id}/result)


class SectionSource(_Strict):
    section: StrictStr
    source: SourceRef


class SectionFact(_Strict):
    section: StrictStr
    fact: IntelFact


class ReportEvidence(_Strict):
    technical_facts: list[dict[str, Any]]  # result.evidence.facts, unchanged
    technical_known_gaps: list[StrictStr]
    intelligence_facts: list[SectionFact]


class ScreenshotExchange(_Strict):
    """What the uploaded chart showed, from the run's own stored vision read-out.

    `label` is the exchange as read from the chart (e.g. "KuCoin"); `normalized` is the
    supported exchange it maps to, or None when it is not supported. Reports written
    before this field have none; it is omitted when unknown.
    """

    label: Annotated[StrictStr, Field(min_length=1, max_length=60)]
    normalized: ShortText | None = None


class UnifiedReport(_Strict):
    report_schema_version: Literal[1] = REPORT_SCHEMA_VERSION
    run_id: StrictStr
    generated_at: AwareDatetime
    screenshot_id: StrictStr
    market: ConfirmedMetadata
    technical_analysis: TechnicalAnalysisSection
    project_intelligence: IntelligenceSection
    x_intelligence: IntelligenceSection
    news_intelligence: IntelligenceSection
    geopolitical_intelligence: IntelligenceSection
    ai_interpretation: AiInterpretationSection
    evidence: ReportEvidence
    sources: list[SectionSource]
    data_availability: dict[StrictStr, StrictStr]
    screenshot_exchange: ScreenshotExchange | None = None

    @model_serializer(mode="wrap")
    def _omit_unknown_screenshot_exchange(self, handler):
        data = handler(self)
        if data.get("screenshot_exchange") is None:
            data.pop("screenshot_exchange", None)
        return data


def build_report(*, run_id: str, screenshot_id: str, market: ConfirmedMetadata,
                 analysis_job_id: str, job_completed_at: datetime, job_result: dict[str, Any],
                 submission: ReportSubmission, generated_at: datetime,
                 screenshot_exchange: ScreenshotExchange | None = None) -> UnifiedReport:
    """Assemble the report; the technical part comes only from the stored job result."""
    evidence = job_result.get("evidence") if isinstance(job_result, dict) else None
    facts = evidence.get("facts") if isinstance(evidence, dict) else None
    gaps = evidence.get("known_gaps") if isinstance(evidence, dict) else None
    if not isinstance(facts, list) or not isinstance(gaps, list):
        raise ValueError("the analysis job result has no evidence facts and known gaps")
    sections = {name: getattr(submission, name) for name in SECTION_NAMES}
    return UnifiedReport(
        run_id=run_id, generated_at=generated_at, screenshot_id=screenshot_id, market=market,
        technical_analysis=TechnicalAnalysisSection(
            analysis_job_id=analysis_job_id, completed_at=job_completed_at, result=job_result),
        ai_interpretation=submission.ai_interpretation,
        evidence=ReportEvidence(
            technical_facts=list(facts), technical_known_gaps=[str(g) for g in gaps],
            intelligence_facts=[SectionFact(section=name, fact=fact)
                                for name, section in sections.items() for fact in section.facts]),
        sources=[SectionSource(section=name, source=source)
                 for name, section in sections.items() for source in section.sources],
        data_availability={"technical_analysis": "available",
                           **{name: section.status for name, section in sections.items()},
                           "ai_interpretation": submission.ai_interpretation.status},
        screenshot_exchange=screenshot_exchange,
        **sections,
    )
