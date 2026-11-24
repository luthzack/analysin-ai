"""Phase 2F.7: temporal grounding of project profile facts, and G7/G8 as real fact ids.

Hand-built packs (offline): technical facts as of AS_OF (1h candles), a CoinPaprika-like
project section with undated profile facts and timed/undated/old market figures, news
fresh and stale, and a geopolitical section long enough to contain G7 and G8.
"""

from datetime import timedelta

import pytest

from backend.ai.diagnostics import diagnose
from backend.ai.grounding_multi import max_confidence, multi_grounding_issues
from backend.ai.multi_evidence import build_multi_pack
from backend.ai.schema_multi import MultiSourceInterpretation
from backend.workflows.report import IntelFact, IntelligenceSection, SourceRef
from test_multi_interpretation import AS_OF, job_result

OLD = AS_OF - timedelta(days=10)
FRESH = AS_OF + timedelta(minutes=50)  # CoinPaprika values seen after the last close


def src(i: int, publisher: str, url: str) -> SourceRef:
    return SourceRef(id=f"S{i}", title=f"{publisher} item {i}", url=url, publisher=publisher,
                     published_at=None, retrieved_at=FRESH)


def section(facts, sources, status="available") -> IntelligenceSection:
    return IntelligenceSection(status=status, queried=True, collected_at=FRESH, facts=facts,
                               sources=sources, limitations=["Limited."])


def project() -> IntelligenceSection:
    s1 = src(1, "CoinPaprika", "https://coinpaprika.com/coin/btc-bitcoin/")
    s2 = src(2, "CoinPaprika", "https://api.coinpaprika.com/v1/tickers/btc-bitcoin")
    facts = [
        IntelFact(id="P1", statement="CoinPaprika identifies the asset as Bitcoin (id btc-bitcoin, "
                                     "symbol BTC), matching the verified identity for BTCUSDT.",
                  source_ids=["S1"]),
        IntelFact(id="P2", statement="CoinPaprika lists the hashing algorithm SHA256 and the "
                                     "consensus type Proof of Work.", source_ids=["S1"]),
        IntelFact(id="P3", statement="Market capitalization reported by CoinPaprika: "
                                     "1,189,089,608,541 USD.", source_ids=["S2"],
                  values={"market_cap_usd": 1189089608541.0}, observed_at=FRESH),
        IntelFact(id="P4", statement="Total supply reported by CoinPaprika: 20,115,619 BTC "
                                     "(retrieved; no valid update time).", source_ids=["S2"],
                  values={"total_supply_btc": 20115619.0}),  # undated market figure
        IntelFact(id="P5", statement="24-hour trading volume reported by CoinPaprika: "
                                     "30,000,000,000 USD.", source_ids=["S2"],
                  values={"volume_24h_usd": 30000000000.0}, observed_at=OLD),  # stale figure
    ]
    return section(facts, [s1, s2], status="partial")


def news() -> IntelligenceSection:
    s1 = src(1, "CoinDesk", "https://www.coindesk.com/a")
    s2 = src(2, "CoinDesk", "https://www.coindesk.com/b")
    return section([
        IntelFact(id="N1", statement='Headline: "Bitcoin slips below $59,000" (CoinDesk).',
                  source_ids=["S1"], observed_at=AS_OF - timedelta(hours=3)),
        IntelFact(id="N2", statement='Headline: "Bitcoin ETF inflows resume" (CoinDesk).',
                  source_ids=["S2"], observed_at=OLD),
    ], [s1, s2])


def geopolitical() -> IntelligenceSection:
    sources = [src(i, "Reuters", f"https://www.reuters.com/g{i}") for i in range(1, 9)]
    facts = [IntelFact(id=f"G{i}",
                       statement=f"[Monetary policy · United States] Direction: unclear "
                                 f"(not inferred from a headline). Headline {i}.",
                       source_ids=[f"S{i}"], observed_at=AS_OF - timedelta(hours=4 + i))
             for i in range(1, 9)]
    return section(facts, sources)


def unavailable() -> IntelligenceSection:
    return IntelligenceSection(status="unavailable", limitations=["Not collected."])


