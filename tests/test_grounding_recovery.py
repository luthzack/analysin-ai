"""Phase 2L.6 regression tests: minute-precision timestamps, unsupported_date diagnostics,
prompt v2 rules, and the grounding traps found by the offline reproduction of the
rejected DeepSeek answer (headline numbers, headline sentiment/bot wording, geopolitical
direction, invented counts). Offline: a hand-built pack shaped like the stored run.

The timestamp fix accepts only what a fact's own text prints (HH:MM of a cited fact);
every trap below must stay rejected — the validator is not loosened.
"""

import json
from datetime import UTC, datetime

import pytest

from backend.ai.deepseek_text import system_message
from backend.ai.diagnostics import diagnose, diagnostic
from backend.ai.evidence import EvidencePack, Fact
from backend.ai.grounding_multi import multi_grounding_issues
from backend.ai.multi_evidence import build_multi_pack
from backend.ai.multi_interpreter import (
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    build_user_message,
    multi_evidence_sha256,
)
from backend.ai.schema_multi import MultiSourceInterpretation, multi_interpretation_json_schema
from backend.jobs.result import evidence_to_dict
from backend.workflows.report import SECTION_NAMES, IntelFact, IntelligenceSection, SourceRef

AS_OF = datetime(2026, 11, 22, 4, 0, tzinfo=UTC)
COLLECTED = datetime(2026, 11, 22, 5, 4, 46, tzinfo=UTC)
# observed_at keeps seconds; the statements print minutes (as the collectors do)
N1_AT = datetime(2026, 11, 21, 17, 50, 0, tzinfo=UTC)
N2_AT = datetime(2026, 11, 21, 4, 10, 7, tzinfo=UTC)
N3_AT = datetime(2026, 11, 21, 9, 30, 12, tzinfo=UTC)
N4_AT = datetime(2026, 11, 21, 11, 2, 33, tzinfo=UTC)
G1_AT = datetime(2026, 11, 21, 5, 40, 35, tzinfo=UTC)
G2_AT = datetime(2026, 11, 20, 19, 37, 27, tzinfo=UTC)
P6_AT = datetime(2026, 11, 22, 5, 4, 46, tzinfo=UTC)


def technical() -> EvidencePack:
    return EvidencePack(
        symbol="BTCUSDT", exchange="BINANCE", market_type="SPOT", interval="1h", as_of=AS_OF,
        candle_count=300,
        facts=(Fact("F1", "price", "Last close is 59313.42.", "candles", {"close": 59313.42}),
               Fact("F2", "trend", "Trend classified as RANGE: EMAs not stacked.",
                    "classify_trend", {"ema_fast": 59673.86, "ema_slow": 60057.37,
                                       "slow_slope_pct": -0.07}),
               Fact("F3", "momentum", "RSI(14) is 45.26.", "rsi(14)", {"rsi": 45.26})),
        known_gaps=("No order book, funding rate, or open interest data.",),
        parameters={"rsi_period": 14, "ema_fast": 20, "ema_slow": 50})


def _src(i: int, publisher: str, host: str, at: datetime) -> SourceRef:
    return SourceRef(id=f"S{i}", title=f"Item {i}", url=f"https://{host}/item-{i}",
                     publisher=publisher, published_at=at, retrieved_at=COLLECTED)


def _headline(fid: str, src: int, text: str, publisher: str, at: datetime) -> IntelFact:
    return IntelFact(id=fid, source_ids=[f"S{src}"], observed_at=at,
                     statement=f'News naming Bitcoin: "{text}" ({publisher}, published '
                               f'{at:%Y-%m-%d %H:%M} UTC, 11.3 h before collection).')


def _geo(fid: str, src: int, text: str, at: datetime) -> IntelFact:
    return IntelFact(id=fid, source_ids=[f"S{src}"], observed_at=at,
                     statement=f"[Crypto regulation · Other named jurisdiction] Direction: "
                               f"unclear (not inferred from a headline). \"{text}\" "
                               f"(Cointelegraph, published {at:%Y-%m-%d %H:%M} UTC).")


