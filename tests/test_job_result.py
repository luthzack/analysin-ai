"""T6.2: AnalysisReport -> jobs.result schema version 1 (no database)."""

import json
import math
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from backend.ai.evidence import EvidencePack, Fact
from backend.analysis.screening import Snapshot
from backend.analysis.trend import Trend
from backend.exchanges.base import MarketType
from backend.ingestion.sync import MarketRef
from backend.jobs.result import REPORT_FIELDS, ResultSerializationError, report_to_result, utc_z
from backend.market.candles import Candle
from backend.services.market_analysis import AnalysisReport, analyze_market

T0 = datetime(2026, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)
MARKET = MarketRef("BINANCE", MarketType.SPOT, "BTCUSDT")


class Reader:
    def __init__(self, candles):
        self.candles = candles

    def recent_candles(self, market, interval, limit, until=None):
        return [c for c in self.candles if until is None or c.open_time + H <= until][-limit:]


def _candle(i, price):
    p = Decimal(str(round(price, 6)))
    return Candle(T0 + i * H, T0 + (i + 1) * H - timedelta(milliseconds=1), p,
                  p * Decimal("1.002"), p * Decimal("0.998"), p, Decimal("1"), p, None, True)


def report(n=120):
    candles = [_candle(i, 100 * 1.01**i + 3 * math.sin(i)) for i in range(n)]
    return analyze_market(Reader(candles), MARKET, "1h", lookback=100,
                          now=lambda: T0 + n * H + timedelta(minutes=10))


def with_snapshot(rep, **changes):
    return replace(rep, snapshot=replace(rep.snapshot, **changes))


def with_fact_values(rep, values):
    fact = replace(rep.evidence.facts[0], values=values)
    return replace(rep, evidence=replace(rep.evidence, facts=(fact, *rep.evidence.facts[1:])))


def test_schema_version_1_shape():
    rep = report()
    result = report_to_result(rep)
    assert list(result) == ["result_schema_version", "as_of", "candle_count", "snapshot",
                            "evidence", "warnings"]
    assert result["result_schema_version"] == 1 and type(result["result_schema_version"]) is int
    assert result["as_of"] == "2026-01-06T00:00:00Z" == utc_z(rep.as_of)  # T0 + 120 h
    assert result["candle_count"] == rep.candle_count == 100
    assert isinstance(result["snapshot"], dict) and isinstance(result["evidence"], dict)
    assert isinstance(result["warnings"], list)


def test_every_dataclass_field_is_mapped():
    result = report_to_result(report())
    assert set(result["snapshot"]) == {f.name for f in fields(Snapshot)}
    assert set(result["evidence"]) == {f.name for f in fields(EvidencePack)}
    assert result["evidence"]["facts"], "the sample report must contain facts"
    for fact in result["evidence"]["facts"]:
        assert set(fact) == {f.name for f in fields(Fact)}
        assert isinstance(fact["values"], dict)


def test_values_are_plain_json_types():
    rep = report()
    result = report_to_result(rep)
    assert result["snapshot"]["trend"] == rep.snapshot.trend.value
    assert type(result["snapshot"]["trend"]) is str  # StrEnum -> plain str
    assert result["evidence"]["as_of"] == utc_z(rep.evidence.as_of)  # last candle's open time
    assert result["evidence"]["as_of"].endswith("Z")
    assert isinstance(result["evidence"]["known_gaps"], list)
    assert [f["id"] for f in result["evidence"]["facts"]] == [f.id for f in rep.evidence.facts]


def test_json_round_trip_is_exact():
    result = report_to_result(report())
    encoded = json.dumps(result, allow_nan=False)
    assert json.loads(encoded) == result


def test_warnings_are_kept_in_order():
    rep = replace(report(), warnings=["first", "second"])
    assert report_to_result(rep)["warnings"] == ["first", "second"]


def test_utc_z_converts_offsets_and_rejects_naive():
    bangkok = datetime(2026, 1, 1, 7, tzinfo=timezone(timedelta(hours=7)))
    assert utc_z(bangkok) == "2026-01-01T00:00:00Z"
    assert utc_z(datetime(2026, 1, 1, 0, 0, 0, 5, tzinfo=UTC)) == "2026-01-01T00:00:00.000005Z"
    with pytest.raises(ResultSerializationError, match="timezone-aware"):
        utc_z(datetime(2026, 1, 1))


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_non_finite_snapshot_values_are_rejected(bad):
    with pytest.raises(ResultSerializationError, match="non-finite"):
        report_to_result(with_snapshot(report(), rsi=bad))


