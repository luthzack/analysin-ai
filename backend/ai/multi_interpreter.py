"""Multi-source interpretation: one provider request over a MultiEvidencePack, validated.

Uses the existing `LLMProvider` protocol and the provider chosen by
`backend.ai.providers.interpretation_provider` (Gemini by default, same quota guard as
vision; DeepSeek only when explicitly selected and enabled). The answer must parse as
`MultiSourceInterpretation` and pass `multi_grounding_issues()`; nothing is repaired.

Failover (MA-18, `AI_INTERPRETATION_FAILOVER_ENABLED`, off by default): when the primary
provider fails with a code in `providers.FAILOVER_CODES` (rate limit, quota, local daily
cap, timeout, upstream/network), the other provider is asked once, through its own guard.
At most one request per provider and two in total; no retry, no loop, never the same
provider twice. A schema or grounding rejection, an invalid evidence pack, an
unconfigured primary, refused credentials, a rejected request and an unusable or blocked
answer never fail over. `InterpretationOutcome.routing` records what happened (provider
names, models, safe codes and counts only).
`stored_interpretation()` is what a workflow run keeps: the validated model output plus
backend-computed evidence references, availability summary and provenance.
"""

import hashlib
import json
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal

from pydantic import ValidationError as PydanticValidationError

from backend.ai.diagnostics import Diagnostic, diagnose
from backend.ai.gemini_text import InterpretationProviderError, InterpretationUnavailableError
from backend.ai.grounding_multi import max_confidence, multi_grounding_issues
from backend.ai.interpreter import InterpretationError, LLMProvider
from backend.ai.multi_evidence import SECTION_LABEL, MultiEvidencePack
from backend.ai.providers import (
    FAILOVER_CODES,
    failover_enabled,
    failover_provider,
    interpretation_provider,
)
from backend.ai.schema_multi import (
    ASSESSMENT_SECTIONS,
    INTERPRETATION_SCHEMA,
    MultiSourceInterpretation,
    multi_interpretation_json_schema,
    schema_limits,
)
from backend.vision.provider import PAID_PROVIDER_NAMES

logger = logging.getLogger(__name__)

# v2 (Phase 2L.6): states the validator's number, time, headline-wording and
# unavailable-section rules explicitly (v1 invited copying numbers from headline text).
# v3 (MA-17): states the schema's length limits, read from the schema itself (MA-16's
# live answer was rejected at project_assessment.summary before grounding ran).
# v4 (P0, run 7e0faddb): states that the geopolitical assessment describes events only,
# that sentiment words are not used without a cited X indicator (anywhere, including
# invalidation conditions), and that invalidation conditions are observable price or
# indicator conditions from F facts.
PROMPT_VERSION = "multi-source-interpretation-v4"


def _length_rules() -> str:
    """The prompt's length section, built from schema_limits() so it cannot drift."""
    lim = schema_limits()

    def chars(key: str) -> str:
        low, high = lim[key]
        return f"{low}-{high}"
    return (
        "Length limits (from the schema; an answer outside any limit is rejected whole):\n"
        f"- each assessment summary: {chars('assessment_summary')} characters, two or three\n"
        "  sentences. Cite facts by id instead of restating every fact; a section with many\n"
        "  facts still gets one short summary.\n"
        f"- cross_source_synthesis statement: {chars('synthesis_statement')} characters; "
        f"at most {lim['synthesis_items'][1]} items.\n"
        f"- scenario condition, implication and invalidation: "
        f"{chars('scenario_condition')} characters each.\n"
        f"- confidence_basis: {chars('confidence_basis')} characters.\n"
        f"- supporting_fact_ids: at most {lim['assessment_fact_ids'][1]} per assessment, "
        f"{chars('synthesis_fact_ids')} per synthesis item, "
        f"{chars('scenario_fact_ids')} per scenario.\n"
        f"- invalidation_conditions: at most {lim['invalidation_conditions'][1]}; "
        f"uncertainties: {chars('uncertainties')} items.\n"
        "- Text fields are never empty or whitespace only. No keys beyond the schema.\n")


