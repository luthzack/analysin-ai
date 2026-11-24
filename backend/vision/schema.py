"""Strict schema for what a vision provider may report about a chart screenshot.

Separate from `backend.ai.schema.Interpretation` and `EvidencePack`: this is
candidate metadata read off an image, not analysis.

Every extracted item carries a `confidence` in [0, 1]. Its value is null when
the screenshot does not show it clearly, and a null value must have confidence
0 (an unknown is never "confidently unknown"). Values are the text as displayed
(e.g. "BTC/USDT", "Binance", "4H"); turning them into exchange-native values is
the deterministic job of `backend.vision.normalize`, never the provider's.

Deliberately absent: indicator values, prices, volumes, support/resistance or
any other numeric technical claim. Unknown fields are rejected (`extra="forbid"`),
so a provider cannot add them. Indicator entries are names only; a decimal
number or a percent sign in a name is rejected as a value ("RSI 14" is a name,
"RSI 71.3" is not).
"""

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, field_validator, model_validator

EXTRACTION_SCHEMA_VERSION = 1

Confidence = Annotated[StrictFloat, Field(ge=0.0, le=1.0, allow_inf_nan=False)]

ExtractionStatus = Literal["chart_detected", "not_chart", "unreadable"]
ChartType = Literal["candlestick", "heikin_ashi", "bar", "line", "area", "other"]
FieldName = Literal["symbol", "exchange", "market_type", "timeframe", "chart_title",
                    "chart_type", "indicators"]
CANDIDATE_FIELDS = ("symbol", "exchange", "market_type", "timeframe", "chart_title",
                    "chart_type")

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NUMERIC_VALUE = re.compile(r"\d[\d,]*\.\d|%")  # 70.5, 1,234.5, 12%

Text = Annotated[str, Field(min_length=1, max_length=120)]
ShortText = Annotated[str, Field(min_length=1, max_length=40)]


def _no_control(value: str | None) -> str | None:
    if value is not None and _CONTROL.search(value):
        raise ValueError("must not contain control characters")
    return value


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class _Candidate(_Strict):
    confidence: Confidence

    @property
    def known(self) -> bool:
        raise NotImplementedError

    @model_validator(mode="after")
    def _unknown_has_zero_confidence(self):
        if not self.known and self.confidence != 0.0:
            raise ValueError("an unknown value (null) must have confidence 0")
        return self


class TextCandidate(_Candidate):
    value: Text | None

    @property
    def known(self) -> bool:
        return self.value is not None

    @field_validator("value")
    @classmethod
    def _clean(cls, value: str | None) -> str | None:
        return _no_control(value)


class SymbolCandidate(_Candidate):
    """`displayed`: the symbol as shown (e.g. "BINANCE:BTCUSDT", "BTC/USDT");
    `normalized`: the provider's reading as BASE/QUOTE (e.g. "BTC/USDT"), or null.
    Both are candidates; the exchange-native symbol comes from backend.vision.normalize."""

    displayed: ShortText | None
    normalized: ShortText | None = None

    @property
    def known(self) -> bool:
        return self.displayed is not None

    @field_validator("displayed", "normalized")
    @classmethod
    def _clean(cls, value: str | None) -> str | None:
        return _no_control(value)

    @model_validator(mode="after")
    def _normalized_needs_displayed(self):
        if self.displayed is None and self.normalized is not None:
            raise ValueError("normalized requires displayed")
        return self


class ChartTypeCandidate(_Candidate):
    value: ChartType | None

    @property
    def known(self) -> bool:
        return self.value is not None


class IndicatorName(_Strict):
    name: ShortText
    confidence: Confidence

    @field_validator("name")
    @classmethod
    def _name_only(cls, value: str) -> str:
        _no_control(value)
        if _NUMERIC_VALUE.search(value):
            raise ValueError("indicator names must not contain values (decimals or %)")
        return value


class VisionExtraction(_Strict):
    status: ExtractionStatus
    symbol: SymbolCandidate
    exchange: TextCandidate
    market_type: TextCandidate
    timeframe: TextCandidate
    chart_title: TextCandidate
    chart_type: ChartTypeCandidate
    indicators: list[IndicatorName] = Field(default_factory=list, max_length=20)
    uncertainties: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(
        default_factory=list, max_length=10)
    unreadable_fields: list[FieldName] = Field(default_factory=list, max_length=7)

    @field_validator("uncertainties")
    @classmethod
    def _clean_uncertainties(cls, values: list[str]) -> list[str]:
        for value in values:
            _no_control(value)
        return values

    @model_validator(mode="after")
    def _consistent(self) -> "VisionExtraction":
        if len(set(self.unreadable_fields)) != len(self.unreadable_fields):
            raise ValueError("unreadable_fields must not repeat a field")
        for name in self.unreadable_fields:
            filled = bool(self.indicators) if name == "indicators" else getattr(self, name).known
            if filled:
                raise ValueError(f"{name} is listed as unreadable but has a value")
        if self.status != "chart_detected":
            known = [name for name in CANDIDATE_FIELDS if getattr(self, name).known]
            if known or self.indicators:
                raise ValueError(f"status {self.status!r} must not report chart fields "
                                 f"({', '.join(known) or 'indicators'})")
        return self

    @classmethod
    def unknown(cls, status: ExtractionStatus, *, uncertainties: list[str] | None = None
                ) -> "VisionExtraction":
        """An extraction with every field unknown (e.g. not a chart, or manual entry)."""
        unknown = {"value": None, "confidence": 0.0}
        return cls.model_validate({
            "status": status, "symbol": {"displayed": None, "confidence": 0.0},
            "exchange": unknown, "market_type": unknown, "timeframe": unknown,
            "chart_title": unknown, "chart_type": unknown,
            "uncertainties": uncertainties or []})


def extraction_json_schema() -> dict:
    """JSON Schema of VisionExtraction, for the provider's structured output."""
    return VisionExtraction.model_json_schema()
