"""Run 7e0faddb (BINANCE SPOT HYPEUSDT 1d) regression tests: prompt v4 and the two grounding
codes the DeepSeek fallback answer was rejected with (geopolitical_direction in the
geopolitical assessment, sentiment_without_x_evidence in invalidation_conditions[0]).

The stored record keeps codes only, not the answer text, so the answers below are
reconstructions of each violation class. One root cause is a validator false positive:
the sentiment word list contains "hype", so naming the analysed asset HYPE was read as a
sentiment claim. Only the analysed asset's exact upper-case ticker is exempt; every
sentiment word, lower-case "hype" and the geopolitical-direction rule stay enforced.
Offline: a fake provider replays the answers; nothing is sent.
"""

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from backend.ai.diagnostics import diagnose
from backend.ai.grounding_multi import asset_ticker, multi_grounding_issues
from backend.ai.multi_evidence import build_multi_pack
from backend.ai.multi_interpreter import (
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    MultiInterpretationCache,
    run_multi_interpretation,
)
from backend.ai.schema_multi import MultiSourceInterpretation
from backend.jobs.result import evidence_to_dict
from backend.workflows.report import IntelligenceSection

from test_grounding_recovery import answer, sections, technical

NOW = datetime(2026, 11, 24, 13, 5, tzinfo=UTC)
CONDITION = "A daily close of HYPE below 59313.42 (F1)."


def hype_pack(symbol="HYPEUSDT"):
    built = sections()
    for name in ("project_intelligence", "news_intelligence"):
        built[name] = IntelligenceSection(status="unavailable", limitations=[
            "The base asset HYPE has no verified project mapping."])
    return build_multi_pack({"result_schema_version": 1, "evidence": evidence_to_dict(
        replace(technical(), symbol=symbol, interval="1d", candle_count=61))}, built)


def hype_answer(**overrides) -> dict:
    base = answer(**{
        "project_assessment.availability": "unavailable",
        "project_assessment.summary": "Project data is unavailable; no request was made.",
        "project_assessment.supporting_fact_ids": [],
        "news_assessment.availability": "unavailable",
        "news_assessment.summary": "News data is unavailable; no request was made.",
        "news_assessment.supporting_fact_ids": [],
        "confidence": "low",
        "confidence_basis": "Project, news and X data are unavailable for this asset."})
    for path, value in overrides.items():
        head, _, field = path.partition(".")
        base[head] = {**base[head], field: value} if field else value
    return base


def codes(pack, data) -> set[tuple[str, str | None]]:
    found = multi_grounding_issues(MultiSourceInterpretation.model_validate(data), pack)
    return {(d["code"], d["field"]) for d in diagnose(found)}


def test_baseline_hype_answer_is_grounded():
    assert codes(hype_pack(), hype_answer()) == set()


# --- sentiment_without_x_evidence -----------------------------------------------------------

def test_naming_the_analysed_asset_hype_is_not_a_sentiment_claim():
    data = hype_answer(invalidation_conditions=[CONDITION])
    assert codes(hype_pack(), data) == set()


@pytest.mark.parametrize("text", [
    "Fading hype around the token would invalidate this view (F1).",  # the word, not ticker
    "Hype around HYPE fades (F1).",
    "HYPE sentiment turns negative (F1).",
    "Fear returns to the market (F1).",
    "Crowd optimism about HYPE fades (F1).",
])
def test_sentiment_without_x_is_still_rejected(text):
    found = codes(hype_pack(), hype_answer(invalidation_conditions=[text]))
    assert ("sentiment_without_x_evidence", "invalidation_conditions[0]") in found


def test_exemption_is_only_for_the_analysed_asset():
    pack = hype_pack(symbol="BTCUSDT")
    found = codes(pack, hype_answer(invalidation_conditions=[CONDITION]))
    assert ("sentiment_without_x_evidence", "invalidation_conditions[0]") in found


@pytest.mark.parametrize("symbol, ticker", [
    ("HYPEUSDT", "HYPE"), ("HYPE/USDT", "HYPE"), ("BTC-USDC", "BTC"), ("ETHBTC", "ETH"),
    ("SOLFDUSD", "SOL"), ("USDT", None), ("", None), ("bad symbol!", None)])
def test_asset_ticker(symbol, ticker):
    assert asset_ticker(symbol) == ticker


# --- geopolitical_direction ----------------------------------------------------------------

@pytest.mark.parametrize("summary", [
    "Licensing headlines (G1) could weigh on HYPE.",
    "A crypto licensing headline (G1) is a headwind for the asset.",
    "Regulation news (G1) suggests downside risk for HYPEUSDT.",
    "The exploit headline (G2) may be negative for crypto prices.",
])
def test_geopolitical_direction_is_still_rejected(summary):
    data = hype_answer(**{"geopolitical_macro_assessment.summary": summary,
                          "geopolitical_macro_assessment.supporting_fact_ids": ["G1", "G2"]})
    found = codes(hype_pack(), data)
    assert ("geopolitical_direction", "geopolitical_macro_assessment") in found


def test_event_only_geopolitical_summary_passes():
    data = hype_answer(**{
        "geopolitical_macro_assessment.summary":
            "Headlines report crypto licensing rules (G1) and a token exploit (G2); they "
            "carry no direction for this market.",
        "geopolitical_macro_assessment.supporting_fact_ids": ["G1", "G2"]})
    assert codes(hype_pack(), data) == set()


# --- reproduction of the stored rejection, and v4 -------------------------------------------

class Replay:
    name, model = "deepseek", "deepseek-flash"

    def __init__(self, data):
        self.raw, self.calls = json.dumps(data), 0

    def complete_json(self, system, user, schema):
        self.calls += 1
        return self.raw


def interpret(data):
    provider = Replay(data)
    outcome = run_multi_interpretation(hype_pack(), analysis_job_id="335649e3", settings=None,
                                       now=lambda: NOW, provider_factory=lambda s: provider,
                                       cache=MultiInterpretationCache())
    assert provider.calls == 1
    return outcome


def test_stored_rejection_codes_are_reproduced():
    outcome = interpret(hype_answer(**{
        "geopolitical_macro_assessment.summary": "Licensing headlines (G1) could weigh on HYPE.",
        "invalidation_conditions": ["Fading hype around the token (F1)."]}))
    assert (outcome.status, outcome.code) == ("failed", "interpretation_output_rejected")
    assert list(outcome.diagnostics) == [
        {"code": "geopolitical_direction", "field": "geopolitical_macro_assessment"},
        {"code": "sentiment_without_x_evidence", "field": "invalidation_conditions[0]"}]


def test_compliant_v4_answer_is_available():
    outcome = interpret(hype_answer(invalidation_conditions=[CONDITION]))
    assert outcome.status == "available"
    assert outcome.result["provenance"]["prompt_version"] == "multi-source-interpretation-v4"


def test_prompt_v4_states_the_rules():
    assert PROMPT_VERSION == "multi-source-interpretation-v4"
    for required in [
        "geopolitical_macro_assessment only lists which events the headlines report",
        "not even a hedged one",
        "when X is unavailable, say social\n  data is unavailable and use none of these words "
        "anywhere in the answer",
        "invalidation_conditions, confidence_basis, uncertainties",
        "Each invalidation_conditions entry is one observable condition on the candles' price",
        "Never base an invalidation condition on news, geopolitical events, social sentiment",
        "crowd, hype",
    ]:
        assert required in SYSTEM_PROMPT, required
    # the earlier rules are kept
    assert "Geopolitical facts carry no direction" in SYSTEM_PROMPT
    assert "Length limits (from the schema" in SYSTEM_PROMPT