def sections() -> dict[str, IntelligenceSection]:
    project = IntelligenceSection(
        status="partial", queried=True, collected_at=COLLECTED,
        sources=[_src(1, "CoinPaprika", "api.coinpaprika.com", COLLECTED)],
        facts=[IntelFact(id="P1", source_ids=["S1"],
                         statement="CoinPaprika lists the consensus type Proof of Work."),
               IntelFact(id="P6", source_ids=["S1"], observed_at=P6_AT,
                         values={"market_cap_usd": 1189089608541.0},
                         statement="Market capitalization reported by CoinPaprika: "
                                   "1,189,089,608,541 USD (CoinPaprika as of "
                                   "2026-11-22 05:04 UTC).")],
        limitations=["CoinGecko was not queried: COINGECKO_API_KEY is not configured."])
    x = IntelligenceSection(status="unavailable", limitations=[
        "X API access (tier and endpoints) has not been verified; no request was made."])
    news = IntelligenceSection(
        status="available", queried=True, collected_at=COLLECTED,
        sources=[_src(2, "CoinDesk", "www.coindesk.com", N1_AT),
                 _src(3, "CoinDesk", "www.coindesk.com", N2_AT),
                 _src(4, "Decrypt", "decrypt.co", N3_AT),
                 _src(5, "CoinDesk", "www.coindesk.com", N4_AT)],
        facts=[_headline("N1", 2, "Bitcoin rebounds above $60,000 after $1.8 billion crypto "
                                  "liquidation wave", "CoinDesk", N1_AT),
               _headline("N2", 3, "Bitcoin tanks below $57,000 for the first time in two years",
                         "CoinDesk", N2_AT),
               _headline("N3", 4, "Bitcoin Breaks Below $60K as Crypto Fear Index Hits Worst "
                                  "Level Since February", "Decrypt", N3_AT),
               _headline("N4", 5, "Bitcoin bots pounced within seconds when researchers "
                                  "exposed their wallet keys", "CoinDesk", N4_AT)],
        limitations=["Headlines are listed as published; no causal link to price moves is "
                     "claimed."])
    geo = IntelligenceSection(
        status="available", queried=True, collected_at=COLLECTED,
        sources=[_src(6, "Cointelegraph", "cointelegraph.com", G1_AT),
                 _src(7, "Cointelegraph", "cointelegraph.com", G2_AT)],
        facts=[_geo("G1", 6, "Hong Kong pushes to bring crypto custodians under licensing "
                             "rules", G1_AT),
               _geo("G2", 7, "Wrapped Monero token crashes 99.8% amid suspected $13.5M "
                             "exploit", G2_AT)],
        limitations=["No causal link between these events and the analysed candles is "
                     "claimed."])
    built = {"project_intelligence": project, "x_intelligence": x,
             "news_intelligence": news, "geopolitical_intelligence": geo}
    assert set(built) == set(SECTION_NAMES)
    return built


@pytest.fixture
def pack():
    return build_multi_pack({"result_schema_version": 1, "evidence": evidence_to_dict(
        technical())}, sections())


def answer(**overrides) -> dict:
    """A grounded answer for the pack above (X unavailable); passes with no issues."""
    base = {
        "technical_assessment": {"availability": "available",
                                 "summary": "The last close is 59313.42 and the trend is "
                                            "classified as RANGE; RSI(14) is 45.26.",
                                 "supporting_fact_ids": ["F1", "F2", "F3"]},
        "project_assessment": {"availability": "partial",
                               "summary": "CoinPaprika lists Bitcoin as a Proof of Work asset.",
                               "supporting_fact_ids": ["P1"]},
        "social_assessment": {"availability": "unavailable",
                              "summary": "X data is unavailable; no request was made.",
                              "supporting_fact_ids": []},
        "news_assessment": {"availability": "available",
                            "summary": "Headlines name Bitcoin, including one about a "
                                       "liquidation wave (N1); their content is not verified.",
                            "supporting_fact_ids": ["N1", "N2"]},
        "geopolitical_macro_assessment": {
            "availability": "available",
            "summary": "A headline about crypto licensing rules (G1) was classified with "
                       "direction unclear.",
            "supporting_fact_ids": ["G1"]},
        "cross_source_synthesis": [], "invalidation_conditions": [],
        "confidence": "medium",
        "confidence_basis": "X data is unavailable and news evidence is headline-only.",
        "uncertainties": ["Headlines were not read in full."],
    }
    for path, value in overrides.items():
        head, _, field = path.partition(".")
        if field:
            base[head] = {**base[head], field: value}
        else:
            base[head] = value
    return base


def issues(pack, data) -> list[str]:
    return multi_grounding_issues(MultiSourceInterpretation.model_validate(data), pack)


def test_baseline_answer_is_grounded(pack):
    assert issues(pack, answer()) == []


# --- A. timestamps ---------------------------------------------------------------------