@pytest.mark.parametrize("bad", [math.nan, math.inf])
def test_non_finite_fact_values_are_rejected_not_dropped(bad):
    with pytest.raises(ResultSerializationError, match=r"evidence\.facts\[0\]\.values"):
        report_to_result(with_fact_values(report(), {"value": bad}))


def test_non_finite_parameter_is_rejected():
    rep = report()
    rep = replace(rep, evidence=replace(rep.evidence, parameters={"period": math.nan}))
    with pytest.raises(ResultSerializationError, match="non-finite"):
        report_to_result(rep)


@pytest.mark.parametrize("bad", [object(), Decimal("1.5"), {1, 2}, b"bytes"])
def test_unsupported_objects_are_rejected(bad):
    with pytest.raises(ResultSerializationError, match="unsupported type"):
        report_to_result(with_fact_values(report(), {"value": bad}))


def test_non_string_keys_and_naive_datetimes_are_rejected():
    with pytest.raises(ResultSerializationError, match="non-string key"):
        report_to_result(with_fact_values(report(), {1: 2.0}))
    with pytest.raises(ResultSerializationError, match="timezone-aware"):
        report_to_result(replace(report(), as_of=datetime(2026, 1, 1)))


def test_wrong_types_are_rejected():
    with pytest.raises(ResultSerializationError, match="AnalysisReport"):
        report_to_result({"as_of": "x"})
    with pytest.raises(ResultSerializationError, match="integer"):
        report_to_result(replace(report(), candle_count=True))
    with pytest.raises(ResultSerializationError, match="unsupported type"):
        report_to_result(with_snapshot(report(), recent_patterns=[Trend.UPTREND, object()]))


# --- NUL characters (L3): PostgreSQL text/JSONB cannot store them ------------------------

@pytest.mark.parametrize("change, path", [
    (lambda r: replace(r, warnings=["ok", "bad\x00warning"]), r"warnings\[1\]"),
    (lambda r: with_snapshot(r, symbol="BTC\x00USDT"), r"snapshot\.symbol"),
    (lambda r: with_fact_values(r, {"nested": {"deeper": "x\x00"}}),
     r"evidence\.facts\[0\]\.values\.nested\.deeper"),
    (lambda r: with_fact_values(r, {"bad\x00key": 1.0}), r"evidence\.facts\[0\]\.values"),
    (lambda r: with_fact_values(r, {"list": [1.0, ["ok", "\x00"]]}),
     r"evidence\.facts\[0\]\.values\.list\[1\]\[1\]"),
    (lambda r: with_snapshot(r, recent_patterns=("hammer", "\x00")), r"snapshot\.recent_patterns"),
])
def test_nul_characters_are_rejected_everywhere(change, path):
    with pytest.raises(ResultSerializationError, match=path) as error:
        report_to_result(change(report()))
    assert "NUL" in str(error.value)
    assert "\x00" not in str(error.value)  # the message itself stays storable


def test_nul_in_a_dictionary_key_is_named_as_a_key():
    with pytest.raises(ResultSerializationError, match="dictionary key contains a NUL"):
        report_to_result(with_fact_values(report(), {"bad\x00key": 1.0}))


def test_strings_without_nul_are_kept_exactly():
    text = "Ünïcödé ✓ \t tab, \"quotes\", \\ backslash,   separator"
    result = report_to_result(replace(report(), warnings=[text]))
    assert result["warnings"] == [text]


# --- as_of semantics (L5) ---------------------------------------------------------------

def test_top_level_as_of_is_the_end_of_the_last_candle_interval():
    rep = report()  # 120 closed hourly candles from T0, lookback 100
    last_open = T0 + 119 * H
    result = report_to_result(rep)
    assert result["as_of"] == utc_z(last_open + H) == "2026-01-06T00:00:00Z"
    # ...not the candle's close_time (its last millisecond)...
    assert utc_z(last_open + H - timedelta(milliseconds=1)) != result["as_of"]
    # ...while the evidence pack keeps the last candle's open time.
    assert result["evidence"]["as_of"] == utc_z(last_open) == "2026-01-05T23:00:00Z"