SYSTEM_PROMPT = """\
You interpret stored evidence about one crypto market for a research dashboard.

The evidence pack has technical facts (F1, F2, ...) computed by code from candles, and
intelligence facts collected by the backend: project (P*), X/social (X*), news (N*),
geopolitical/macro (G*), plus gaps. Facts are correct as given. Use no other data.

Answer as JSON matching the schema:
- one assessment per source family. Its availability must equal the pack: a section
  with no facts is "unavailable"; its summary says plainly that the data is unavailable
  (e.g. "X data is unavailable; no request was made."), cites nothing, states no
  numbers and assumes nothing. A partial or cached section is "partial". An available
  or partial assessment cites at least one fact of its own family (technical: F only).
- cross_source_synthesis: only where facts from different families are relevant to each
  other; cite every fact used; combine technical facts only with intelligence facts
  marked time_relevant_to_candles.
- bullish/bearish/neutral scenarios are optional conditional views ("if ..., then ...;
  invalidated by ..."). Leave them out when the evidence does not support them. Bullish
  and bearish scenarios never cite G facts.
- confidence: at most the highest allowed confidence stated with the pack.
  confidence_basis: lower confidence for missing sections (name them), conflicts and
  headline-only evidence. The number of facts or sources is not a reason for confidence.

Numbers and times:
- A number is allowed only when it equals a value in the "values" of a fact cited by the
  same item (its supporting_fact_ids or an id named in its text). Copy it exactly; do not
  round, abbreviate or convert units.
- News (N*) and geopolitical (G*) facts have empty "values": prices, amounts and
  percentages inside their headline text are unverified claims. Never repeat them; refer
  to the headline by topic and fact id, e.g. "a headline about a liquidation wave (N1)".
- Never state counts of sections, facts, sources or omitted facts, and never state ages
  or elapsed hours (age_hours_before_candles, "h before collection"). Name the missing or
  partial section instead, e.g. "X data is unavailable".
- Dates and times only as the candles' time or the observed_at of a cited fact, written
  to the minute as in the fact text (YYYY-MM-DD HH:MM UTC), without seconds.

Wording rules:
- News and geopolitical facts are headlines: never say they caused or explain a price
  move ("because of", "due to", "drove", "triggered", "led to", "in response to", ...).
- Geopolitical facts carry no direction. A text citing a G fact uses no directional
  words: bullish, bearish, risk-on, risk-off, upside, downside, headwind, tailwind,
  supportive, positive or negative for, weighs on, rally, sell-off, pressure on prices,
  higher or lower prices, prices will rise or fall.
- geopolitical_macro_assessment only lists which events the headlines report, by topic
  and fact id (e.g. "Headlines report a central bank rate decision (G1) and new
  sanctions (G2)."). It draws no conclusion about this market, its price or its risk,
  not even a hedged one ("could weigh on", "may support"). Say that the headlines carry
  no direction for this market.
- Social sentiment only from a cited X keyword-indicator fact, worded as a keyword
  heuristic ("the keyword indicator suggests ..."), never as measured, clear or confirmed
  sentiment. Do not repeat sentiment words from headlines (fear, greed, panic, euphoria,
  optimism, pessimism, mood, sentiment, crowd, hype); when X is unavailable, say social
  data is unavailable and use none of these words anywhere in the answer (assessments,
  synthesis, scenarios, invalidation_conditions, confidence_basis, uncertainties).
- Refer to the market by its pair symbol as given in the facts (e.g. HYPEUSDT) or as
  "the asset"; do not describe it with the words above.
- Never claim bots, fake accounts or manipulation, even when a headline uses those words.
- Project fundamentals only from cited P facts. Tokenomics, investors, team, roadmap
  and revenue are not in the evidence.
- No buy or sell instructions; never present a forecast as certain.

Invalidation conditions:
- Each invalidation_conditions entry is one observable condition on the candles' price or
  a technical indicator, written with the F fact id it refers to, e.g. "A daily close
  below the lowest close stated in F4 (F4)" or "RSI moving out of the range stated in
  F3 (F3)". A number only when it equals a value of that F fact, copied exactly.
- Never base an invalidation condition on news, geopolitical events, social sentiment,
  project data or data that is unavailable, and use no directional words from the list
  above (upside, downside, bullish, bearish, rally, sell-off, ...).

""" + _length_rules()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False,
                      ensure_ascii=False, default=str)


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def multi_evidence_sha256(pack: MultiEvidencePack) -> str:
    return _sha256(pack.to_dict())


