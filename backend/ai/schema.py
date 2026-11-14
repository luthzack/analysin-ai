"""Validated output schema for AI interpretations."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class InterpretationItem(_Strict):
    statement: str = Field(min_length=1, max_length=600)
    supporting_fact_ids: list[str] = Field(min_length=1)
    confidence: Literal["low", "medium", "high"]


class Scenario(_Strict):
    """A conditional view; never a prediction stated as fact."""

    condition: str = Field(min_length=1, max_length=300)  # "If price closes above ..."
    implication: str = Field(min_length=1, max_length=300)
    invalidation: str = Field(min_length=1, max_length=300)
    supporting_fact_ids: list[str] = Field(min_length=1)


class Interpretation(_Strict):
    summary: str = Field(min_length=1, max_length=800)
    interpretations: list[InterpretationItem] = Field(min_length=1, max_length=10)
    scenarios: list[Scenario] = Field(default_factory=list, max_length=4)
    uncertainties: list[str] = Field(min_length=1, max_length=10)
    missing_evidence: list[str] = Field(default_factory=list, max_length=10)


def interpretation_json_schema() -> dict:
    return Interpretation.model_json_schema()