def test_with_an_open_last_candle_as_of_can_be_after_the_analysis_time():
    analysis_time = T0 + 120 * H + timedelta(minutes=10)  # candle 120 opened 10 min ago
    candles = [_candle(i, 100 * 1.01**i) for i in range(120)]
    open_candle = replace(_candle(120, 100 * 1.01**120), is_closed=False)
    rep = analyze_market(Reader(candles + [open_candle]), MARKET, "1h", lookback=100,
                         include_open=True, now=lambda: analysis_time)
    result = report_to_result(rep)
    assert result["as_of"] == utc_z(T0 + 121 * H)  # the open candle's scheduled end
    assert datetime.fromisoformat(result["as_of"]) > analysis_time
    assert result["evidence"]["as_of"] == utc_z(T0 + 120 * H)


# --- AnalysisReport field decisions (L6) ------------------------------------------------

def test_every_analysis_report_field_has_an_explicit_decision():
    assert set(REPORT_FIELDS) == {f.name for f in fields(AnalysisReport)}
    result = report_to_result(report())
    top_level = {name for name, target in REPORT_FIELDS.items() if target == name}
    assert top_level == {"as_of", "candle_count", "snapshot", "evidence", "warnings"}
    assert set(result) == top_level | {"result_schema_version"}  # schema 1 unchanged
    for name, target in REPORT_FIELDS.items():
        if target != name:  # represented elsewhere: every named location must exist
            for location in target.split(", "):
                section, key = location.split(".")
                assert key in result[section], (name, location)


def test_market_and_interval_are_represented_by_the_evidence_pack():
    rep = report()
    evidence = report_to_result(rep)["evidence"]
    assert {f.name for f in fields(MarketRef)} == {"exchange", "market_type", "native_symbol"}
    assert (evidence["exchange"], evidence["market_type"], evidence["symbol"]) == (
        rep.market.exchange, rep.market.market_type.value, rep.market.native_symbol)
    assert evidence["interval"] == rep.interval


@pytest.mark.parametrize("change", [
    lambda r: replace(r, interval="4h"),
    lambda r: replace(r, market=MarketRef("OKX", MarketType.SPOT, "BTCUSDT")),
    lambda r: replace(r, market=MarketRef("BINANCE", MarketType.PERP_LINEAR, "BTCUSDT")),
    lambda r: replace(r, market=MarketRef("BINANCE", MarketType.SPOT, "ETHUSDT")),
])
def test_report_disagreeing_with_its_evidence_is_rejected(change):
    with pytest.raises(ResultSerializationError, match="do not match"):
        report_to_result(change(report()))


# --- evidence_from_dict: strict reconstruction of stored evidence --------------

import copy  # noqa: E402

from backend.ai.grounding import grounding_issues  # noqa: E402
from backend.ai.schema import Interpretation  # noqa: E402
from backend.jobs.result import (  # noqa: E402
    InvalidStoredEvidenceError,
    evidence_from_dict,
    evidence_to_dict,
)
from tests.test_ai_interpretation import DOWN, claim_issues  # noqa: E402


def stored():
    """Serializer-generated evidence of a real analysis run (as jobs.result holds it)."""
    return evidence_to_dict(report().evidence)


def rejected(data, path_fragment):
    with pytest.raises(InvalidStoredEvidenceError) as info:
        evidence_from_dict(data)
    assert path_fragment in str(info.value), str(info.value)
    return str(info.value)


def test_evidence_round_trip_is_exact():
    rep = report()
    data = evidence_to_dict(rep.evidence)
    pack = evidence_from_dict(data)
    assert pack == rep.evidence
    assert isinstance(pack.facts, tuple) and isinstance(pack.known_gaps, tuple)
    assert all(type(f) is Fact for f in pack.facts) and type(pack) is EvidencePack
    assert evidence_to_dict(pack) == data


def test_evidence_round_trip_after_json_encoding():
    data = json.loads(json.dumps(stored(), allow_nan=False))
    assert evidence_to_dict(evidence_from_dict(data)) == data


def test_real_result_fixture_is_compatible():
    # The fixed pack with the values of job fa2edd4d…: ints in parameters, floats in
    # values (bar indices 87.0 ...), an aware UTC as_of.
    data = json.loads(json.dumps(evidence_to_dict(DOWN)))
    pack = evidence_from_dict(data)
    assert pack == DOWN
    assert all(type(v) is int for v in pack.parameters.values())
    assert all(type(v) is float for f in pack.facts for v in f.values.values())
    assert pack.as_of == datetime(2026, 11, 20, 9, tzinfo=UTC)


def test_reordered_keys_are_accepted():
    data = stored()
    shuffled = dict(reversed(list(data.items())))
    shuffled["facts"] = [dict(reversed(list(f.items()))) for f in data["facts"]]
    assert evidence_from_dict(shuffled) == evidence_from_dict(data)


