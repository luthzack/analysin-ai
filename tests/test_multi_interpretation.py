"""Phase 2C: evidence pack v2, multi-source schema, grounding and interpreter (offline).

The provider is a fake LLMProvider (no Gemini request); intelligence sections come from
the Phase 2A collectors over mocked upstreams, or are built by hand.
"""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import SecretStr

from backend.ai.evidence import EvidencePack, Fact
from backend.ai.gemini_text import InterpretationProviderError, InterpretationUnavailableError
from backend.ai.grounding_multi import max_confidence, multi_grounding_issues
from backend.ai.multi_evidence import (
    CACHED_MARKER,
    MAX_PROMPT_CHARS,
    SECTION_LIMITS,
    build_multi_pack,
)
from backend.ai.multi_interpreter import (
    multi_schema_sha256,
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    MultiInterpretationCache,
    build_user_message,
    interpret_multi,
    multi_evidence_sha256,
    run_multi_interpretation,
)
from backend.ai.schema_multi import INTERPRETATION_SCHEMA, MultiSourceInterpretation
from backend.intelligence.config import IntelligenceConfig
from backend.intelligence.http import HostGate
from backend.intelligence.service import IntelligenceService
from backend.jobs.result import evidence_to_dict
from backend.workflows.report import SECTION_NAMES, IntelligenceSection, IntelFact, SourceRef

from test_intelligence_collectors import CG_KEY, NOW, Upstreams, x_routes

AS_OF = NOW - timedelta(hours=1)
T_NOW = NOW


def technical_pack(trend="DOWNTREND") -> EvidencePack:
    return EvidencePack(
        symbol="BTCUSDT", exchange="BINANCE", market_type="SPOT", interval="1h", as_of=AS_OF,
        candle_count=300,
        facts=(Fact("F1", "price", "Last close is 61643.1.", "candles", {"close": 61643.1}),
               Fact("F2", "trend", f"Trend classified as {trend}: slow EMA falling.",
                    "classify_trend", {"ema_fast": 61900.5, "ema_slow": 62400.2,
                                       "slow_slope_pct": -0.77}),
               Fact("F3", "momentum", "RSI(14) is 43.87.", "rsi(14)", {"rsi": 43.87}),
               Fact("F4", "volume", "Last volume is 1.3x the 20-bar average.",
                    "volume / sma(volume, 20)", {"volume_ratio": 1.3})),
        known_gaps=("No order book, funding rate, or open interest data.",),
        parameters={"rsi_period": 14, "ema_fast": 20, "ema_slow": 50})


def job_result(trend="DOWNTREND") -> dict:
    return {"result_schema_version": 1, "evidence": evidence_to_dict(technical_pack(trend))}


def collected(config=None, upstreams=None) -> dict[str, IntelligenceSection]:
    cfg = config or IntelligenceConfig(enabled=True, coingecko_api_key=SecretStr(CG_KEY))
    svc = IntelligenceService(cfg, transport=httpx.MockTransport(upstreams or Upstreams()),
                              sleep=lambda s: None, now=lambda: NOW, gate=HostGate())
    return svc.collect("BINANCE", "SPOT", "BTCUSDT").sections()


def all_four() -> dict[str, IntelligenceSection]:
    up = Upstreams()
    up.routes.update(x_routes())
    return collected(IntelligenceConfig(enabled=True, coingecko_api_key=SecretStr(CG_KEY),
                                        x_bearer_token=SecretStr("x-dummy"),
                                        x_access_verified=True), up)


def unavailable_sections() -> dict[str, IntelligenceSection]:
    return {n: IntelligenceSection(status="unavailable", limitations=["Not collected."])
            for n in SECTION_NAMES}


def fact_with(pack, section, value_key=None, contains=None):
    for f in pack.sections[section].facts:
        if (value_key is None or value_key in f.values) and (
                contains is None or contains in f.statement):
            return f
    raise AssertionError(f"no fact in {section}")