def multi_schema_sha256() -> str:
    return _sha256(multi_interpretation_json_schema())


def build_user_message(pack: MultiEvidencePack, feedback: list[str] | None = None) -> str:
    evidence = json.dumps(pack.to_prompt_dict(), indent=1, sort_keys=True, default=str)
    message = (f"<evidence_pack>\n{evidence}\n</evidence_pack>\n"
               f"Highest allowed confidence for this pack: {max_confidence(pack)}.")
    if feedback:
        message += "\n\nYour previous answer was rejected:\n" + "\n".join(
            f"- {p}" for p in feedback[:20]) + "\nReturn a corrected answer."
    return message


def interpret_multi(pack: MultiEvidencePack, provider: LLMProvider, *,
                    max_attempts: int = 1) -> tuple[MultiSourceInterpretation, int]:
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    schema = multi_interpretation_json_schema()
    feedback: list[str] | None = None
    for attempt in range(1, max_attempts + 1):
        raw = provider.complete_json(SYSTEM_PROMPT, build_user_message(pack, feedback), schema)
        try:
            interp = MultiSourceInterpretation.model_validate_json(raw)
            issues = multi_grounding_issues(interp, pack)
        except PydanticValidationError as exc:
            interp, issues = None, [
                f"Schema error at {'.'.join(map(str, e['loc'])) or '<root>'} [{e['type']}]: "
                f"{e['msg']}"
                for e in exc.errors()[:10]]
        if interp is not None and not issues:
            return interp, attempt
        logger.warning("Multi-source interpretation attempt %d rejected (%d issue(s))",
                       attempt, len(issues), extra={"provider": provider.name})
        feedback = issues
    raise InterpretationError(f"No valid interpretation after {max_attempts} attempt(s)",
                              feedback or [])


def cited_ids(interp: MultiSourceInterpretation) -> list[str]:
    ids: list[str] = []
    for name in ASSESSMENT_SECTIONS:
        ids += getattr(interp, name).supporting_fact_ids
    for item in interp.cross_source_synthesis:
        ids += item.supporting_fact_ids
    for direction in ("bullish", "bearish", "neutral"):
        scenario = getattr(interp, f"{direction}_scenario")
        if scenario is not None:
            ids += scenario.supporting_fact_ids
    return sorted(dict.fromkeys(ids), key=lambda i: (i[0], int(i[1:])))


def availability_summary(pack: MultiEvidencePack) -> dict[str, Any]:
    sections = {"technical_analysis": {"status": "available",
                                       "facts_used": len(pack.technical.facts)}}
    for name, s in pack.sections.items():
        sections[name] = {"label": SECTION_LABEL[name], "status": s.status,
                          "has_data": s.has_data, "cached": s.cached,
                          "facts_used": len(s.facts), "facts_omitted": s.omitted}
    return {"sections": sections, "gaps": list(pack.gaps),
            "max_confidence_allowed": max_confidence(pack)}


def stored_interpretation(interp: MultiSourceInterpretation, pack: MultiEvidencePack, *,
                          analysis_job_id: str, provider: str, model: str,
                          generated_at: datetime) -> dict[str, Any]:
    return {
        "interpretation_schema": INTERPRETATION_SCHEMA,
        "analysis_job_id": analysis_job_id,
        "interpretation": interp.model_dump(mode="json"),
        "evidence_references": cited_ids(interp),
        "data_availability_summary": availability_summary(pack),
        "provenance": {"provider": provider, "model": model, "prompt_version": PROMPT_VERSION,
                       "evidence_sha256": multi_evidence_sha256(pack),
                       "schema_sha256": multi_schema_sha256()},
        "generated_at": generated_at.isoformat(),
    }