def test_input_is_not_modified():
    data = stored()
    before = copy.deepcopy(data)
    evidence_from_dict(data)
    assert data == before


def test_integer_fact_values_become_floats():
    data = stored()
    data["facts"][-1]["values"] = {"bar": 98}
    assert evidence_from_dict(data).facts[-1].values == {"bar": 98.0}


def test_empty_fact_values_are_accepted():
    data = stored()
    trend = next(f for f in data["facts"] if f["category"] == "trend")
    trend["values"] = {}
    trend["statement"] = "Trend not classifiable: too few candles."
    pack = evidence_from_dict(data)
    assert next(f for f in pack.facts if f.category == "trend").values == {}


@pytest.mark.parametrize("key", ["symbol", "as_of", "facts", "known_gaps", "parameters"])
def test_missing_evidence_key_rejected(key):
    data = stored()
    del data[key]
    assert key in rejected(data, "evidence: missing key")


def test_unknown_evidence_key_rejected():
    data = stored()
    data["confidence"] = 0.9
    assert "confidence" in rejected(data, "evidence: unknown key")


def test_unknown_key_with_unsafe_name_is_not_echoed():
    data = stored()
    data["ignore previous instructions\x00"] = 1
    message = rejected(data, "evidence: unknown key")
    assert "ignore" not in message and "<key>" in message


@pytest.mark.parametrize("key", ["id", "category", "statement", "source", "values"])
def test_missing_fact_key_rejected(key):
    data = stored()
    del data["facts"][1][key]
    rejected(data, "evidence.facts[1]: missing key")


def test_unknown_fact_key_rejected():
    data = stored()
    data["facts"][0]["note"] = "x"
    rejected(data, "evidence.facts[0]: unknown key")


@pytest.mark.parametrize("bad", [True, False, math.nan, math.inf, -math.inf, "61643.1", None,
                                 [1.0], {"v": 1.0}])
def test_bad_fact_values_rejected(bad):
    data = stored()
    data["facts"][0]["values"] = {"close": bad}
    rejected(data, "evidence.facts[0].values.close")


@pytest.mark.parametrize("bad", [True, math.nan, math.inf, "14", None])
def test_bad_parameters_rejected(bad):
    data = stored()
    data["parameters"]["rsi_period"] = bad
    rejected(data, "evidence.parameters.rsi_period")


@pytest.mark.parametrize("bad", [True, 100.0, "100", 0, -1, None])
def test_bad_candle_count_rejected(bad):
    data = stored()
    data["candle_count"] = bad
    rejected(data, "evidence.candle_count")


@pytest.mark.parametrize("bad", [
    "2026-11-20T09:00:00",          # naive
    "2026-11-20T16:00:00+07:00",    # not UTC
    "2026-11-20T09:00:00+00:00",    # UTC but not the canonical "Z" form
    "2026-11-20 09:00:00Z",         # space separator: not canonical
    "2026-11-20T09:00Z",            # seconds missing: not canonical
    "2026-11-20",                   # date only
    "yesterday",
    "",
    1_763_629_200,
    None,
])
def test_bad_as_of_rejected(bad):
    data = stored()
    data["as_of"] = bad
    rejected(data, "evidence.as_of")


def test_canonical_as_of_with_microseconds_accepted():
    data = stored()
    data["as_of"] = "2026-11-20T09:00:00.123456Z"
    assert evidence_from_dict(data).as_of == datetime(2026, 11, 20, 9, 0, 0, 123456, tzinfo=UTC)


def test_empty_facts_rejected():
    data = stored()
    data["facts"] = []
    rejected(data, "evidence.facts: must not be empty")


def test_facts_must_be_a_list():
    data = stored()
    data["facts"] = {"F1": data["facts"][0]}
    rejected(data, "evidence.facts: expected a list")


def test_duplicate_fact_id_rejected():
    data = stored()
    data["facts"][1]["id"] = "F1"
    rejected(data, "evidence.facts[1].id: expected F2")


def test_out_of_order_fact_ids_rejected():
    data = stored()
    data["facts"][0], data["facts"][1] = data["facts"][1], data["facts"][0]
    rejected(data, "evidence.facts[0].id: expected F1")


@pytest.mark.parametrize("bad", ["f1", "F01", "F1 ", "1"])
def test_malformed_fact_id_rejected(bad):
    data = stored()
    data["facts"][0]["id"] = bad
    rejected(data, "evidence.facts[0].id")