def answer(pack, **overrides) -> dict:
    """A grounded answer for the default mocked pack (X unavailable)."""
    caps = [f for f in pack.sections["project_intelligence"].facts if "market_cap_usd" in f.values]
    cap_ids = [caps[0].id] if caps else []
    news_ids = [f.id for f in pack.sections["news_intelligence"].facts[:1]]
    geo = [f.id for f in pack.sections["geopolitical_intelligence"].facts[:2]]
    sections = pack.availability()

    def assessment(section, summary, ids):
        has = pack.sections[section].has_data
        status = ("partial" if sections[section] == "partial" or pack.sections[section].cached
                  else "available") if has else "unavailable"
        return {"availability": status, "summary": summary if has else
                f"{section.split('_')[0].title()} data is unavailable; nothing is assumed.",
                "supporting_fact_ids": ids if has else []}

    base = {
        "technical_assessment": {"availability": "available",
                                 "summary": "Trend classified as DOWNTREND with RSI at 43.87.",
                                 "supporting_fact_ids": ["F2", "F3"]},
        "project_assessment": assessment(
            "project_intelligence",
            "CoinGecko reports a market capitalization of 1,834,567,890,123 USD.", cap_ids),
        "social_assessment": assessment("x_intelligence", "Social data is listed.",
                                        [f.id for f in pack.sections["x_intelligence"].facts[:1]]),
        "news_assessment": assessment(
            "news_intelligence", f"Headlines name Bitcoin ({', '.join(news_ids)}); they are "
                                 "headlines only and their content is not verified.", news_ids),
        "geopolitical_macro_assessment": assessment(
            "geopolitical_intelligence", "Macro headlines were classified with direction "
                                         "unclear.", geo),
        "cross_source_synthesis": [{
            "statement": "The technical downtrend and the macro headlines are listed side by "
                         "side; no link between them is established.",
            "supporting_fact_ids": ["F2", *geo[:1]], "confidence": "low"}] if geo else [],
        "neutral_scenario": {"condition": "If RSI stays near 43.87",
                             "implication": "the technical picture would stay mixed",
                             "invalidation": "a trend classification other than DOWNTREND",
                             "supporting_fact_ids": ["F3"]},
        "invalidation_conditions": ["A trend classification other than DOWNTREND."],
        "confidence": max_confidence(pack) if max_confidence(pack) != "high" else "medium",
        "confidence_basis": "Social data is unavailable and news is headline-only.",
        "uncertainties": ["Headlines were not read in full."],
    }
    base.update(overrides)
    return base


def issues_of(pack, data) -> list[str]:
    return multi_grounding_issues(MultiSourceInterpretation.model_validate(data), pack)


class FakeProvider:
    name, model = "gemini", "gemini-test"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def complete_json(self, system, user, schema):
        self.calls.append(user)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


@pytest.fixture
def pack():
    return build_multi_pack(job_result(), collected())


# ------------------------------------------------------------------ evidence pack v2

def test_pack_comes_from_stored_data_and_keeps_ids_sources_and_times(pack):
    assert pack.technical.fact_ids() == {"F1", "F2", "F3", "F4"}
    intel = pack.intel_facts()
    assert {i[0] for i in intel} == {"P", "N", "G"}  # X unavailable by default
    for fact in intel.values():
        assert fact.sources and all(s.startswith("S") for s in fact.sources)
    news = pack.sections["news_intelligence"].facts[0]
    assert news.kind == "headline" and news.observed_at is not None
    assert news.time_relevant is True and news.age_hours is not None
    assert all(f.kind == "headline_classification"
               for f in pack.sections["geopolitical_intelligence"].facts)
    project = pack.sections["project_intelligence"].facts
    assert project[0].kind == "profile" and project[0].observed_at is None  # identity
    assert all(f.kind == "observation" and f.observed_at is not None for f in project if f.values)
    assert any(g.startswith("X / social: unavailable") for g in pack.gaps)
    assert pack.availability()["x_intelligence"] == "unavailable"


def test_x_observation_and_inference_are_separated():
    pack = build_multi_pack(job_result(), all_four())
    kinds = {f.statement.split(":")[0]: f.kind for f in pack.sections["x_intelligence"].facts}
    assert kinds["Inferred (keyword heuristic)"] == "heuristic_inference"
    assert kinds["Observed"] == "observation"


def test_pack_is_deterministic_and_bounded():
    sections = collected()
    a, b = build_multi_pack(job_result(), sections), build_multi_pack(job_result(), sections)
    assert multi_evidence_sha256(a) == multi_evidence_sha256(b)
    assert all(len(s.facts) <= SECTION_LIMITS[n] for n, s in a.sections.items())
    assert len(json.dumps(a.to_prompt_dict(), default=str)) <= MAX_PROMPT_CHARS
    assert multi_evidence_sha256(build_multi_pack(job_result("UPTREND"), sections)) != \
        multi_evidence_sha256(a)


