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