# --- outcome of one workflow interpretation (used by backend/workflows/ai_interpretation.py)

SAFE_MESSAGES = {
    "interpretation_provider_unavailable": "AI interpretation is not enabled or not configured; "
                                           "no request was sent.",
    "interpretation_paid_provider_refused": "Paid AI providers are not allowed; no request was "
                                            "sent.",
    "interpretation_request_limit_reached": "The local daily AI request limit is reached.",
    "interpretation_quota_exhausted": "The AI provider quota is exhausted.",
    "interpretation_rate_limited": "The AI provider rate limit was reached.",
    "interpretation_timeout": "The AI provider did not answer in time.",
    "interpretation_upstream_unavailable": "The AI provider could not be reached.",
    "interpretation_provider_auth_failed": "The AI provider refused the credentials.",
    "interpretation_model_not_found": "The configured AI model was not found.",
    "interpretation_request_rejected": "The AI provider rejected the request.",
    "interpretation_output_blocked": "The AI provider blocked the answer.",
    "interpretation_output_invalid": "The AI provider returned no usable answer.",
    "interpretation_output_rejected": "The AI answer failed the evidence checks and is not "
                                      "shown.",
    "invalid_stored_evidence": "The stored evidence could not be read; no request was sent.",
    "interpretation_error": "The AI interpretation failed unexpectedly.",
}


@dataclass(frozen=True)
class InterpretationOutcome:
    status: Literal["available", "unavailable", "failed"]
    code: str | None = None
    provider: str | None = None
    model: str | None = None
    result: dict[str, Any] | None = None
    issues: int = 0
    # Stable codes + schema field paths of a rejected answer (backend.ai.diagnostics);
    # never the validator's sentences or the model's text.
    diagnostics: tuple[Diagnostic, ...] = ()
    # Provider routing (MA-18), only when failover is enabled: see `_routing()`.
    routing: dict[str, Any] | None = None

    @property
    def message(self) -> str | None:
        return SAFE_MESSAGES.get(self.code or "", SAFE_MESSAGES["interpretation_error"]) \
            if self.code else None


class MultiInterpretationCache:
    """Process-local reuse by evidence fingerprint + provider + model + prompt + schema."""

    def __init__(self, max_entries: int = 64):
        self._items: OrderedDict[tuple, InterpretationOutcome] = OrderedDict()
        self._lock = threading.Lock()
        self._max = max_entries

    def get(self, key: tuple) -> InterpretationOutcome | None:
        with self._lock:
            return self._items.get(key)

    def put(self, key: tuple, value: InterpretationOutcome) -> None:
        with self._lock:
            self._items[key] = value
            while len(self._items) > self._max:
                self._items.popitem(last=False)


_CACHE = MultiInterpretationCache()

ProviderFactory = Callable[[Any], LLMProvider]
FailoverFactory = Callable[[Any, str], LLMProvider | None]


def _cache_key(pack: MultiEvidencePack, provider: LLMProvider) -> tuple:
    return (multi_evidence_sha256(pack), provider.name, provider.model, PROMPT_VERSION,
            multi_schema_sha256())


def _paid(provider: LLMProvider) -> bool:
    return provider.name.casefold() in PAID_PROVIDER_NAMES


def _ask(pack: MultiEvidencePack, provider: LLMProvider, *, analysis_job_id: str,
         now: Callable[[], datetime]) -> tuple[InterpretationOutcome, bool]:
    """Exactly one provider request -> (outcome, whether a request was sent)."""
    try:
        interp, _ = interpret_multi(pack, provider, max_attempts=1)
    except InterpretationProviderError as exc:
        code = exc.code if exc.code in SAFE_MESSAGES else "interpretation_upstream_unavailable"
        return (InterpretationOutcome("failed", code, provider.name, provider.model),
                getattr(exc, "request_sent", True))
    except InterpretationError as exc:
        return (InterpretationOutcome("failed", "interpretation_output_rejected", provider.name,
                                      provider.model, issues=len(exc.issues),
                                      diagnostics=tuple(diagnose(exc.issues))), True)
    except Exception as exc:  # isolation: never breaks the report
        logger.warning("multi-source interpretation failed: %s", type(exc).__name__)
        return InterpretationOutcome("failed", "interpretation_error", provider.name,
                                     provider.model), True
    return InterpretationOutcome(
        "available", None, provider.name, provider.model,
        stored_interpretation(interp, pack, analysis_job_id=analysis_job_id,
                              provider=provider.name, model=provider.model,
                              generated_at=now())), True