@pytest.mark.parametrize("path, text", [
    ("geopolitical_macro_assessment.summary",
     "A headline about crypto licensing rules was published 2026-11-21 05:40 UTC (G1)."),
    ("geopolitical_macro_assessment.summary",
     "A headline about licensing rules (G1) is dated 2026-11-21T05:40Z in the feed."),
    ("geopolitical_macro_assessment.summary",
     "A headline about licensing rules (G1) was published at 05:40 UTC."),
    ("geopolitical_macro_assessment.summary",
     "A headline about licensing rules (G1) was published 2026-11-21 05:40:35 UTC."),
    ("project_assessment.summary",
     "CoinPaprika reports a market capitalization of 1,189,089,608,541 USD as of "
     "2026-11-22 05:04 UTC (P6)."),
    ("news_assessment.summary",
     "A headline about a liquidation wave was published 2026-11-21 17:50 UTC (N1)."),
])
def test_minute_precision_timestamp_of_a_cited_fact_is_accepted(pack, path, text):
    head = path.split(".")[0]
    cited = [i for i in ("G1", "P6", "N1") if i in text]
    data = answer(**{path: text, f"{head}.supporting_fact_ids": cited})
    assert issues(pack, data) == []


@pytest.mark.parametrize("text, reason", [
    ("A licensing headline (G1) was published 2026-11-22 05:40 UTC.", "wrong date"),
    ("A licensing headline (G1) was published 2026-11-21 05:41 UTC.", "wrong minute"),
    ("A licensing headline (G1) was published 2026-11-21 06:40 UTC.", "wrong hour"),
    ("A licensing headline (G1) was published 2026-11-21 05:40:12 UTC.", "wrong seconds"),
    ("A licensing headline (G1) was published at 05:40:12 UTC.", "wrong seconds, bare time"),
    ("A licensing headline (G1) was published at 05:41 UTC.", "wrong minute, bare time"),
    ("A licensing headline (G1) appeared 2026-11-20 19:37 UTC.", "time of an uncited fact"),
])
def test_wrong_or_unsupported_timestamps_stay_rejected(pack, text, reason):
    data = answer(**{"geopolitical_macro_assessment.summary": text,
                     "geopolitical_macro_assessment.supporting_fact_ids": ["G1"]})
    found = issues(pack, data)
    assert any("is not a time of the cited evidence" in i for i in found), (reason, found)


def test_unsupported_date_with_time_is_diagnosed(pack):
    data = answer(**{"geopolitical_macro_assessment.summary":
                     "A licensing headline (G1) was published 2026-11-21 05:41 UTC."})
    assert diagnose(issues(pack, data)) == [
        {"code": "unsupported_date", "field": "geopolitical_macro_assessment"}]


@pytest.mark.parametrize("issue", [
    "news_assessment: date 2026-11-21 05:41 is not a time of the cited evidence",
    "news_assessment: date 2026-11-21T05:41:00Z is not a time of the cited evidence",
    "news_assessment: date 2026-11-21 is not a time of the cited evidence",
    "technical_assessment: date 2026-01-01 05:00 is not the evidence time (x)",
])
def test_unsupported_date_code_covers_dates_with_times(issue):
    assert diagnostic(issue)["code"] == "unsupported_date"


def test_unsupported_time_code_is_unchanged():
    assert diagnostic("news_assessment: time 05:41 is not a time of the cited evidence") == {
        "code": "unsupported_time", "field": "news_assessment"}


# --- grounding traps found in the reproduction: all stay rejected ------------------------

@pytest.mark.parametrize("path, ids, text, code", [
    ("news_assessment", ["N2"], "Headlines report Bitcoin falling below $57,000 (N2).",
     "unsupported_number"),
    ("news_assessment", ["N1"], "A headline mentions a $1.8 billion liquidation wave (N1).",
     "unsupported_number"),
    ("geopolitical_macro_assessment", ["G2"],
     "A headline reports a $13.5M exploit of a wrapped token (G2).", "unsupported_number"),
    ("geopolitical_macro_assessment", ["G2"],
     "A wrapped token crashed 99.8% after an exploit (G2).", "unsupported_number"),
    ("news_assessment", ["N3"], "One headline says a crypto fear index hit its worst level "
                                "(N3).", "sentiment_without_x_evidence"),
    ("news_assessment", ["N4"], "One headline reports bots draining exposed wallets (N4).",
     "bot_claim"),
    ("geopolitical_macro_assessment", ["G1"],
     "Regulatory headlines may be a headwind for the market (G1).", "geopolitical_direction"),
    ("news_assessment", ["N2"], "Bitcoin fell because of the headlines about lows (N2).",
     "causal_claim"),
    ("project_assessment", ["P6"],
     "CoinPaprika reports a market capitalization of about 1.19 trillion USD (P6).",
     "unsupported_number"),
])
def test_headline_traps_stay_rejected(pack, path, ids, text, code):
    data = answer(**{f"{path}.summary": text, f"{path}.supporting_fact_ids": ids})
    assert code in {d["code"] for d in diagnose(issues(pack, data))}