def test_oversized_sections_are_trimmed_with_a_gap(monkeypatch):
    from backend.ai import multi_evidence
    monkeypatch.setattr(multi_evidence, "MAX_PROMPT_CHARS", 9000)
    pack = build_multi_pack(job_result(), collected())
    assert len(json.dumps(pack.to_prompt_dict(), default=str)) <= 9000
    assert any("omitted to bound the context" in g for g in pack.gaps)


def test_cached_and_stale_sections_are_labelled():
    sections = collected()
    news = sections["news_intelligence"]
    sections["news_intelligence"] = news.model_copy(update={"limitations": [
        *news.limitations, f"{CACHED_MARKER} 2026-11-22T11:00:00+00:00 (60 min before this "
                           "report); not real-time."]})
    old = sections["geopolitical_intelligence"]
    old_fact = old.facts[0].model_copy(update={"observed_at": NOW - timedelta(days=10)})
    sections["geopolitical_intelligence"] = old.model_copy(
        update={"facts": [old_fact, *old.facts[1:]]})
    pack = build_multi_pack(job_result(), sections)
    assert pack.sections["news_intelligence"].cached is True
    assert any("News: cached result, not real-time" == g for g in pack.gaps)
    stale = pack.sections["geopolitical_intelligence"].facts[0]
    assert stale.time_relevant is False and stale.age_hours == pytest.approx(239.0)


def test_bad_stored_ids_drop_the_section_not_the_pack():
    sections = collected()
    project = sections["project_intelligence"]
    sections["project_intelligence"] = project.model_copy(update={"facts": [
        project.facts[0].model_copy(update={"id": "Q1"}), *project.facts[1:]]})
    pack = build_multi_pack(job_result(), sections)
    assert pack.sections["project_intelligence"].facts == ()
    assert any("unexpected ids" in g for g in pack.gaps)


def test_robot_supplied_evidence_has_no_entry_point():
    import inspect
    params = inspect.signature(build_multi_pack).parameters
    assert list(params) == ["job_result", "sections"]  # stored job result + stored sections


# ------------------------------------------------------------------ grounding: accepted

def test_grounded_answer_passes(pack):
    assert issues_of(pack, answer(pack)) == []


def test_technical_only_answer_passes():
    pack = build_multi_pack(job_result(), unavailable_sections())
    data = answer(pack, cross_source_synthesis=[], confidence="low",
                  confidence_basis="Only technical facts exist; every intelligence section is "
                                   "unavailable.")
    assert max_confidence(pack) == "low"
    assert issues_of(pack, data) == []


def test_all_four_sections_and_hedged_x_indicator_pass():
    pack = build_multi_pack(job_result(), all_four())
    sentiment = fact_with(pack, "x_intelligence", "positive_term_share")
    data = answer(pack, social_assessment={
        "availability": "available",
        "summary": "The X keyword indicator is a heuristic: a share of posts uses positive "
                   "terms; this is not measured sentiment.",
        "supporting_fact_ids": [sentiment.id]}, confidence="medium")
    assert issues_of(pack, data) == []


def test_mixed_positive_and_negative_evidence_with_low_confidence_passes(pack):
    data = answer(pack, cross_source_synthesis=[{
        "statement": "Technical facts show a downtrend while some headlines name Bitcoin "
                     "positively; the sources disagree and are listed without a link.",
        "supporting_fact_ids": ["F2", pack.sections["news_intelligence"].facts[0].id],
        "confidence": "low"}], confidence="low",
        confidence_basis="Sources disagree; headlines are not verified.")
    assert issues_of(pack, data) == []


def test_partial_interpretation_without_scenarios_or_synthesis_passes(pack):
    data = answer(pack, cross_source_synthesis=[], neutral_scenario=None,
                  invalidation_conditions=[])
    assert issues_of(pack, data) == []


# ------------------------------------------------------------------ grounding: rejected

def _with(data, path, value):
    head, _, tail = path.partition(".")
    if tail:
        data[head] = _with(dict(data[head]), tail, value)
    else:
        data[head] = value
    return data