@pytest.fixture
def pack():
    return build_multi_pack(job_result(), {
        "project_intelligence": project(), "x_intelligence": unavailable(),
        "news_intelligence": news(), "geopolitical_intelligence": geopolitical()})


def answer(**overrides) -> dict:
    base = {
        "technical_assessment": {"availability": "available",
                                 "summary": "Trend classified as DOWNTREND with RSI at 43.87.",
                                 "supporting_fact_ids": ["F2", "F3"]},
        "project_assessment": {"availability": "partial",
                               "summary": "CoinPaprika identifies the asset as Bitcoin.",
                               "supporting_fact_ids": ["P1"]},
        "social_assessment": {"availability": "unavailable",
                              "summary": "Social data is unavailable; nothing is assumed.",
                              "supporting_fact_ids": []},
        "news_assessment": {"availability": "available",
                            "summary": "Headlines mention Bitcoin (N1); their content is not "
                                       "verified.", "supporting_fact_ids": ["N1"]},
        "geopolitical_macro_assessment": {"availability": "available",
                                          "summary": "Macro headlines were classified with "
                                                     "direction unclear.",
                                          "supporting_fact_ids": ["G1"]},
        "cross_source_synthesis": [],
        "invalidation_conditions": ["A trend classification other than DOWNTREND."],
        "confidence": "low",
        "confidence_basis": "Social data is unavailable and news is headline-only.",
        "uncertainties": ["Headlines were not read in full."],
    }
    base.update(overrides)
    return base


def issues(pack, data) -> list[str]:
    return multi_grounding_issues(MultiSourceInterpretation.model_validate(data), pack)


def synthesis(statement, ids):
    return {"cross_source_synthesis": [{"statement": statement, "supporting_fact_ids": ids,
                                        "confidence": "low"}]}


# ------------------------------------------------------------------ pack semantics

def test_pack_kinds_and_relevance(pack):
    p = {f.id: f for f in pack.sections["project_intelligence"].facts}
    assert (p["P1"].kind, p["P1"].time_relevant) == ("profile", False)
    assert (p["P2"].kind, p["P2"].time_relevant) == ("profile", False)
    assert (p["P3"].kind, p["P3"].time_relevant) == ("observation", True)
    assert (p["P4"].kind, p["P4"].time_relevant) == ("observation", False)  # undated figure
    assert (p["P5"].kind, p["P5"].time_relevant) == ("observation", False)  # 10 days old
    n = {f.id: f for f in pack.sections["news_intelligence"].facts}
    assert n["N1"].time_relevant and not n["N2"].time_relevant
    assert "G7" in pack.intel_facts() and "G8" in pack.intel_facts()
    assert max_confidence(pack) == "medium"
    assert pack.to_prompt_dict()  # profile facts are serialised like any other


def test_baseline_answer_passes(pack):
    assert issues(pack, answer()) == []


# ------------------------------------------------------------------ temporal rule 8

def test_static_identity_may_be_combined_with_candles(pack):
    data = answer(**synthesis("The verified Bitcoin identity and the DOWNTREND classification "
                              "are listed together; no link is claimed.", ["P1", "P2", "F2"]))
    assert issues(pack, data) == []


def test_timed_market_figure_may_be_combined_with_candles(pack):
    data = answer(**synthesis("Market capitalization of 1,189,089,608,541 USD is listed next "
                              "to the DOWNTREND classification.", ["P3", "F2"]))
    assert issues(pack, data) == []


@pytest.mark.parametrize("fid,text", [
    ("P4", "Total supply of 20,115,619 BTC is listed next to the DOWNTREND classification."),
    ("P5", "Trading volume of 30,000,000,000 USD is listed next to the DOWNTREND "
           "classification."),
])
def test_undated_or_stale_market_figures_stay_excluded(pack, fid, text):
    found = issues(pack, answer(**synthesis(text, [fid, "F2"])))
    assert any("not time-relevant to the analysed candles" in i and fid in i for i in found)
    assert {"code": "stale_intelligence_combined", "field": "cross_source_synthesis[0]"} \
        in diagnose(found)


