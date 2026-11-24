"""Collector output and its conversion to the unified report v1 `IntelligenceSection`.

A collector builds a `CollectorResult` from `CollectedSource`s and `CollectedFact`s.
The internal model is richer than report v1 (units, attributes, uncertainty, the
reason code of an unavailable section, cache provenance); `to_section()` maps it onto
`backend.workflows.report.IntelligenceSection` without loosening any of its rules:

- source ids are assigned deterministically (S1, S2, ... in first-cited order) after
  URL de-duplication; a source no fact cites is dropped;
- fact ids are `<prefix><n>` (P1, X1, N1, G1) in collection order;
- a fact without a source is impossible to construct (`CollectedFact` requires one);
- every numeric value carries its unit in the value key (`market_cap_usd`) and in the
  statement, because report v1 `IntelFact.values` is `dict[str, float]`;
- per-fact uncertainty and cache provenance become section limitations, because
  report v1 has no per-fact limitation field.
"""

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from backend.workflows.report import IntelFact, IntelligenceSection, SourceRef

SectionName = Literal["project_intelligence", "x_intelligence", "news_intelligence",
                      "geopolitical_intelligence"]
Status = Literal["available", "partial", "unavailable", "failed"]

FACT_PREFIX: dict[str, str] = {
    "project_intelligence": "P",
    "x_intelligence": "X",
    "news_intelligence": "N",
    "geopolitical_intelligence": "G",
}
MAX_FACTS = 50  # report v1 limits
MAX_SOURCES = 50
MAX_LIMITATIONS = 20
MAX_STATEMENT = 600
MAX_TITLE = 300
MAX_PUBLISHER = 100
MAX_LIMITATION = 300

_TRACKING_PREFIXES = ("utm_", "mc_")
_TRACKING_NAMES = frozenset({"fbclid", "gclid", "ref", "cmpid", "ocid"})


def canonical_url(url: str) -> str:
    """Lower-case scheme/host, no fragment, no tracking parameters, no trailing slash."""
    parts = urlsplit(url.strip())
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                       if not k.lower().startswith(_TRACKING_PREFIXES)
                       and k.lower() not in _TRACKING_NAMES])
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))


def clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@dataclass(frozen=True)
class CollectedSource:
    key: str  # internal, stable: canonical URL or "<provider>:<resource>"
    title: str
    retrieved_at: datetime
    url: str | None = None
    publisher: str | None = None
    published_at: datetime | None = None


@dataclass(frozen=True)
class NumericValue:
    value: float
    unit: str  # "USD", "coins", "count", "ratio", ...


@dataclass(frozen=True)
class CollectedFact:
    key: str  # internal, stable within a collector: e.g. "market_cap", "article:<url>"
    statement: str
    sources: tuple[CollectedSource, ...]
    observed_at: datetime | None = None
    values: dict[str, NumericValue] = field(default_factory=dict)
    attributes: dict[str, str] = field(default_factory=dict)  # e.g. theme, scope, direction
    kind: Literal["observation", "inference"] = "observation"
    uncertainty: str | None = None

    def __post_init__(self) -> None:
        if not self.sources:
            raise ValueError("a fact cites at least one source")
        if not self.statement.strip():
            raise ValueError("a fact has a statement")
        for name, number in self.values.items():
            if not math.isfinite(number.value):
                raise ValueError(f"value {name} is not finite")


@dataclass(frozen=True)
class CollectorResult:
    section: SectionName
    status: Status
    queried: bool
    collected_at: datetime | None
    facts: tuple[CollectedFact, ...] = ()
    limitations: tuple[str, ...] = ()
    reason: str | None = None  # machine-readable code for unavailable/failed/partial
    cached: bool = False

    def __post_init__(self) -> None:
        if self.status in ("available", "partial") and not self.facts:
            raise ValueError("a section with data has facts")
        if self.status in ("unavailable", "failed") and self.facts:
            raise ValueError("a section without data has no facts")

    def to_section(self) -> IntelligenceSection:
        """The report v1 section; raises if the result would break the v1 rules."""
        prefix = FACT_PREFIX[self.section]
        source_ids: dict[str, str] = {}  # dedup key -> S<n>
        sources: list[SourceRef] = []
        facts: list[IntelFact] = []
        for fact in self.facts[:MAX_FACTS]:
            cited: list[str] = []
            for source in fact.sources:
                dedup = canonical_url(source.url) if source.url else source.key
                if dedup not in source_ids:
                    if len(sources) >= MAX_SOURCES:
                        continue
                    source_ids[dedup] = f"S{len(sources) + 1}"
                    sources.append(SourceRef(
                        id=source_ids[dedup], title=clip(source.title, MAX_TITLE),
                        url=source.url,
                        publisher=clip(source.publisher, MAX_PUBLISHER) if source.publisher
                        else None,
                        published_at=source.published_at, retrieved_at=source.retrieved_at))
                if source_ids[dedup] not in cited:
                    cited.append(source_ids[dedup])
            if not cited:
                continue
            facts.append(IntelFact(
                id=f"{prefix}{len(facts) + 1}", statement=clip(fact.statement, MAX_STATEMENT),
                source_ids=cited, observed_at=fact.observed_at,
                values={name: float(v.value) for name, v in fact.values.items()}))
        limitations = list(dict.fromkeys(clip(text, MAX_LIMITATION) for text in self.limitations))
        status = self.status
        if status in ("available", "partial") and not facts:  # nothing citable survived
            status = "unavailable"
            limitations.append("No fact with a citable source was collected.")
        if status == "partial" and not limitations:
            limitations.append("Some requested data was not available.")
        return IntelligenceSection(
            status=status, queried=self.queried,
            facts=facts if status in ("available", "partial") else [],
            sources=sources if status in ("available", "partial") else [],
            limitations=limitations[:MAX_LIMITATIONS], collected_at=self.collected_at)


def unavailable(section: SectionName, reason: str, message: str, *,
                queried: bool = False, collected_at: datetime | None = None) -> CollectorResult:
    return CollectorResult(section=section, status="unavailable", queried=queried,
                           collected_at=collected_at, limitations=(message,), reason=reason)


def failed(section: SectionName, reason: str, message: str, *,
           collected_at: datetime | None = None) -> CollectorResult:
    return CollectorResult(section=section, status="failed", queried=True,
                           collected_at=collected_at, limitations=(message,), reason=reason)