@pytest.mark.parametrize("label,mutate,expected", [
    ("invented id", lambda p, d: _with(d, "technical_assessment.supporting_fact_ids",
                                       ["F2", "F99"]), "unknown fact id 'F99'"),
    ("inline invented id", lambda p, d: _with(d, "news_assessment.summary",
                                              "Headline N77 says so."), "unknown fact id 'N77'"),
    ("unsupported number", lambda p, d: _with(
        d, "project_assessment.summary", "CoinGecko reports a market capitalization of "
                                         "2,000,000,000,000 USD."), "is not supported"),
    ("causal news", lambda p, d: _with(
        d, "news_assessment.summary", "Bitcoin fell because of the ETF headlines."),
     "cause of a market move"),
    ("news drove price", lambda p, d: _with(d, "cross_source_synthesis", [{
        "statement": "The headlines drove the downtrend.", "confidence": "low",
        "supporting_fact_ids": ["F2", p.sections["news_intelligence"].facts[0].id]}]),
     "cause of a market move"),
    ("geopolitical direction", lambda p, d: _with(
        d, "geopolitical_macro_assessment.summary", "The sanctions headlines are bearish for "
                                                    "Bitcoin."), "market direction"),
    ("geopolitical rally", lambda p, d: _with(
        d, "geopolitical_macro_assessment.summary", "Macro news makes a rally likely."),
     "market direction"),
    ("geo in bearish scenario", lambda p, d: _with(d, "bearish_scenario", {
        "condition": "If sanctions widen", "implication": "risk appetite could fall",
        "invalidation": "a ceasefire", "supporting_fact_ids":
        [p.sections["geopolitical_intelligence"].facts[0].id]}), "carry no direction"),
    ("bot claim", lambda p, d: _with(d, "uncertainties", ["Bots may be inflating headlines."]),
     "bots or manipulation"),
    ("sentiment without X", lambda p, d: _with(
        d, "news_assessment.summary", "Market sentiment is positive."), "social sentiment"),
    ("tokenomics", lambda p, d: _with(
        d, "project_assessment.summary", "CoinGecko reports a market capitalization of "
                                         "1,834,567,890,123 USD and strong tokenomics."),
     "never collected"),
    ("fundamentals without P", lambda p, d: _with(d, "cross_source_synthesis", [{
        "statement": "Market capitalization looks large.", "confidence": "low",
        "supporting_fact_ids": ["F1"]}]), "without citing project evidence"),
    ("contradicts technical", lambda p, d: _with(
        d, "technical_assessment.summary", "The market is in an uptrend."),
     "classifies the trend as DOWNTREND"),
    ("too confident", lambda p, d: _with(d, "confidence", "high"), "too high"),
    ("count basis", lambda p, d: _with(d, "confidence_basis", "Many sources agree."),
     "amount of evidence"),
    ("synthesis above overall", lambda p, d: _with(d, "cross_source_synthesis", [{
        "statement": "Technical facts are listed.", "confidence": "high",
        "supporting_fact_ids": ["F1"]}]), "exceeds the overall confidence"),
    ("availability mismatch", lambda p, d: _with(d, "social_assessment", {
        "availability": "available", "summary": "Social data is listed.",
        "supporting_fact_ids": []}), "does not match the stored evidence"),
    ("unavailable cites", lambda p, d: _with(d, "social_assessment", {
        "availability": "unavailable", "summary": "Social data is unavailable.",
        "supporting_fact_ids": ["F1"]}), "has no evidence but cites"),
    ("unavailable assessed", lambda p, d: _with(d, "social_assessment", {
        "availability": "unavailable", "summary": "Social chatter looks calm.",
        "supporting_fact_ids": []}), "must say it is unavailable"),
    ("cross-family citation", lambda p, d: _with(
        d, "technical_assessment.supporting_fact_ids",
        ["F2", p.sections["news_intelligence"].facts[0].id]), "another source family"),
    ("trading instruction", lambda p, d: _with(d, "invalidation_conditions",
                                               ["Traders should buy now."]),
     "trading instruction"),
    ("certainty", lambda p, d: _with(d, "neutral_scenario", {
        "condition": "If RSI stays near 43.87", "implication": "price will definitely recover",
        "invalidation": "never", "supporting_fact_ids": ["F3"]}), "as certain"),
    ("foreign date", lambda p, d: _with(
        d, "news_assessment.summary", "Headlines from 2025-01-01 name Bitcoin."),
     "not a time of the cited evidence"),
])
def test_grounding_rejects(pack, label, mutate, expected):
    data = mutate(pack, answer(pack))
    found = issues_of(pack, data)
    assert any(expected in i for i in found), (label, found)


