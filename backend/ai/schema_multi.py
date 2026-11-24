"""Output schema of the multi-source interpretation (model output, validated).

The model writes `MultiSourceInterpretation`. Fields the model must not decide are
added by the backend after validation (`StoredMultiInterpretation`): the evidence
references actually cited, the data-availability summary (from the stored sections,
not from the model), provenance and `generated_at`.

There is no recommendation field. Scenarios are optional and conditional; the model may
leave any of them out, and may not give buy/sell instructions (grounding_multi).
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

INTERPRETATION_SCHEMA = "multi_source_v1"

Availability = Literal["available", "partial", "unavailable"]
Confidence = Literal["low", "medium", "high"]
FactIds = list[str]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SourceAssessment(_Strict):
    """One source family. `unavailable` means: no evidence, nothing assumed."""

    availability: Availability
    summary: str = Field(min_length=1, max_length=700)
    supporting_fact_ids: FactIds = Field(default_factory=list, max_length=12)


class SynthesisItem(_Strict):
    statement: str = Field(min_length=1, max_length=600)
    supporting_fact_ids: FactIds = Field(min_length=1, max_length=12)
    confidence: Confidence


class ConditionalScenario(_Strict):
    condition: str = Field(min_length=1, max_length=300)
    implication: str = Field(min_length=1, max_length=300)
    invalidation: str = Field(min_length=1, max_length=300)
    supporting_fact_ids: FactIds = Field(min_length=1, max_length=8)


class MultiSourceInterpretation(_Strict):
    technical_assessment: SourceAssessment
    project_assessment: SourceAssessment
    social_assessment: SourceAssessment
    news_assessment: SourceAssessment
    geopolitical_macro_assessment: SourceAssessment
    cross_source_synthesis: list[SynthesisItem] = Field(default_factory=list, max_length=6)
    bullish_scenario: ConditionalScenario | None = None
    bearish_scenario: ConditionalScenario | None = None
    neutral_scenario: ConditionalScenario | None = None
    invalidation_conditions: list[str] = Field(default_factory=list, max_length=6)
    confidence: Confidence
    confidence_basis: str = Field(min_length=1, max_length=500)
    uncertainties: list[str] = Field(min_length=1, max_length=10)


ASSESSMENT_SECTIONS = {
    "technical_assessment": "technical_analysis",
    "project_assessment": "project_intelligence",
    "social_assessment": "x_intelligence",
    "news_assessment": "news_intelligence",
    "geopolitical_macro_assessment": "geopolitical_intelligence",
}


def multi_interpretation_json_schema() -> dict:
    return MultiSourceInterpretation.model_json_schema()


def _bounds(model: type[BaseModel], name: str) -> tuple[int | None, int | None]:
    """(min_length, max_length) declared on a field (characters or items), from metadata."""
    low = high = None
    for item in model.model_fields[name].metadata:
        low = getattr(item, "min_length", low)
        high = getattr(item, "max_length", high)
    return low, high


def schema_limits() -> dict[str, tuple[int | None, int | None]]:
    """The schema's own length limits, used verbatim by the prompt (no copied numbers)."""
    return {
        "assessment_summary": _bounds(SourceAssessment, "summary"),
        "assessment_fact_ids": _bounds(SourceAssessment, "supporting_fact_ids"),
        "synthesis_statement": _bounds(SynthesisItem, "statement"),
        "synthesis_fact_ids": _bounds(SynthesisItem, "supporting_fact_ids"),
        "synthesis_items": _bounds(MultiSourceInterpretation, "cross_source_synthesis"),
        "scenario_condition": _bounds(ConditionalScenario, "condition"),
        "scenario_implication": _bounds(ConditionalScenario, "implication"),
        "scenario_invalidation": _bounds(ConditionalScenario, "invalidation"),
        "scenario_fact_ids": _bounds(ConditionalScenario, "supporting_fact_ids"),
        "invalidation_conditions": _bounds(MultiSourceInterpretation, "invalidation_conditions"),
        "confidence_basis": _bounds(MultiSourceInterpretation, "confidence_basis"),
        "uncertainties": _bounds(MultiSourceInterpretation, "uncertainties"),
    }