@pytest.mark.parametrize("basis", [
    "1 of 4 intelligence sections (X) is missing.",
    "X is missing and 5 news facts were omitted.",
    "Headlines were published 11.3 hours before collection.",
])
def test_invented_counts_and_ages_stay_rejected(pack, basis):
    found = issues(pack, answer(confidence_basis=basis))
    assert "unsupported_number" in {d["code"] for d in diagnose(found)}, found


@pytest.mark.parametrize("path, text", [
    ("social_assessment.summary", "X data is unavailable; no request was made."),
    ("social_assessment.summary", "Social sentiment is unavailable because X was not queried."),
    ("uncertainties", ["Social sentiment could not be assessed because X data is unavailable."]),
    ("uncertainties", ["Tokenomics, investors and team data are not collected."]),
    ("news_assessment.summary", "A headline about a market-wide selloff names Bitcoin (N2); "
                                "no causal link is established."),
])
def test_prompted_unavailable_and_absence_wording_is_accepted(pack, path, text):
    assert issues(pack, answer(**{path: text})) == []


def test_unavailable_section_must_still_say_so(pack):
    data = answer(**{"social_assessment.summary": "Social chatter looks calm."})
    assert "unavailable_section_assessed" in {d["code"] for d in diagnose(issues(pack, data))}


# --- B. prompt v2 --------------------------------------------------------------------------

def test_prompt_version_is_current():
    # v2 introduced these rules; v3 (MA-17) keeps them and adds the schema length limits
    assert PROMPT_VERSION == "multi-source-interpretation-v4"


@pytest.mark.parametrize("required", [
    '"values" of a fact cited by the',       # numbers only from cited fact values
    "News (N*) and geopolitical (G*) facts have empty \"values\"",
    "Never repeat them; refer",              # headline numbers are not repeated
    "by topic and fact id",
    "Never state counts of sections, facts, sources or omitted facts",
    "never state ages",
    "written\n  to the minute as in the fact text",
    "without seconds",
    "says plainly that the data is unavailable",
    "states no\n  numbers",
    "Geopolitical facts carry no direction",
    "headwind",
    "keyword\n  heuristic",
    "Do not repeat sentiment words from headlines",
    "Never claim bots, fake accounts or manipulation, even when a headline uses those words",
    "never say they caused or explain a price\n  move",
    "Tokenomics, investors, team, roadmap",
    "No buy or sell instructions",
    "never present a forecast as certain",
])
def test_prompt_states_the_validator_rules(required):
    assert required in SYSTEM_PROMPT


def test_prompt_no_longer_invites_copying_headline_numbers():
    assert "Copy numbers exactly as they appear in the facts" not in SYSTEM_PROMPT


def test_prompt_example_wording_is_itself_grounded(pack):
    """The examples the prompt gives must pass the validator they describe."""
    data = answer(**{
        "social_assessment.summary": "X data is unavailable; no request was made.",
        "news_assessment.summary": "A headline about a liquidation wave (N1) names Bitcoin.",
        "news_assessment.supporting_fact_ids": ["N1"],
        "confidence_basis": "X data is unavailable and news evidence is headline-only."})
    assert issues(pack, data) == []


def test_deepseek_system_message_carries_the_v2_prompt():
    message = system_message(SYSTEM_PROMPT, multi_interpretation_json_schema())
    assert message.startswith(SYSTEM_PROMPT)
    assert "Never repeat them; refer" in message


def test_evidence_pack_and_user_message_are_unchanged_by_the_prompt(pack):
    """The pack (and its fingerprint) does not depend on the prompt version."""
    before = multi_evidence_sha256(pack)
    message = build_user_message(pack)
    assert "<evidence_pack>" in message and "Highest allowed confidence" in message
    assert json.loads(message.split("<evidence_pack>\n")[1].split("\n</evidence_pack>")[0])
    assert multi_evidence_sha256(pack) == before
