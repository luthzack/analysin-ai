"""Evidence pack v2: stored technical evidence + the four stored intelligence sections.

Built only from persisted workflow-run data (`build_multi_pack(job_result, sections)`):
the analysis job's stored result (F1, F2, ... exactly as the worker stored them) and the
run's stored intelligence sections (P*, X*, N*, G* exactly as the backend collected them).
Nothing comes from a robot request, nothing is recomputed, no number is added.

Per intelligence fact the pack keeps: the id, the statement (clipped for the prompt),
its numeric `values`, the cited sources (id, publisher, host), `observed_at`, its age
relative to the technical evidence time, whether it is time-relevant to the analysed
candles (within 72 h + one interval of `as_of`), and its kind:

| section | kind |
|---|---|
| project | `observation` (timed or numeric provider data), `profile` (see below) |
| X | `observation`, or `heuristic_inference` for statements the collector marked "Inferred" |
| news | `headline` (a headline exists; its content is not verified) |
| geopolitical | `headline_classification` (a rule-based reading of a headline) |

A `profile` fact is an undated project fact without numbers (identity, description,
tags/categories, consensus/platform, website): time-independent metadata, never market
evidence. It stays `time_relevant: false` (it has no time), but may be combined with the
candles (grounding rule 8); undated or old market figures may not.

Sections that are unavailable/failed contribute no facts, only gaps. A section reused
from the collector cache is flagged `cached` and adds a gap ("not real-time").

Bounds (token/cost control): at most `SECTION_LIMITS` facts per section, statements
clipped to 320 characters, and the prompt JSON capped at `MAX_PROMPT_CHARS` by dropping
the oldest facts of the largest section; every omission is stated as a gap. The amount
of evidence is never a measure of confidence (see grounding_multi).
"""

import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit

from backend.ai.evidence import EvidencePack, Fact
from backend.ai.service import stored_evidence
from backend.jobs.result import evidence_to_dict
from backend.market.intervals import INTERVALS
from backend.workflows.report import SECTION_NAMES, IntelligenceSection

PACK_VERSION = 2
SECTION_PREFIX = {"project_intelligence": "P", "x_intelligence": "X",
                  "news_intelligence": "N", "geopolitical_intelligence": "G"}
SECTION_LABEL = {"project_intelligence": "Project", "x_intelligence": "X / social",
                 "news_intelligence": "News", "geopolitical_intelligence": "Geopolitical / macro"}
SECTION_LIMITS = {"project_intelligence": 12, "x_intelligence": 6, "news_intelligence": 10,
                  "geopolitical_intelligence": 8}
MAX_STATEMENT_CHARS = 320
MAX_PROMPT_CHARS = 30_000
BASE_RELEVANCE = timedelta(hours=72)
CACHED_MARKER = "Cached result collected at"

Kind = Literal["observation", "profile", "heuristic_inference", "headline",
               "headline_classification"]


@dataclass(frozen=True)
class IntelEvidenceFact:
    id: str
    section: str
    statement: str
    values: dict[str, float]
    sources: tuple[str, ...]  # "S1 CoinDesk (www.coindesk.com)"
    observed_at: datetime | None
    age_hours: float | None  # technical as_of minus observed_at (negative: after as_of)
    time_relevant: bool
    kind: Kind


@dataclass(frozen=True)
class SectionEvidence:
    name: str
    status: str  # available / partial / unavailable / failed (as stored)
    queried: bool
    cached: bool
    collected_at: datetime | None
    facts: tuple[IntelEvidenceFact, ...] = ()
    limitations: tuple[str, ...] = ()
    omitted: int = 0

    @property
    def has_data(self) -> bool:
        return self.status in ("available", "partial") and bool(self.facts)


@dataclass(frozen=True)
class MultiEvidencePack:
    technical: EvidencePack
    sections: dict[str, SectionEvidence]
    relevance_window: timedelta
    gaps: tuple[str, ...] = field(default_factory=tuple)

    def intel_facts(self) -> dict[str, IntelEvidenceFact]:
        return {f.id: f for s in self.sections.values() for f in s.facts}

    def all_ids(self) -> set[str]:
        return self.technical.fact_ids() | set(self.intel_facts())

    def availability(self) -> dict[str, str]:
        out = {"technical_analysis": "available"}
        for name, section in self.sections.items():
            out[name] = section.status if section.has_data or section.status in (
                "unavailable", "failed") else "unavailable"
        return out

    def unavailable_count(self) -> int:
        return sum(1 for s in self.sections.values() if not s.has_data)

    def combined_pack(self) -> EvidencePack:
        """Technical pack + intelligence facts as `Fact`s, for the shared grounding checks."""
        extra = tuple(Fact(id=f.id, category=f.section, statement=f.statement,
                           source=f"intelligence:{f.section}", values=dict(f.values))
                      for f in self.intel_facts().values())
        return replace(self.technical, facts=self.technical.facts + extra)

    def to_dict(self) -> dict[str, Any]:
        """Canonical form (fingerprint and prompt)."""
        return {
            "pack_version": PACK_VERSION,
            "technical": evidence_to_dict(self.technical),
            "relevance_window_hours": self.relevance_window.total_seconds() / 3600,
            "sections": {name: {
                "status": s.status, "queried": s.queried, "cached": s.cached,
                "collected_at": s.collected_at.isoformat() if s.collected_at else None,
                "omitted_facts": s.omitted, "limitations": list(s.limitations),
                "facts": [{"id": f.id, "statement": f.statement, "values": f.values,
                           "kind": f.kind, "sources": list(f.sources),
                           "observed_at": f.observed_at.isoformat() if f.observed_at else None,
                           "age_hours_before_candles": f.age_hours,
                           "time_relevant_to_candles": f.time_relevant}
                          for f in s.facts]}
                for name, s in self.sections.items()},
            "gaps": list(self.gaps),
        }

    def to_prompt_dict(self) -> dict[str, Any]:
        data = self.to_dict()
        data["technical"] = self.technical.to_prompt_dict()
        return data


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _kind(section: str, statement: str, *, timed: bool = True, numeric: bool = True) -> Kind:
    if section == "project_intelligence" and not timed and not numeric:
        return "profile"  # static descriptive metadata; never market evidence
    if section == "x_intelligence":
        return "heuristic_inference" if statement.startswith("Inferred") else "observation"
    if section == "news_intelligence":
        return "headline"
    if section == "geopolitical_intelligence":
        return "headline_classification"
    return "observation"


