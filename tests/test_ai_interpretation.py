"""AI interpretation core. Uses a scripted fake provider; no network or paid API."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from backend.ai.evidence import build_evidence_pack
from backend.ai.grounding import grounding_issues
from backend.ai.interpreter import (
    SYSTEM_PROMPT,
    InterpretationError,
    build_user_message,
    interpret,
)
from backend.ai.schema import Interpretation
from backend.analysis.series import OHLCV
from backend.core.errors import ValidationError

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def uptrend_series(n=100):
    close = [100 * 1.01**i for i in range(n)]
    vol = [1.0] * n
    vol[-1] = 3.0
    return OHLCV(
        open_time=tuple(T0 + timedelta(hours=i) for i in range(n)),
        open=tuple(close), high=tuple(c * 1.002 for c in close),
        low=tuple(c * 0.998 for c in close), close=tuple(close), volume=tuple(vol),
    )


@pytest.fixture
def pack():
    return build_evidence_pack(uptrend_series(), symbol="BTCUSDT", exchange="BINANCE",
                               market_type="SPOT", interval="1h")


def fact_id(pack, category):
    return next(f.id for f in pack.facts if f.category == category)


def valid_answer(pack, **overrides):
    trend, momentum = fact_id(pack, "trend"), fact_id(pack, "momentum")
    rsi = next(f.values["rsi"] for f in pack.facts if f.category == "momentum")
    answer = {
        "summary": "Price is in a classified uptrend with stretched momentum.",
        "interpretations": [
            {"statement": "The EMA structure is bullish.", "supporting_fact_ids": [trend],
             "confidence": "medium"},
            {"statement": f"RSI at {rsi:g} suggests the move is extended.",
             "supporting_fact_ids": [momentum], "confidence": "low"},
        ],
        "scenarios": [
            {"condition": "If price closes below the fast EMA",
             "implication": "the uptrend classification may weaken",
             "invalidation": "a renewed close above the fast EMA",
             "supporting_fact_ids": [trend]},
        ],
        "uncertainties": ["A single exchange and timeframe were analysed."],
        "missing_evidence": ["Funding rates and open interest."],
    }
    answer.update(overrides)
    return answer


class ScriptedProvider:
    name = "fake"
    model = "fake-model"

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def complete_json(self, system, user, json_schema):
        self.calls.append({"system": system, "user": user, "schema": json_schema})
        item = self.responses.pop(0)
        return item if isinstance(item, str) else json.dumps(item)


# --- evidence ----------------------------------------------------------------

def test_evidence_pack_facts_are_deterministic(pack):
    again = build_evidence_pack(uptrend_series(), symbol="BTCUSDT", exchange="BINANCE",
                                market_type="SPOT", interval="1h")
    assert pack == again
    assert [f.id for f in pack.facts] == [f"F{i}" for i in range(1, len(pack.facts) + 1)]
    categories = {f.category for f in pack.facts}
    assert {"price", "trend", "momentum", "volatility", "volume"} <= categories
    assert "UPTREND" in next(f.statement for f in pack.facts if f.category == "trend")
    assert pack.known_gaps and pack.as_of == T0 + timedelta(hours=99)


def test_short_series_reports_missing_indicator():
    short = build_evidence_pack(uptrend_series(10), symbol="X", exchange="BINANCE",
                                market_type="SPOT", interval="1h")
    assert "momentum" not in {f.category for f in short.facts}
    assert any("RSI" in gap for gap in short.known_gaps)


def test_empty_series_rejected():
    empty = OHLCV((), (), (), (), (), ())
    with pytest.raises(ValidationError):
        build_evidence_pack(empty, symbol="X", exchange="B", market_type="SPOT", interval="1h")


def test_prompt_contains_evidence_and_is_stable(pack):
    message = build_user_message(pack)
    assert message.startswith("<evidence_pack>")
    payload = json.loads(message.removeprefix("<evidence_pack>\n").split("\n</evidence_pack>")[0])
    assert payload["market"]["symbol"] == "BTCUSDT"
    assert build_user_message(pack) == message  # byte-stable (cache friendly)
    assert "{" not in SYSTEM_PROMPT  # static: no per-request interpolation


# --- schema ------------------------------------------------------------------

@pytest.mark.parametrize(
    "mutate",
    [
        lambda a: a.pop("uncertainties"),
        lambda a: a.update(interpretations=[]),
        lambda a: a["interpretations"][0].update(supporting_fact_ids=[]),
        lambda a: a["interpretations"][0].update(confidence="certain"),
        lambda a: a.update(price_target=123),  # extra fields forbidden
    ],
)
def test_schema_rejects_malformed_answers(pack, mutate):
    answer = valid_answer(pack)
    mutate(answer)
    with pytest.raises(Exception):  # noqa: B017 - pydantic ValidationError
        Interpretation.model_validate(answer)


# --- grounding ---------------------------------------------------------------

def test_valid_answer_is_grounded(pack):
    assert grounding_issues(Interpretation.model_validate(valid_answer(pack)), pack) == []


def test_unknown_fact_id_flagged(pack):
    answer = valid_answer(pack)
    answer["interpretations"][0]["supporting_fact_ids"] = ["F99"]
    issues = grounding_issues(Interpretation.model_validate(answer), pack)
    assert any("F99" in i for i in issues)


def test_invented_number_flagged(pack):
    answer = valid_answer(pack, summary="Price will likely reach 250000 next week.")
    issues = grounding_issues(Interpretation.model_validate(answer), pack)
    assert any("250000" in i for i in issues)


def test_parameter_numbers_and_fact_ids_allowed(pack):
    answer = valid_answer(pack, summary="RSI 14 and the EMA 20 / 50 stack, per F2.")
    assert grounding_issues(Interpretation.model_validate(answer), pack) == []


def test_certainty_language_flagged(pack):
    answer = valid_answer(pack, summary="The uptrend will definitely continue.")
    issues = grounding_issues(Interpretation.model_validate(answer), pack)
    assert any("certain" in i for i in issues)


# --- interpreter loop --------------------------------------------------------

def test_interpret_success_first_attempt(pack):
    provider = ScriptedProvider(valid_answer(pack))
    result = interpret(pack, provider)
    assert result.attempts == 1 and result.provider == "fake"
    assert provider.calls[0]["system"] == SYSTEM_PROMPT
    assert provider.calls[0]["schema"]["title"] == "Interpretation"


def test_interpret_reasks_with_feedback_then_succeeds(pack):
    bad = valid_answer(pack, summary="Guaranteed move to 999999.")
    provider = ScriptedProvider("not json", bad, valid_answer(pack))
    result = interpret(pack, provider, max_attempts=3)
    assert result.attempts == 3
    assert "rejected" in provider.calls[1]["user"] and "Schema error" in provider.calls[1]["user"]
    assert "999999" in provider.calls[2]["user"]


def test_interpret_gives_up_with_issues(pack):
    provider = ScriptedProvider("{}", "{}")
    with pytest.raises(InterpretationError) as info:
        interpret(pack, provider, max_attempts=2)
    assert info.value.issues and len(provider.calls) == 2


# --- grounding hardening (regressions) ---------------------------------------
# A fixed pack with the values of a real result (job fa2edd4d…, BINANCE BTCUSDT 1h):
# DOWNTREND, close 61643.1, slope -0.77 %, RSI 39.81, ATR 0.97 %, volume 0.44x,
# a regular bullish divergence at bars 87/92 and four candle patterns.

from dataclasses import replace  # noqa: E402

from backend.ai.evidence import EvidencePack, Fact  # noqa: E402

AS_OF = datetime(2026, 11, 20, 9, tzinfo=UTC)
PARAMETERS = {"rsi_period": 14, "atr_period": 14, "ema_fast": 20, "ema_slow": 50,
              "volume_sma": 20, "slope_lookback": 10, "recent_bars": 10, "pivot_window": 3}
DOWN_FACTS = (
    Fact("F1", "price", "Last close is 61643.1.", "candles", {"close": 61643.1}),
    Fact("F2", "trend", "Trend classified as DOWNTREND: close below falling fast EMA below "
         "slow EMA.", "classify_trend(ema20, ema50, slope over 10 bars)",
         {"ema_fast": 62227.67206211, "ema_slow": 62886.21125781, "slow_slope_pct": -0.77}),
    Fact("F3", "momentum", "RSI(14) is 39.81.", "rsi(14)", {"rsi": 39.81}),
    Fact("F4", "volatility", "ATR(14) is 0.97% of price.", "atr(14)", {"atr_pct": 0.97}),
    Fact("F5", "volume", "Last volume is 0.44x the 20-bar average.", "volume / sma(volume, 20)",
         {"volume_ratio": 0.44}),
    Fact("F6", "divergence", "REGULAR_BULLISH divergence between price and RSI(14), bars 87 "
         "and 92.", "detect_divergences(pivots 3/3, rsi14)",
         {"price_first": 61428.26, "price_second": 61290.58, "rsi_first": 27.57,
          "rsi_second": 43.87, "bar_first": 87.0, "bar_second": 92.0}),
    Fact("F7", "pattern", "BEARISH_ENGULFING candle at bar 91.", "detect_candlestick_patterns",
         {"bar": 91.0}),
    Fact("F8", "pattern", "BULLISH_ENGULFING candle at bar 92.", "detect_candlestick_patterns",
         {"bar": 92.0}),
    Fact("F9", "pattern", "BEARISH_ENGULFING candle at bar 97.", "detect_candlestick_patterns",
         {"bar": 97.0}),
    Fact("F10", "pattern", "DOJI candle at bar 98.", "detect_candlestick_patterns", {"bar": 98.0}),
)
DOWN = EvidencePack(
    symbol="BTCUSDT", exchange="BINANCE", market_type="SPOT", interval="1h", as_of=AS_OF,
    candle_count=100, facts=DOWN_FACTS,
    known_gaps=("No order book, funding rate, or open interest data.",), parameters=PARAMETERS)


def with_trend(statement: str, **values) -> EvidencePack:
    facts = tuple(replace(f, statement=statement, values=values or f.values)
                  if f.category == "trend" else f for f in DOWN_FACTS)
    return replace(DOWN, facts=facts)


UP = with_trend("Trend classified as UPTREND: close above rising fast EMA above slow EMA.",
                ema_fast=62227.67, ema_slow=61886.21, slow_slope_pct=0.77)
RANGE = with_trend("Trend classified as RANGE: EMAs flat.",
                   ema_fast=61700.0, ema_slow=61650.0, slow_slope_pct=0.02)
UNCLASSIFIED = with_trend("Trend not classifiable: fewer than 60 candles.")
UNCLASSIFIED = replace(UNCLASSIFIED, facts=tuple(
    replace(f, values={}) if f.category == "trend" else f for f in UNCLASSIFIED.facts))
NO_RSI = replace(DOWN, facts=tuple(f for f in DOWN_FACTS if f.id in ("F1", "F2", "F4", "F5")))


def claim_issues(pack, statement, ids, **answer):
    """Issues for one interpretation item (plus optional summary/scenarios/... overrides)."""
    body = {"summary": "See the cited facts.",
            "interpretations": [{"statement": statement, "supporting_fact_ids": list(ids),
                                 "confidence": "low"}],
            "uncertainties": ["A single exchange and timeframe were analysed."]}
    body.update(answer)
    return grounding_issues(Interpretation.model_validate(body), pack)


@pytest.mark.parametrize("statement, ids", [
    # invented support / resistance levels (were accepted with the old ±0.5 % tolerance)
    ("Resistance near 61900 could cap price.", ["F1"]),
    ("Support near 61400 may hold.", ["F1", "F6"]),
    ("Price may test 62,000.", ["F1"]),
    # coincidental matches: 44 ≈ rsi_second 43.87, a different metric
    ("Volume is 44% of average.", ["F5"]),
    ("Volume is 44% of average.", ["F5", "F6"]),
    # a number from a fact that is not cited
    ("RSI rebounded from 27.57.", ["F3"]),
    ("Last close is 61643.1 at bar 99.", ["F1"]),
    # sign and unit must agree
    ("The slow EMA rises 0.77%.", ["F2"]),
    ("Slow EMA slope is 0.77%.", ["F2"]),
    ("Volume is -0.44x the average.", ["F5"]),
    ("ATR is 97% of price.", ["F4"]),
    ("Price may rise 10%.", ["F2"]),  # 10 is a parameter, never a percentage
    # decimals: rounding is allowed, other digits are not
    ("RSI is 39.82.", ["F3"]),
    ("RSI is 39.", ["F3"]),
    # trend direction against the evidence (DOWNTREND)
    ("Trend is uptrend.", ["F2"]),
    ("The trend is up.", ["F2"]),
    ("Price is in a sideways range-bound market.", ["F2"]),
    # indicators and patterns that the evidence does not contain
    ("MACD shows a bullish crossover.", ["F3"]),
    ("Bollinger Bands are squeezing.", ["F4"]),
    ("A golden cross supports the move.", ["F2"]),
    ("A head and shoulders pattern is forming.", ["F7"]),
    ("A hammer formed at bar 98.", ["F10"]),
    ("A bearish divergence between price and RSI.", ["F6"]),
    # RSI thresholds: a reference, never a measurement or an unsupported state
    ("RSI is oversold.", ["F3"]),
    ("RSI is oversold below 30.", ["F3"]),
    ("RSI is 30.", ["F3"]),
    ("RSI is overbought above 70.", ["F3"]),
    # dates must be the evidence time
    ("As of 2026-11-21 the trend is a downtrend.", ["F2"]),
    ("At 2026-11-20T10:00Z the close was 61643.1.", ["F1"]),
])
def test_unsupported_claims_rejected(statement, ids):
    assert claim_issues(DOWN, statement, ids), statement


@pytest.mark.parametrize("statement, ids", [
    ("Last close is 61,643.1.", ["F1"]),
    ("Last close is 61643.1.", ["F1"]),
    ("The close of 61,643 sits below both EMAs.", ["F1", "F2"]),
    ("The fast EMA at 62,227.67 is below the slow EMA at 62886.21.", ["F2"]),
    ("The slow EMA slopes down by 0.77% over 10 bars.", ["F2"]),
    ("Slow EMA slope is -0.77%.", ["F2"]),
    ("Slow EMA slope is −0.77%.", ["F2"]),  # Unicode minus
    ("The market is in a downtrend.", ["F2"]),
    ("Trend is a downtrend.", ["F2"]),
    ("A shift into an uptrend would need price back above both EMAs.", ["F2"]),
    ("This is not an uptrend.", ["F2"]),
    ("As of 2026-11-20 the classified trend is a downtrend.", ["F2"]),
    ("At 2026-11-20T09:00Z the close was 61643.1.", ["F1"]),
    ("RSI at 39.81 sits above the oversold threshold of 30.", ["F3"]),
    ("RSI at 39.81 is between the oversold 30 and overbought 70 thresholds.", ["F3"]),
    ("RSI is 39.8, not oversold.", ["F3"]),
    ("RSI was oversold at 27.57 on bar 87 before the bullish divergence.", ["F6"]),
    ("RSI(14) and the EMA 20/50 pair are the analysis settings.", ["F2", "F3"]),
    ("RSI 39.81 and volume 0.44x both point to weak participation.", ["F3", "F5"]),
    ("Volume is 0.44x the 20-bar average.", ["F5"]),
    ("Volume is 0.44 times the average.", ["F5"]),
    ("ATR is 0.97% of price.", ["F4"]),
    ("ATR is 0.97 percent of price, near 1% volatility.", ["F4"]),
    ("Divergence lows of 61428.26 and 61,290.58 at bars 87 and 92.", ["F6"]),
    ("A bullish engulfing at bar 92 followed a bearish engulfing at bar 91.", ["F7", "F8"]),
    ("A doji formed at bar 98.", ["F10"]),
    ("The analysis covers 100 candles.", ["F1"]),
])
def test_supported_claims_accepted(statement, ids):
    assert claim_issues(DOWN, statement, ids) == [], statement


def test_numbers_need_the_cited_fact():
    assert claim_issues(DOWN, "RSI 39.81 and volume 0.44x.", ["F3", "F5"]) == []
    issues = claim_issues(DOWN, "RSI 39.81 and volume 0.44x.", ["F3"])
    assert any("0.44x" in i for i in issues) and not any("39.81" in i for i in issues)


def test_uncited_text_uses_the_answer_citations_or_inline_ids():
    # The summary has no citations of its own: its numbers must come from facts the
    # answer cites somewhere, or from facts it names inline.
    assert claim_issues(DOWN, "Close is 61643.1.", ["F1"], summary="RSI is 39.81.")
    assert claim_issues(DOWN, "Close is 61643.1.", ["F1"], summary="RSI is 39.81 (F3).") == []
    assert claim_issues(DOWN, "RSI is weak.", ["F3"], summary="RSI is 39.81.") == []
    assert claim_issues(DOWN, "Close is 61643.1.", ["F1"],
                        uncertainties=["Volume at 0.44x is low."])


def test_unknown_fact_ids_flagged_when_cited_or_named():
    assert any("F99" in i for i in claim_issues(DOWN, "Close is 61643.1.", ["F1", "F99"]))
    assert any("F42" in i for i in claim_issues(DOWN, "Close is 61643.1.", ["F1"],
                                                summary="As F42 shows, momentum is weak."))


def test_scenario_numbers_use_the_scenario_citations():
    scenario = {"condition": "If price closes above the fast EMA at 62227.67",
                "implication": "the downtrend classification may weaken",
                "invalidation": "a close back below 61643.1", "supporting_fact_ids": ["F2"]}
    issues = claim_issues(DOWN, "Close is 61643.1.", ["F1"], scenarios=[scenario])
    assert any("scenarios[0].invalidation" in i and "61643.1" in i for i in issues)
    scenario["supporting_fact_ids"] = ["F1", "F2"]
    assert claim_issues(DOWN, "Close is 61643.1.", ["F1"], scenarios=[scenario]) == []


@pytest.mark.parametrize("pack, statement, accepted", [
    (UP, "The market is in an uptrend.", True),
    (UP, "The market is in a downtrend.", False),
    (DOWN, "The market is in a downtrend.", True),
    (DOWN, "The market is in an uptrend.", False),
    (RANGE, "Price is range-bound.", True),
    (RANGE, "The market is in an uptrend.", False),
    (RANGE, "The trend is down.", False),
    (UNCLASSIFIED, "The market is in a downtrend.", False),
    (UNCLASSIFIED, "Price is moving sideways.", False),
    (UNCLASSIFIED, "No trend direction can be stated.", True),
])
def test_trend_direction_follows_the_evidence(pack, statement, accepted):
    assert (claim_issues(pack, statement, ["F2"]) == []) is accepted


def test_indicator_absent_from_the_pack_rejected():
    assert claim_issues(NO_RSI, "RSI is weak.", ["F1"])
    assert claim_issues(NO_RSI, "Close is 61643.1 with falling momentum on the EMAs.",
                        ["F1", "F2"]) == []


def test_missing_evidence_may_name_unavailable_indicators():
    assert claim_issues(DOWN, "Close is 61643.1.", ["F1"],
                        missing_evidence=["MACD and Bollinger Bands are not computed."],
                        uncertainties=["No MACD data is available."]) == []


# --- final hardening: hedged trends, bullish/bearish, support/resistance ------

@pytest.mark.parametrize("statement, ids", [
    ("The EMA structure is bullish.", ["F2"]),
    ("Bulls are in control.", ["F2"]),
    ("Momentum looks bullish.", ["F3"]),
    ("Price may be forming an uptrend.", ["F2"]),
    ("Price could potentially be in an uptrend.", ["F2"]),
    ("The market appears to be trending up.", ["F2"]),
    ("An uptrend might be developing.", ["F2"]),
    ("Resistance sits at 61643.1.", ["F1"]),
    ("Support is established at 61643.1.", ["F1"]),
    ("Price is holding above support.", ["F1"]),
    ("The 61428.26 divergence low acts as support.", ["F6"]),
    ("A key resistance level caps the rebound.", ["F2"]),
])
def test_final_false_positives_rejected(statement, ids):
    assert claim_issues(DOWN, statement, ids), statement


@pytest.mark.parametrize("statement, ids", [
    ("The EMA structure is bearish.", ["F2"]),
    ("Bears remain in control in this downtrend.", ["F2"]),
    ("The bullish divergence at bars 87 and 92 is a bullish signal against the downtrend.",
     ["F2", "F6"]),
    ("The bullish engulfing at bar 92 is a bullish candle within a downtrend.", ["F2", "F8"]),
    ("A bearish engulfing at bar 97 is a bearish sign.", ["F9"]),
    ("The structure is not bullish.", ["F2"]),
    ("If price reclaims both EMAs, an uptrend could form.", ["F2"]),
    ("A shift into an uptrend would need price back above both EMAs.", ["F2"]),
    ("RSI and volume support a cautious reading.", ["F3", "F5"]),
    ("The facts support the downtrend classification.", ["F2"]),
    ("No support or resistance levels are part of the evidence.", ["F1"]),
])
def test_final_supported_claims_accepted(statement, ids):
    assert claim_issues(DOWN, statement, ids) == [], statement


@pytest.mark.parametrize("pack, statement, accepted", [
    (UP, "The EMA structure is bullish.", True),
    (UP, "Bulls are in control.", True),
    (UP, "Bears are in control.", False),
    (UP, "Price may be forming a downtrend.", False),
    (RANGE, "Bulls are in control.", False),
    (RANGE, "The market might be ranging.", True),
    (UNCLASSIFIED, "The structure looks bearish.", False),
])
def test_bullish_bearish_follow_the_trend(pack, statement, accepted):
    assert (claim_issues(pack, statement, ["F2"]) == []) is accepted


def test_scenario_modal_is_conditional_but_a_bare_claim_is_not():
    def scenario(implication):
        return [{"condition": "If price closes above the fast EMA",
                 "implication": implication, "invalidation": "a close back below the EMAs",
                 "supporting_fact_ids": ["F2"]}]
    ok = claim_issues(DOWN, "Close is 61643.1.", ["F1"],
                      scenarios=scenario("an uptrend could begin"))
    assert ok == []
    assert claim_issues(DOWN, "Close is 61643.1.", ["F1"],
                        scenarios=scenario("the market is in an uptrend"))


def test_support_resistance_absence_in_uncertainties_allowed():
    assert claim_issues(DOWN, "Close is 61643.1.", ["F1"],
                        uncertainties=["Support and resistance levels are not computed."]) == []