def _attempt(outcome: InterpretationOutcome, sent: bool, cached: bool = False) -> dict:
    return {"provider": outcome.provider, "model": outcome.model, "outcome": outcome.status,
            "code": outcome.code, "request_sent": sent, "cached": cached}


def _routing(primary: str, attempts: list[dict], final: InterpretationOutcome, *,
             reason: str | None, skipped: str | None) -> dict[str, Any]:
    return {"primary_provider": primary,
            "final_provider": final.provider if final.status == "available" else None,
            "fallback_reason": reason, "fallback_skipped": skipped,
            "requests_sent": sum(1 for a in attempts if a["request_sent"]),
            "attempts": attempts}


def run_multi_interpretation(pack: MultiEvidencePack, *, analysis_job_id: str, settings: Any,
                             now: Callable[[], datetime],
                             provider_factory: ProviderFactory = interpretation_provider,
                             cache: MultiInterpretationCache | None = None,
                             failover_factory: FailoverFactory = failover_provider,
                             ) -> InterpretationOutcome:
    """At most one request per provider, two in total; every failure becomes a safe
    outcome (never raises). See the module docstring for when the alternate is asked."""
    cache = cache if cache is not None else _CACHE
    try:
        primary = provider_factory(settings)
    except InterpretationUnavailableError:
        return InterpretationOutcome("unavailable", "interpretation_provider_unavailable")
    if _paid(primary):
        return InterpretationOutcome("unavailable", "interpretation_paid_provider_refused")
    with_failover = failover_enabled(settings)
    hit = cache.get(_cache_key(pack, primary))
    if hit is not None:
        if not with_failover:
            return hit
        return replace(hit, routing=_routing(primary.name, [_attempt(hit, False, True)], hit,
                                             reason=None, skipped=None))
    outcome, sent = _ask(pack, primary, analysis_job_id=analysis_job_id, now=now)
    if outcome.status == "available":
        cache.put(_cache_key(pack, primary), outcome)
    if not with_failover:
        return outcome
    attempts = [_attempt(outcome, sent)]
    if outcome.status == "available":
        return replace(outcome, routing=_routing(primary.name, attempts, outcome,
                                                 reason=None, skipped=None))
    if outcome.code not in FAILOVER_CODES:
        return replace(outcome, routing=_routing(primary.name, attempts, outcome,
                                                 reason=None, skipped="not_eligible"))
    reason, final = outcome.code, outcome
    try:
        secondary = failover_factory(settings, primary.name)
    except InterpretationUnavailableError:
        secondary, skipped = None, "secondary_unavailable"
    else:
        skipped = "no_alternate" if secondary is None else None
    if secondary is not None and secondary.name == primary.name:
        secondary, skipped = None, "same_provider"  # never the same provider twice
    if secondary is not None and _paid(secondary):
        secondary, skipped = None, "secondary_paid_refused"
    if secondary is not None:
        hit = cache.get(_cache_key(pack, secondary))
        if hit is not None:
            second, sent, cached = hit, False, True
        else:
            second, sent = _ask(pack, secondary, analysis_job_id=analysis_job_id, now=now)
            cached = False
            if second.status == "available":
                cache.put(_cache_key(pack, secondary), second)
        attempts.append(_attempt(second, sent, cached))
        if second.status == "available" or sent:
            final = second  # the last provider actually asked decides the outcome
        logger.info("AI interpretation failover", extra={
            "primary_provider": primary.name, "fallback_reason": reason,
            "secondary_provider": secondary.name, "secondary_outcome": second.status,
            "secondary_code": second.code})
    return replace(final, routing=_routing(primary.name, attempts, final, reason=reason,
                                           skipped=skipped))
