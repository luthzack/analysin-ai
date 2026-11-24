"""Vision extraction foundation (Phase 1): schema, provider contract, normalization,
Gemini settings. Fake providers only: no network, no database, no .env values."""

import json
import math

import pytest
from pydantic import SecretStr
from pydantic import ValidationError as PydanticValidationError

from backend.ai.schema import Interpretation
from backend.core.config import MAX_GEMINI_TIMEOUT_SECONDS, Settings
from backend.core.errors import ExternalServiceError, RateLimitedError
from backend.vision import normalize
from backend.vision.config import GeminiNotConfiguredError, gemini_config
from backend.vision.normalize import market_candidate
from backend.vision.provider import (
    INSTRUCTIONS,
    MANUAL_FALLBACK,
    PROMPT_VERSION,
    VisionInputError,
    VisionOutputError,
    VisionProviderError,
    VisionProviderNotAllowedError,
    classify_failure,
    extract_chart,
    parse_extraction,
)
from backend.vision.schema import VisionExtraction, extraction_json_schema

UNKNOWN = {"value": None, "confidence": 0.0}


def reply(**overrides):
    data = {
        "status": "chart_detected",
        "symbol": {"displayed": "BTC/USDT", "normalized": "BTC/USDT", "confidence": 0.95},
        "exchange": {"value": "Binance", "confidence": 0.9},
        "market_type": {"value": "Spot", "confidence": 0.6},
        "timeframe": {"value": "4H", "confidence": 0.9},
        "chart_title": {"value": "Bitcoin / TetherUS", "confidence": 0.8},
        "chart_type": {"value": "candlestick", "confidence": 0.99},
        "indicators": [{"name": "RSI 14", "confidence": 0.8}, {"name": "EMA", "confidence": 0.7}],
        "uncertainties": ["Exchange read from a small watermark."],
        "unreadable_fields": [],
    }
    data.update(overrides)
    return data


def parse(**overrides):
    return VisionExtraction.model_validate(reply(**overrides))


def rejected(**overrides):
    with pytest.raises(PydanticValidationError) as error:
        parse(**overrides)
    return str(error.value)


# --- schema --------------------------------------------------------------------------------

def test_full_extraction_is_valid():
    extraction = parse()
    assert extraction.symbol.displayed == "BTC/USDT"
    assert [i.name for i in extraction.indicators] == ["RSI 14", "EMA"]


def test_schema_is_separate_from_interpretation_and_evidence():
    assert not issubclass(VisionExtraction, Interpretation)
    names = set(VisionExtraction.model_fields)
    assert names.isdisjoint({"facts", "evidence", "rsi", "ema", "atr", "price", "volume",
                             "support", "resistance", "interpretations", "scenarios"})


@pytest.mark.parametrize("extra", [
    {"rsi": 70.1}, {"price": 97000}, {"support": [1, 2]}, {"facts": []}, {"signal": "buy"},
])
def test_unknown_top_level_fields_are_rejected(extra):
    assert "Extra inputs are not permitted" in rejected(**extra)


@pytest.mark.parametrize("field, value", [
    ("exchange", {"value": "Binance", "confidence": 0.9, "rsi": 1}),
    ("symbol", {"displayed": "BTCUSDT", "confidence": 0.9, "price": 1}),
    ("indicators", [{"name": "RSI", "confidence": 0.5, "value": 70}]),
])
def test_unknown_nested_fields_are_rejected(field, value):
    assert "Extra inputs are not permitted" in rejected(**{field: value})


def test_explicit_unknowns_are_valid():
    extraction = parse(exchange=UNKNOWN, market_type=UNKNOWN, timeframe=UNKNOWN,
                       chart_title=UNKNOWN, chart_type=UNKNOWN, indicators=[],
                       unreadable_fields=["timeframe"])
    assert extraction.exchange.value is None and not extraction.exchange.known


def test_missing_required_fields_are_rejected():
    data = reply()
    del data["exchange"]
    with pytest.raises(PydanticValidationError, match="exchange"):
        VisionExtraction.model_validate(data)
    with pytest.raises(PydanticValidationError, match="value"):
        parse(timeframe={"confidence": 0.0})  # unknown must be an explicit null