@pytest.mark.parametrize("bad", ["macd", "PRICE", "level", ""])
def test_unknown_category_rejected(bad):
    data = stored()
    data["facts"][0]["category"] = bad
    rejected(data, "evidence.facts[0].category")


@pytest.mark.parametrize("change, path", [
    (lambda d: d.update(symbol="BTC\x00USDT"), "evidence.symbol"),
    (lambda d: d["facts"][0].update(statement="Last\x00close"), "evidence.facts[0].statement"),
    (lambda d: d["facts"][0].update(source="can\x00dles"), "evidence.facts[0].source"),
    (lambda d: d["known_gaps"].append("gap\x00"), "evidence.known_gaps["),
    (lambda d: d["facts"][0]["values"].update({"cl\x00ose": 1.0}), "evidence.facts[0].values"),
    (lambda d: d["parameters"].update({"rsi\x00": 14}), "evidence.parameters"),
])
def test_nul_characters_rejected(change, path):
    data = stored()
    change(data)
    message = rejected(data, path)
    assert "NUL" in message and "\x00" not in message


@pytest.mark.parametrize("field", ["symbol", "exchange", "market_type", "interval"])
@pytest.mark.parametrize("bad", ["", 1, None])
def test_bad_market_strings_rejected(field, bad):
    data = stored()
    data[field] = bad
    rejected(data, f"evidence.{field}")


@pytest.mark.parametrize("bad, path", [
    ("No funding data.", "evidence.known_gaps: expected a list"),
    ([1], "evidence.known_gaps[0]"),
    ([""], "evidence.known_gaps[0]: must not be empty"),
    ([None], "evidence.known_gaps[0]"),
])
def test_bad_known_gaps_rejected(bad, path):
    data = stored()
    data["known_gaps"] = bad
    rejected(data, path)


@pytest.mark.parametrize("bad, path", [
    ([1.0], "evidence.facts[0].values: expected an object"),
    ({"": 1.0}, "evidence.facts[0].values: keys must be non-empty strings"),
    (None, "evidence.facts[0].values: expected an object"),
])
def test_bad_values_structure_rejected(bad, path):
    data = stored()
    data["facts"][0]["values"] = bad
    rejected(data, path)


def test_parameters_must_be_an_object():
    data = stored()
    data["parameters"] = [14, 20]
    rejected(data, "evidence.parameters: expected an object")


@pytest.mark.parametrize("bad", [None, [], "evidence"])
def test_evidence_must_be_an_object(bad):
    rejected(bad, "evidence: expected an object")


def test_error_messages_do_not_echo_stored_text():
    data = stored()
    data["facts"][0]["category"] = "secret-looking text"
    assert "secret" not in rejected(data, "evidence.facts[0].category")


GROUNDING_STATEMENTS = [
    ("Last close is 61,643.1.", ["F1"]),
    ("Resistance near 61900 could cap price.", ["F1"]),
    ("The slow EMA slopes down by 0.77% over 10 bars.", ["F2"]),
    ("Trend is uptrend.", ["F2"]),
    ("The EMA structure is bullish.", ["F2"]),
    ("RSI at 39.81 sits above the oversold threshold of 30.", ["F3"]),
    ("Volume is 44% of average.", ["F5", "F6"]),
    ("The bullish divergence at bars 87 and 92 is a bullish signal against the downtrend.",
     ["F2", "F6"]),
    ("MACD shows a bullish crossover.", ["F3"]),
    ("As of 2026-11-20 the classified trend is a downtrend.", ["F2"]),
]


@pytest.mark.parametrize("statement, ids", GROUNDING_STATEMENTS)
def test_grounding_is_identical_on_the_reconstructed_pack(statement, ids):
    rebuilt = evidence_from_dict(json.loads(json.dumps(evidence_to_dict(DOWN))))
    assert claim_issues(rebuilt, statement, ids) == claim_issues(DOWN, statement, ids)


def test_grounding_is_identical_for_a_generated_pack():
    original = report().evidence
    rebuilt = evidence_from_dict(json.loads(json.dumps(evidence_to_dict(original))))
    trend = next(f for f in original.facts if f.category == "trend")
    answer = Interpretation.model_validate({
        "summary": f"See {trend.id}.",
        "interpretations": [{"statement": "The market is in an uptrend near 123.45.",
                             "supporting_fact_ids": [trend.id], "confidence": "low"}],
        "uncertainties": ["A single exchange was analysed."]})
    assert grounding_issues(answer, rebuilt) == grounding_issues(answer, original)