def test_x_sentiment_stated_as_objective_is_rejected():
    pack = build_multi_pack(job_result(), all_four())
    sentiment = fact_with(pack, "x_intelligence", "positive_term_share")
    for summary in ("Sentiment is clearly positive.",
                    "The keyword indicator confirms optimism among traders."):
        data = answer(pack, social_assessment={"availability": "available",
                                               "summary": summary,
                                               "supporting_fact_ids": [sentiment.id]})
        assert any("measured sentiment" in i for i in issues_of(pack, data)), summary


def test_fundamentals_are_rejected_when_coingecko_is_unavailable():
    pack = build_multi_pack(job_result(), collected(IntelligenceConfig(enabled=True)))
    assert not pack.sections["project_intelligence"].has_data  # no CoinGecko key
    data = answer(pack, cross_source_synthesis=[{
        "statement": "Bitcoin's market capitalization supports the technical view.",
        "supporting_fact_ids": ["F2"], "confidence": "low"}])
    assert any("project intelligence is unavailable" in i for i in issues_of(pack, data))


def test_mixing_stale_intelligence_with_candles_is_rejected():
    sections = collected()
    geo = sections["geopolitical_intelligence"]
    stale = geo.facts[0].model_copy(update={"observed_at": NOW - timedelta(days=10)})
    sections["geopolitical_intelligence"] = geo.model_copy(update={"facts": [stale,
                                                                             *geo.facts[1:]]})
    pack = build_multi_pack(job_result(), sections)
    data = answer(pack, cross_source_synthesis=[{
        "statement": "The downtrend and the monetary-policy headline are listed together.",
        "supporting_fact_ids": ["F2", stale.id], "confidence": "low"}])
    assert any("not time-relevant" in i for i in issues_of(pack, data))


def test_no_geopolitical_events_must_be_reported_unavailable():
    sections = collected()
    sections["geopolitical_intelligence"] = IntelligenceSection(
        status="unavailable", queried=True, collected_at=NOW,
        limitations=["No headline met the macro/geopolitical rules."])
    pack = build_multi_pack(job_result(), sections)
    good = answer(pack, cross_source_synthesis=[])
    assert issues_of(pack, good) == []
    assert good["geopolitical_macro_assessment"]["availability"] == "unavailable"


def test_gdelt_429_partial_news_is_partial():
    up = Upstreams()
    up.routes[("api.gdeltproject.org", "/api/v2/doc/doc")] = lambda r: httpx.Response(429)
    pack = build_multi_pack(job_result(), collected(upstreams=up))
    assert pack.sections["news_intelligence"].status == "partial"
    data = answer(pack)
    assert data["news_assessment"]["availability"] == "partial"
    assert issues_of(pack, data) == []
    wrong = answer(pack, news_assessment={**data["news_assessment"], "availability": "available"})
    assert any("does not match" in i for i in issues_of(pack, wrong))


# ------------------------------------------------------------------ interpreter and outcomes

def test_interpreter_sends_only_the_pack_and_validates(pack):
    provider = FakeProvider([answer(pack)])
    interp, attempts = interpret_multi(pack, provider)
    assert attempts == 1 and interp.confidence in ("low", "medium")
    message = provider.calls[0]
    assert "<evidence_pack>" in message and "Highest allowed confidence" in message
    assert "BTCUSDT" in message and CG_KEY not in message
    assert "tokenomics" in SYSTEM_PROMPT.lower()


def test_outcome_available_carries_server_fields(pack):
    provider = FakeProvider([answer(pack)])
    outcome = run_multi_interpretation(pack, analysis_job_id="job-1", settings=None,
                                       now=lambda: NOW, provider_factory=lambda s: provider,
                                       cache=MultiInterpretationCache())
    assert outcome.status == "available" and outcome.code is None
    result = outcome.result
    assert result["interpretation_schema"] == "multi_source_v1"
    assert result["analysis_job_id"] == "job-1"
    assert set(result["evidence_references"]) <= pack.all_ids()
    assert result["data_availability_summary"]["sections"]["x_intelligence"]["has_data"] is False
    assert result["provenance"]["prompt_version"] == PROMPT_VERSION
    assert result["provenance"]["evidence_sha256"] == multi_evidence_sha256(pack)
    assert result["generated_at"] == NOW.isoformat()