def test_unknown_value_must_have_zero_confidence():
    assert "confidence 0" in rejected(exchange={"value": None, "confidence": 0.4})
    assert "confidence 0" in rejected(symbol={"displayed": None, "confidence": 0.1})


@pytest.mark.parametrize("confidence", [0.0, 1.0, 0.5, 1, 0])
def test_confidence_bounds_accepted(confidence):
    assert parse(exchange={"value": "Binance", "confidence": confidence})


@pytest.mark.parametrize("confidence", [-0.01, 1.01, 2, math.inf, math.nan, "0.5", True, None])
def test_confidence_outside_bounds_or_wrong_type_rejected(confidence):
    rejected(exchange={"value": "Binance", "confidence": confidence})


def test_confidence_from_json_nan_is_rejected():
    raw = json.dumps(reply()).replace('"confidence": 0.9', '"confidence": NaN', 1)
    with pytest.raises(VisionOutputError):
        parse_extraction(raw)


@pytest.mark.parametrize("status", ["not_chart", "unreadable"])
def test_non_chart_status_requires_every_field_unknown(status):
    assert VisionExtraction.unknown(status).status == status
    assert "must not report chart fields" in rejected(status=status)


@pytest.mark.parametrize("status", ["detected", "CHART_DETECTED", "", None])
def test_invalid_status_rejected(status):
    rejected(status=status)


def test_unreadable_field_must_be_unknown():
    assert "unreadable" in rejected(unreadable_fields=["exchange"])
    assert "unreadable" in rejected(unreadable_fields=["indicators"])
    assert "repeat" in rejected(exchange=UNKNOWN, unreadable_fields=["exchange", "exchange"])
    rejected(unreadable_fields=["rsi"])


@pytest.mark.parametrize("name", ["RSI 71.3", "RSI (14) 70.25", "Volume 12%", "EMA 1,234.5"])
def test_indicator_values_are_rejected(name):
    assert "must not contain values" in rejected(indicators=[{"name": name, "confidence": 0.5}])


@pytest.mark.parametrize("name", ["RSI", "RSI 14", "EMA 20", "MACD (12, 26, 9)", "Bollinger Bands"])
def test_indicator_names_with_parameters_are_accepted(name):
    assert parse(indicators=[{"name": name, "confidence": 0.5}]).indicators[0].name == name


def test_chart_type_is_a_closed_set():
    rejected(chart_type={"value": "renko-ish", "confidence": 0.5})


@pytest.mark.parametrize("override", [
    {"chart_title": {"value": "BTC\x00", "confidence": 0.5}},
    {"chart_title": {"value": "", "confidence": 0.5}},
    {"chart_title": {"value": "x" * 121, "confidence": 0.5}},
    {"symbol": {"displayed": None, "normalized": "BTC/USDT", "confidence": 0.0}},
    {"indicators": [{"name": "RSI", "confidence": 0.5}] * 21},
    {"uncertainties": ["bad\nline"]},
])
def test_malformed_values_are_rejected(override):
    rejected(**override)


def test_json_schema_forbids_additional_properties():
    schema = extraction_json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) >= {"status", "symbol", "exchange", "timeframe"}


# --- provider contract -----------------------------------------------------------------

class FakeProvider:
    def __init__(self, raw=None, raises=None, name="gemini", model="fake-model"):
        self.raw = json.dumps(reply()) if raw is None else raw
        self.raises, self.name, self.model, self.calls = raises, name, model, []

    def extract_json(self, image, media_type, instructions, json_schema):
        self.calls.append((image, media_type, instructions, json_schema))
        if self.raises:
            raise self.raises
        return self.raw


def test_provider_receives_image_media_type_instructions_and_schema():
    provider = FakeProvider()
    result = extract_chart(provider, b"\x89PNG...", "image/png")
    assert isinstance(result.extraction, VisionExtraction)
    assert (result.provider, result.model, result.prompt_version) == (
        "gemini", "fake-model", PROMPT_VERSION)
    (image, media_type, instructions, schema), = provider.calls
    assert (image, media_type) == (b"\x89PNG...", "image/png")
    assert instructions == INSTRUCTIONS and schema == extraction_json_schema()