def test_stale_news_cannot_be_presented_with_current_candles(pack):
    found = issues(pack, answer(**synthesis("ETF inflow headlines are listed next to the "
                                            "DOWNTREND classification.", ["N2", "F2"])))
    assert any("not time-relevant" in i and "N2" in i for i in found)


def test_profile_exemption_does_not_extend_to_scenarios_with_stale_figures(pack):
    data = answer(neutral_scenario={
        "condition": "If RSI stays near 43.87", "implication": "the picture stays mixed",
        "invalidation": "a trend classification other than DOWNTREND",
        "supporting_fact_ids": ["F3", "P1", "P5"]})
    found = issues(pack, data)
    assert any("P5" in i and "not time-relevant" in i for i in found)
    assert not any("P1" in i and "not time-relevant" in i for i in found)


def test_unsupported_numeric_fundamentals_are_rejected(pack):
    for text in ("CoinPaprika identifies Bitcoin; market capitalization is 2,000,000,000,000 "
                 "USD.", "Circulating supply is 19,950,000 BTC."):
        data = answer(project_assessment={"availability": "partial", "summary": text,
                                          "supporting_fact_ids": ["P1"]})
        assert any("is not supported" in i for i in issues(pack, data)), text


def test_profile_fact_does_not_support_numbers(pack):
    data = answer(**synthesis("Bitcoin's maximum supply is 21,000,000 BTC while the trend is "
                              "DOWNTREND.", ["P1", "F2"]))
    assert any("is not supported" in i for i in issues(pack, data))


# ------------------------------------------------------------------ G7 / G8 as real ids

def test_explicit_g7_g8_citations_resolve(pack):
    data = answer(geopolitical_macro_assessment={
        "availability": "available",
        "summary": "Macro headlines (G7, G8) were classified with direction unclear.",
        "supporting_fact_ids": ["G7", "G8"]})
    assert issues(pack, data) == []


def test_bracketed_inline_g7_is_a_known_citation(pack):
    data = answer(geopolitical_macro_assessment={
        "availability": "available",
        "summary": "A macro headline (G7) was classified with direction unclear.",
        "supporting_fact_ids": ["G1"]})
    assert issues(pack, data) == []


def test_country_group_names_do_not_cite_g7_g8(pack):
    data = answer(geopolitical_macro_assessment={
        "availability": "available",
        "summary": "G7 and G8 statements are named in macro headlines (G1); direction unclear.",
        "supporting_fact_ids": ["G1"]})
    assert issues(pack, data) == []


def test_country_group_name_does_not_ground_numbers(pack):
    data = answer(geopolitical_macro_assessment={
        "availability": "available",
        "summary": "G7 ministers named a 3% target (G1); direction unclear.",
        "supporting_fact_ids": ["G1"]})
    assert any("number 3%" in i and "is not supported" in i for i in issues(pack, data))


@pytest.mark.parametrize("fid", ["G9", "G20", "G77"])
def test_invented_g_citations_are_rejected(pack, fid):
    data = answer(geopolitical_macro_assessment={
        "availability": "available", "summary": f"Headlines ({fid}) direction unclear.",
        "supporting_fact_ids": ["G1"]})
    assert any(f"unknown fact id '{fid}'" in i for i in issues(pack, data))
    listed = answer(geopolitical_macro_assessment={
        "availability": "available", "summary": "Headlines direction unclear.",
        "supporting_fact_ids": ["G1", fid]})
    assert f"Cites unknown fact id '{fid}'" in issues(pack, listed)


# ------------------------------------------------------------------ other safeguards intact

def test_causal_and_confidence_safeguards_still_apply(pack):
    causal = answer(**synthesis("Bitcoin fell because of the headlines.", ["N1", "F2"]))
    assert any("cause of a market move" in i for i in issues(pack, causal))
    profile_causal = answer(**synthesis("Bitcoin's Proof of Work design caused the downtrend "
                                        "news reaction.", ["P2", "N1", "F2"]))
    assert any("cause of a market move" in i for i in issues(pack, profile_causal))
    too_high = answer(confidence="high")
    assert any("too high" in i for i in issues(pack, too_high))