def test_outcome_rejected_answer_is_failed_without_text(pack):
    bad = answer(pack, confidence="high")
    outcome = run_multi_interpretation(pack, analysis_job_id="j", settings=None, now=lambda: NOW,
                                       provider_factory=lambda s: FakeProvider([bad]),
                                       cache=MultiInterpretationCache())
    assert (outcome.status, outcome.code, outcome.result) == (
        "failed", "interpretation_output_rejected", None)
    assert outcome.issues >= 1 and "evidence checks" in outcome.message


@pytest.mark.parametrize("error,code", [
    (InterpretationProviderError("interpretation_quota_exhausted", "quota"),
     "interpretation_quota_exhausted"),
    (InterpretationProviderError("interpretation_rate_limited", "429"),
     "interpretation_rate_limited"),
    (InterpretationProviderError("interpretation_timeout", "slow"), "interpretation_timeout"),
    (RuntimeError("secret leaked sk-123"), "interpretation_error"),
])
def test_outcome_provider_failures_are_safe(pack, error, code):
    outcome = run_multi_interpretation(pack, analysis_job_id="j", settings=None, now=lambda: NOW,
                                       provider_factory=lambda s: FakeProvider([error]),
                                       cache=MultiInterpretationCache())
    assert (outcome.status, outcome.code) == ("failed", code)
    assert "sk-123" not in (outcome.message or "")


def test_outcome_unavailable_sends_nothing(pack):
    def disabled(settings):
        raise InterpretationUnavailableError("off")
    outcome = run_multi_interpretation(pack, analysis_job_id="j", settings=None, now=lambda: NOW,
                                       provider_factory=disabled,
                                       cache=MultiInterpretationCache())
    assert (outcome.status, outcome.code) == ("unavailable", "interpretation_provider_unavailable")

    class Paid(FakeProvider):
        name = "openai"
    paid = Paid([answer(pack)])
    outcome = run_multi_interpretation(pack, analysis_job_id="j", settings=None, now=lambda: NOW,
                                       provider_factory=lambda s: paid,
                                       cache=MultiInterpretationCache())
    assert outcome.status == "unavailable" and paid.calls == []


def test_same_fingerprint_is_not_sent_twice(pack):
    provider, cache = FakeProvider([answer(pack)]), MultiInterpretationCache()
    for _ in range(3):
        run_multi_interpretation(pack, analysis_job_id="j", settings=None, now=lambda: NOW,
                                 provider_factory=lambda s: provider, cache=cache)
    assert len(provider.calls) == 1


def test_build_user_message_feedback_is_bounded(pack):
    text = build_user_message(pack, [f"issue {i}" for i in range(50)])
    assert "issue 19" in text and "issue 20" not in text


def test_source_refs_never_include_full_urls(pack):
    for fact in pack.intel_facts().values():
        assert all("http" not in s for s in fact.sources)


def test_report_types_unchanged():
    IntelFact(id="P1", statement="s", source_ids=["S1"])
    SourceRef(id="S1", title="t", retrieved_at=datetime.now(UTC))


# ------------------------------------------------------------------ G7 / G20 regression

def _geo_summary(pack, text):
    data = answer(pack)
    data["geopolitical_macro_assessment"] = {
        **data["geopolitical_macro_assessment"], "summary": text}
    return issues_of(pack, data)


def test_pack_has_no_g7_or_g20_fact(pack):
    ids = {f.id for f in pack.sections["geopolitical_intelligence"].facts}
    assert "G1" in ids and not ids & {"G7", "G20"}


@pytest.mark.parametrize("text", [
    "G7 finance ministers are named in a macro headline (G1); direction unclear.",
    "A headline (G1) mentions the G20 summit; direction unclear.",
    "Headlines mention the G7 and G20 meetings (G1, G2); direction unclear.",
])
def test_country_group_names_are_not_fact_ids(pack, text):
    found = _geo_summary(pack, text)
    assert not any("unknown fact id" in i for i in found), found
    assert found == []


@pytest.mark.parametrize("text,bad", [
    ("Macro headlines were classified with direction unclear (G7).", "G7"),
    ("Macro headlines were classified with direction unclear (G1, G20).", "G20"),
    ("Fact G7 is classified with direction unclear.", "G7"),
    ("See G1 and G7: direction unclear.", "G7"),
])
def test_country_group_ids_in_citation_form_must_exist(pack, text, bad):
    assert f"names unknown fact id '{bad}'" in " ".join(_geo_summary(pack, text))