@pytest.mark.parametrize("raw", ["not json", "{}", json.dumps(reply(rsi=70)), "[]", 42, None])
def test_malformed_provider_output_is_a_classified_error(raw):
    provider = FakeProvider(raw=raw) if raw is not None else FakeProvider()
    if raw is None:
        provider.raw = None
    with pytest.raises(VisionOutputError) as error:
        extract_chart(provider, b"img", "image/jpeg")
    assert error.value.code == "vision_output_invalid"
    assert classify_failure(error.value).retryable is False


@pytest.mark.parametrize("media_type, image", [
    ("image/gif", b"x"), ("image/svg+xml", b"x"), ("application/pdf", b"x"), ("", b"x"),
    ("image/png", b""), ("image/png", "text"),
])
def test_invalid_input_is_rejected_before_the_provider(media_type, image):
    provider = FakeProvider()
    with pytest.raises(VisionInputError):
        extract_chart(provider, image, media_type)
    assert provider.calls == []


@pytest.mark.parametrize("name", ["openai", "anthropic", "Claude-vision", "gpt-4o"])
def test_paid_providers_are_never_invoked(name):
    provider = FakeProvider(name=name)
    with pytest.raises(VisionProviderNotAllowedError):
        extract_chart(provider, b"img", "image/png")
    assert provider.calls == []


def test_upstream_errors_keep_the_existing_classification():
    limited = RateLimitedError("quota", service="gemini", status_code=429, retry_after=30)
    for error, code, retryable in [
        (limited, "upstream_rate_limited", True),
        (ExternalServiceError("down", service="gemini", status_code=503),
         "upstream_unavailable", True),
        (ExternalServiceError("bad key", service="gemini", status_code=403),
         "upstream_rejected", False),
        (TimeoutError("slow"), "upstream_unavailable", True),
    ]:
        with pytest.raises(type(error)):
            extract_chart(FakeProvider(raises=error), b"img", "image/png")
        failure = classify_failure(error)
        assert (failure.error_code, failure.retryable) == (code, retryable)


def test_unexpected_provider_exception_is_wrapped_without_its_text():
    secret = "token=abc123"
    with pytest.raises(VisionProviderError) as error:
        extract_chart(FakeProvider(raises=KeyError(secret)), b"img", "image/png")
    assert secret not in str(error.value) and error.value.__cause__ is None
    assert classify_failure(error.value).error_code == "vision_provider_error"
    assert secret not in classify_failure(KeyError(secret)).message


def test_manual_entry_is_the_only_fallback():
    assert MANUAL_FALLBACK == "manual_entry"
    manual = VisionExtraction.unknown("unreadable", uncertainties=["Entered manually."])
    candidate = market_candidate(manual)
    assert candidate.issues == ("unreadable",) and not candidate.is_complete


# --- normalization ---------------------------------------------------------------------

def candidate(symbol="BTC/USDT", exchange="Binance", market="Spot", timeframe="4H",
              normalized=None):
    def text(value):
        return {"value": value, "confidence": 0.8 if value is not None else 0.0}
    return market_candidate(parse(
        symbol={"displayed": symbol, "normalized": normalized,
                "confidence": 0.9 if symbol is not None else 0.0},
        exchange=text(exchange), market_type=text(market), timeframe=text(timeframe)))


@pytest.mark.parametrize("symbol, exchange, expected", [
    ("BTC/USDT", "Binance", "BTCUSDT"),
    ("BTC-USDT", "OKX", "BTC-USDT"),
    ("BTC/USDT", "OKX", "BTC-USDT"),
    ("btc_usdt", "Bybit", "BTCUSDT"),
    ("BTC / USDT", "BYBIT", "BTCUSDT"),
    ("BINANCE:BTCUSDT", "Binance", "BTCUSDT"),
    ("BTCUSDT", "Bybit", "BTCUSDT"),
    ("ETH/BTC", "OKEx", "ETH-BTC"),
])
def test_symbol_normalization(symbol, exchange, expected):
    result = candidate(symbol=symbol, exchange=exchange)
    assert result.symbol == expected and result.issues == ()
    assert result.is_complete and result.confirmed is False


def test_normalized_symbols_pass_the_job_payload_rules():
    from backend.jobs.payload import AnalysisJobRequest
    for symbol, exchange in [("BTC/USDT", "Binance"), ("BTC-USDT", "OKX")]:
        result = candidate(symbol=symbol, exchange=exchange)
        AnalysisJobRequest.model_validate({"exchange": result.exchange, "symbol": result.symbol,
                                           "interval": result.interval})