def _section(name: str, section: IntelligenceSection, as_of: datetime,
             window: timedelta) -> tuple[SectionEvidence, list[str]]:
    label = SECTION_LABEL[name]
    prefix = SECTION_PREFIX[name]
    cached = any(CACHED_MARKER in lim for lim in section.limitations)
    gaps: list[str] = []
    has_data = section.status in ("available", "partial")
    if not has_data:
        reason = section.limitations[0] if section.limitations else "no reason recorded"
        gaps.append(f"{label}: {section.status} ({_clip(reason, 200)})")
        return SectionEvidence(name, section.status, section.queried, cached,
                               section.collected_at, (), tuple(section.limitations)), gaps
    sources = {s.id: s for s in section.sources}
    facts: list[IntelEvidenceFact] = []
    for fact in section.facts:
        if re.fullmatch(rf"{prefix}\d{{1,4}}", fact.id) is None or not set(fact.source_ids) <= set(
                sources):
            gaps.append(f"{label}: stored evidence has unexpected ids; the section is not used")
            return SectionEvidence(name, "unavailable", section.queried, cached,
                                   section.collected_at, (), tuple(section.limitations)), gaps
        refs = []
        for sid in fact.source_ids:
            src = sources[sid]
            host = urlsplit(src.url).hostname if src.url else None
            refs.append(_clip(f"{sid} {src.publisher or src.title}"
                              + (f" ({host})" if host else ""), 120))
        observed = fact.observed_at
        age = round((as_of - observed).total_seconds() / 3600, 1) if observed else None
        relevant = observed is not None and abs(as_of - observed) <= window
        facts.append(IntelEvidenceFact(
            id=fact.id, section=name, statement=_clip(fact.statement, MAX_STATEMENT_CHARS),
            values=dict(fact.values), sources=tuple(refs), observed_at=observed,
            age_hours=age, time_relevant=relevant,
            kind=_kind(name, fact.statement, timed=observed is not None,
                       numeric=bool(fact.values))))
    limit = SECTION_LIMITS[name]
    omitted = max(0, len(facts) - limit)
    if omitted:
        gaps.append(f"{label}: {omitted} facts omitted to bound the context")
    if cached:
        gaps.append(f"{label}: cached result, not real-time")
    if section.status == "partial":
        gaps.append(f"{label}: partial ({_clip(section.limitations[0], 200)})"
                    if section.limitations else f"{label}: partial")
    if any(not f.time_relevant and f.kind != "profile" for f in facts[:limit]):
        gaps.append(f"{label}: some facts are older than the analysed candles' window or "
                    "undated and are not time-relevant to them")
    return SectionEvidence(name, section.status, section.queried, cached,
                           section.collected_at, tuple(facts[:limit]),
                           tuple(section.limitations), omitted), gaps


def build_multi_pack(job_result: dict,
                     sections: dict[str, IntelligenceSection]) -> MultiEvidencePack:
    """The v2 pack of one run (raises InvalidStoredEvidenceError for a bad job result)."""
    technical = stored_evidence(job_result)
    window = BASE_RELEVANCE + INTERVALS.get(technical.interval, timedelta(0))
    built: dict[str, SectionEvidence] = {}
    gaps: list[str] = []
    for name in SECTION_NAMES:
        evidence, section_gaps = _section(name, sections[name], technical.as_of, window)
        built[name] = evidence
        gaps += section_gaps
    pack = MultiEvidencePack(technical, built, window, tuple(gaps))
    return _bounded(pack)


def _bounded(pack: MultiEvidencePack) -> MultiEvidencePack:
    """Drop the oldest facts of the largest section until the prompt fits (deterministic)."""
    while len(json.dumps(pack.to_prompt_dict(), default=str)) > MAX_PROMPT_CHARS:
        name = max((n for n in pack.sections if pack.sections[n].facts),
                   key=lambda n: (len(pack.sections[n].facts), n), default=None)
        if name is None:
            break
        section = pack.sections[name]
        ordered = sorted(section.facts, key=lambda f: (f.observed_at is not None,
                                                       f.observed_at or datetime.min))
        drop = ordered[0]
        kept = tuple(f for f in section.facts if f.id != drop.id)
        sections = {**pack.sections, name: replace(section, facts=kept,
                                                   omitted=section.omitted + 1)}
        gaps = tuple(g for g in pack.gaps if not g.startswith(
            f"{SECTION_LABEL[name]}: ") or "omitted" not in g)
        gaps += (f"{SECTION_LABEL[name]}: {sections[name].omitted} facts omitted to bound "
                 "the context",)
        pack = replace(pack, sections=sections, gaps=gaps)
    return pack