def test_g7_in_supporting_ids_is_still_unknown(pack):
    data = answer(pack)
    data["geopolitical_macro_assessment"] = {
        **data["geopolitical_macro_assessment"], "supporting_fact_ids": ["G1", "G7"]}
    assert "Cites unknown fact id 'G7'" in issues_of(pack, data)


def test_valid_g1_citation_passes(pack):
    assert _geo_summary(pack, "Macro headlines (G1) were classified with direction "
                              "unclear.") == []


@pytest.mark.parametrize("text,bad", [
    ("Macro headline G9 was classified with direction unclear.", "G9"),
    ("Macro headline G77 was classified with direction unclear.", "G77"),
    ("Headline N99 and G1 were classified with direction unclear.", "N99"),
])
def test_invented_inline_ids_are_rejected(pack, text, bad):
    assert f"names unknown fact id '{bad}'" in " ".join(_geo_summary(pack, text))


# ------------------------------------------------------------------ T11.7 live false positives

LIVE_BASIS = ("Confidence is low due to the complete absence of project, social, news, and "
              "geopolitical intelligence sections.")
LIVE_UNCERTAINTY = "Absence of fundamental, news, social, and geopolitical data."


@pytest.fixture
def tech_only():
    return build_multi_pack(job_result(), unavailable_sections())


def _tech_only_answer(pack, **overrides):
    return answer(pack, **{"cross_source_synthesis": [], "confidence": "low",
                           "confidence_basis": "Only technical facts exist.", **overrides})


def test_live_gemini_sentences_are_accepted(tech_only):
    data = _tech_only_answer(tech_only, confidence_basis=LIVE_BASIS,
                             uncertainties=[LIVE_UNCERTAINTY, "Lack of order book, funding "
                                            "rate, and open interest metrics."])
    assert issues_of(tech_only, data) == []


@pytest.mark.parametrize("text", [
    "Bitcoin fell because of ETF headlines.",
    "The news drove the downtrend.",
    "The geopolitical event caused a BTC rally.",
    "BTC dropped in response to the Fed announcement.",
    "Sanctions news triggered the sell-off.",
    "The price weakness is due to regulatory headlines.",
    "Bitcoin rose on the back of the war news.",
    "The downtrend is due to the absence of positive news.",   # absence does not excuse it
])
@pytest.mark.parametrize("field", ["confidence_basis", "uncertainties", "invalidation"])
def test_unsupported_market_causation_stays_rejected(tech_only, text, field):
    if field == "confidence_basis":
        data = _tech_only_answer(tech_only, confidence_basis=text)
    elif field == "uncertainties":
        data = _tech_only_answer(tech_only, uncertainties=[text])
    else:
        data = _tech_only_answer(tech_only, invalidation_conditions=[text])
    assert any("cause of a market move" in i for i in issues_of(tech_only, data)), text


def test_causation_with_cited_news_stays_rejected(pack):
    news = pack.sections["news_intelligence"].facts[0].id
    data = answer(pack, cross_source_synthesis=[{
        "statement": "Prices fell due to the headlines.", "confidence": "low",
        "supporting_fact_ids": ["F2", news]}])
    assert any("cause of a market move" in i for i in issues_of(pack, data))


@pytest.mark.parametrize("text", [
    "Bitcoin fundamentals are strong.",
    "Adoption is growing quickly.",
    "The market capitalization is large and supply is limited.",
    "Valuation looks stretched relative to TVL.",
])
def test_invented_fundamentals_stay_rejected_without_project_evidence(tech_only, text):
    data = _tech_only_answer(tech_only, uncertainties=[text])
    assert any("project intelligence is unavailable" in i for i in issues_of(tech_only, data))


def test_absence_wording_does_not_admit_numbers_or_ids(tech_only):
    data = _tech_only_answer(tech_only, uncertainties=[
        "Absence of fundamental data; market capitalization of 1,834,567,890,123 USD (P1)."])
    found = issues_of(tech_only, data)
    assert any("is not supported" in i for i in found)
    assert any("unknown fact id 'P1'" in i for i in found)


def test_schema_and_ceiling_unchanged(tech_only):
    assert INTERPRETATION_SCHEMA == "multi_source_v1"
    assert multi_schema_sha256().startswith("328a35a561ff8b4a")  # hash sent live in T11.7
    assert max_confidence(tech_only) == "low"
    data = _tech_only_answer(tech_only, confidence="medium", confidence_basis=LIVE_BASIS)
    assert any("too high" in i for i in issues_of(tech_only, data))