def test_unsplittable_symbol_is_not_guessed_for_okx():
    result = candidate(symbol="BTCUSDT", exchange="OKX")
    assert result.symbol is None and "symbol_not_valid_for_exchange" in result.issues
    assert (result.base, result.quote) == (None, None)


@pytest.mark.parametrize("symbol", ["BTCUSDT.P", "BTC/USDT/X", "₿/USDT", "A", "X:Y:Z",
                                    "BTC/" + "U" * 16, "B" * 21])
def test_unsupported_symbols(symbol):
    result = candidate(symbol=symbol)
    assert result.symbol is None and "unsupported_symbol" in result.issues


def test_disagreeing_symbol_readings_give_no_symbol():
    result = candidate(symbol="BTC/USDT", normalized="ETH/USDT")
    assert result.symbol is None and "symbol_readings_disagree" in result.issues


@pytest.mark.parametrize("exchange, issue", [
    ("Coinbase", "unsupported_exchange"), ("Kraken", "unsupported_exchange"),
    ("TradingView", "unsupported_exchange"), (None, "exchange_unknown"),
])
def test_unknown_or_unsupported_exchange_is_not_guessed(exchange, issue):
    result = candidate(exchange=exchange)
    assert result.exchange is None and result.symbol is None and issue in result.issues
    assert (result.base, result.quote) == ("BTC", "USDT")  # the pair is still shown


@pytest.mark.parametrize("market, expected, issue", [
    ("Spot", "SPOT", None), ("SPOT", "SPOT", None),
    ("Perpetual", None, "unsupported_market_type"), ("Futures", None, "unsupported_market_type"),
    ("whatever", None, "market_type_unrecognised"), (None, None, "market_type_unknown"),
])
def test_market_type_is_never_assumed(market, expected, issue):
    result = candidate(market=market)
    assert result.market_type == expected
    assert (issue in result.issues) if issue else result.issues == ()


@pytest.mark.parametrize("timeframe, expected", [
    ("4H", "4h"), ("4h", "4h"), ("15m", "15m"), ("1D", "1d"), ("D", "1d"), ("W", "1w"),
    ("1W", "1w"), ("2 hours", "2h"), ("30 min", "30m"), ("12h", "12h"),
])
def test_timeframe_normalization(timeframe, expected):
    assert candidate(timeframe=timeframe).interval == expected


@pytest.mark.parametrize("timeframe, exchange, issue", [
    ("1M", "Binance", "timeframe_ambiguous"), ("15", "Binance", "timeframe_ambiguous"),
    ("H", "Binance", "timeframe_ambiguous"), ("3d", "Binance", "unsupported_timeframe"),
    ("45m", "Binance", "unsupported_timeframe"), ("1 fortnight", "Binance",
                                                  "timeframe_unrecognised"),
    ("8h", "OKX", "timeframe_not_supported_by_exchange"), (None, "Binance", "timeframe_unknown"),
])
def test_unsupported_or_missing_timeframe_is_not_guessed(timeframe, exchange, issue):
    symbol = "BTC-USDT" if exchange == "OKX" else "BTC/USDT"
    result = candidate(symbol=symbol, exchange=exchange, timeframe=timeframe)
    assert result.interval is None and issue in result.issues


def test_8h_is_kept_for_binance():
    assert candidate(timeframe="8h").interval == "8h"


def test_candidate_carries_confidences_and_is_never_confirmed():
    result = candidate()
    assert result.confidence == {"symbol": 0.9, "exchange": 0.8, "market_type": 0.8,
                                 "timeframe": 0.8}
    with pytest.raises(AttributeError):
        result.confirmed = True  # frozen


@pytest.mark.parametrize("status", ["not_chart", "unreadable"])
def test_non_chart_gives_an_empty_candidate(status):
    result = market_candidate(VisionExtraction.unknown(status))
    assert (result.exchange, result.symbol, result.interval) == (None, None, None)
    assert result.issues == (status,)


def test_normalization_is_deterministic():
    assert candidate() == candidate()
    assert normalize.SUPPORTED_EXCHANGES == ("BINANCE", "BYBIT", "OKX")


# --- Gemini settings -------------------------------------------------------------------

GEMINI_VARS = ("GEMINI_ENABLED", "GEMINI_API_KEY", "GEMINI_MODEL", "GEMINI_TIMEOUT_SECONDS",
               "GEMINI_MAX_REQUESTS_PER_DAY")


@pytest.fixture
def clean_env(monkeypatch):
    for name in GEMINI_VARS:
        monkeypatch.delenv(name, raising=False)


def make_settings(**values):
    return Settings(_env_file=None, DATABASE_URL="postgresql://u@h/db_test", **values)


def test_gemini_is_disabled_by_default(clean_env):
    settings = make_settings()
    assert settings.GEMINI_ENABLED is False and settings.GEMINI_API_KEY is None
    assert settings.GEMINI_MODEL == ""
    with pytest.raises(GeminiNotConfiguredError, match="GEMINI_ENABLED") as error:
        gemini_config(settings)
    assert error.value.code == "vision_provider_unavailable"


def test_enabled_requires_key_model_and_allowance(clean_env):
    with pytest.raises(GeminiNotConfiguredError, match="GEMINI_API_KEY"):
        gemini_config(make_settings(GEMINI_ENABLED=True, GEMINI_MODEL="m"))
    with pytest.raises(GeminiNotConfiguredError, match="GEMINI_API_KEY"):
        gemini_config(make_settings(GEMINI_ENABLED=True, GEMINI_API_KEY="  ",
                                    GEMINI_MODEL="m"))
    with pytest.raises(GeminiNotConfiguredError, match="GEMINI_MODEL"):
        gemini_config(make_settings(GEMINI_ENABLED=True, GEMINI_API_KEY="k"))
    with pytest.raises(GeminiNotConfiguredError, match="GEMINI_MAX_REQUESTS_PER_DAY"):
        gemini_config(make_settings(GEMINI_ENABLED=True, GEMINI_API_KEY="k", GEMINI_MODEL="m",
                                    GEMINI_MAX_REQUESTS_PER_DAY=0))


def test_enabled_settings_from_the_environment(clean_env, monkeypatch):
    monkeypatch.setenv("GEMINI_ENABLED", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key-not-a-secret")
    monkeypatch.setenv("GEMINI_MODEL", "fake-model")
    monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", "12.5")
    config = gemini_config(make_settings())
    assert (config.model, config.timeout_seconds, config.max_requests_per_day) == (
        "fake-model", 12.5, 100)
    assert config.api_key_value() == "fake-key-not-a-secret"


def test_api_key_is_never_exposed(clean_env):
    secret = "fake-key-not-a-secret-123"
    settings = make_settings(GEMINI_ENABLED=True, GEMINI_API_KEY=secret, GEMINI_MODEL="m")
    assert isinstance(settings.GEMINI_API_KEY, SecretStr)
    config = gemini_config(settings)
    for text in (repr(settings), str(settings), settings.model_dump_json(), repr(config),
                 str(config), str(settings.model_dump())):
        assert secret not in text
    with pytest.raises(GeminiNotConfiguredError) as error:
        gemini_config(make_settings(GEMINI_API_KEY=secret, GEMINI_MODEL="m"))
    assert secret not in str(error.value)


@pytest.mark.parametrize("values", [
    {"GEMINI_TIMEOUT_SECONDS": 0}, {"GEMINI_TIMEOUT_SECONDS": -1},
    {"GEMINI_TIMEOUT_SECONDS": MAX_GEMINI_TIMEOUT_SECONDS + 1},
    {"GEMINI_MAX_REQUESTS_PER_DAY": -1}, {"GEMINI_MAX_REQUESTS_PER_DAY": 100_001},
    {"GEMINI_MODEL": "m" * 101},
])
def test_gemini_settings_are_bounded(clean_env, values):
    with pytest.raises(PydanticValidationError):
        make_settings(**values)


def test_no_paid_provider_settings_are_used_by_vision():
    import backend.vision.config as vision_config
    import backend.vision.provider as vision_provider
    source = open(vision_config.__file__).read() + open(vision_provider.__file__).read()
    assert "OPENAI_API_KEY" not in source and "ANTHROPIC_API_KEY" not in source
