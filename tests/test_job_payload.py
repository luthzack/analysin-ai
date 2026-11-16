"""T6.1: strict analysis-job request validation and canonical payload (no database)."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError as PydanticValidationError

from backend.database.models.job import JOB_CHECKS
from backend.exchanges import binance, bybit, okx
from backend.exchanges.registry import supported_intervals
from backend.jobs.payload import (
    IDEMPOTENCY_KEY_PATTERN,
    AnalysisJobRequest,
    IdempotencyKeyRequiredError,
    InvalidIdempotencyKeyError,
    canonical_payload,
    validate_idempotency_key,
)
from backend.market.intervals import INTERVALS

BASE = {"exchange": "BINANCE", "symbol": "BTCUSDT", "interval": "1h"}


def parse(**overrides):
    return AnalysisJobRequest.model_validate({**BASE, **overrides})


def rejected(**overrides):
    with pytest.raises(PydanticValidationError) as error:
        parse(**overrides)
    return str(error.value)


def test_minimal_request_gives_the_canonical_payload_with_defaults():
    assert canonical_payload(parse()) == {
        "schema_version": 1, "exchange": "BINANCE", "market_type": "SPOT",
        "symbol": "BTCUSDT", "interval": "1h", "lookback": 300, "until": None,
        "include_open": False,
    }


def test_json_input_is_validated_the_same_way():
    request = AnalysisJobRequest.model_validate_json(
        '{"exchange": "OKX", "symbol": "BTC-USDT", "interval": "4h", "lookback": 60,'
        ' "until": "2026-01-01T00:00:00Z"}')
    assert canonical_payload(request)["until"] == "2026-01-01T00:00:00.000000Z"


def test_unknown_fields_are_rejected():
    assert "extra_forbidden" in rejected(priority=1)
    assert "extra_forbidden" in rejected(schema_version=1)  # set by the server only


@pytest.mark.parametrize("field, value", [
    ("lookback", "300"), ("lookback", 300.0), ("lookback", True),
    ("include_open", "false"), ("include_open", 0),
    ("symbol", 123), ("interval", 1), ("until", 1767225600), ("until", "yesterday"),
])
def test_wrong_types_are_rejected_not_coerced(field, value):
    rejected(**{field: value})


@pytest.mark.parametrize("exchange", ["binance", "Bybit", "KRAKEN", "", None])
def test_only_exact_upper_case_exchange_names(exchange):
    rejected(exchange=exchange)


@pytest.mark.parametrize("market_type", ["PERP_LINEAR", "PERP_INVERSE", "FUTURE", "SWAP", "spot"])
def test_spot_only(market_type):
    rejected(market_type=market_type)


def test_explicit_spot_equals_the_default():
    assert canonical_payload(parse(market_type="SPOT")) == canonical_payload(parse())


@pytest.mark.parametrize("exchange, symbol", [
    ("BINANCE", "BTCUSDT"), ("BINANCE", "1000SATSUSDT"), ("BYBIT", "ETHUSDC"),
    ("OKX", "BTC-USDT"), ("OKX", "ETH-USDC"),
])
def test_valid_native_symbols(exchange, symbol):
    assert parse(exchange=exchange, symbol=symbol).symbol == symbol


@pytest.mark.parametrize("exchange, symbol", [
    ("BINANCE", "btcusdt"), ("BINANCE", "BtcUSDT"), ("BINANCE", "BTC-USDT"),
    ("BINANCE", " BTCUSDT"), ("BINANCE", "BTCUSDT\n"), ("BINANCE", "B"), ("BINANCE", "A" * 21),
    ("BYBIT", "btcusdt"), ("BYBIT", "BTC/USDT"),
    ("OKX", "BTCUSDT"), ("OKX", "btc-usdt"), ("OKX", "BTC-USDT-SWAP"), ("OKX", "-USDT"),
    ("OKX", "A" * 16 + "-USDT"),
])
def test_invalid_or_lower_case_symbols_are_rejected(exchange, symbol):
    rejected(exchange=exchange, symbol=symbol)


def test_interval_sets_come_from_the_adapters():
    assert supported_intervals("BINANCE") == binance.SUPPORTED_INTERVALS == frozenset(INTERVALS)
    assert supported_intervals("BYBIT") == bybit.SUPPORTED_INTERVALS
    assert supported_intervals("OKX") == okx.SUPPORTED_INTERVALS
    assert "8h" not in bybit.SUPPORTED_INTERVALS and "8h" not in okx.SUPPORTED_INTERVALS


@pytest.mark.parametrize("exchange, symbol", [("BYBIT", "BTCUSDT"), ("OKX", "BTC-USDT")])
def test_8h_is_rejected_for_bybit_and_okx(exchange, symbol):
    assert "not supported by" in rejected(exchange=exchange, symbol=symbol, interval="8h")


def test_8h_is_accepted_for_binance():
    assert parse(interval="8h").interval == "8h"


@pytest.mark.parametrize("interval", ["7m", "1M", "3d", "1H", "", "1h "])
def test_unsupported_intervals_are_rejected(interval):
    rejected(interval=interval)


@pytest.mark.parametrize("exchange, symbol", [
    ("BINANCE", "BTCUSDT"), ("BYBIT", "BTCUSDT"), ("OKX", "BTC-USDT")])
def test_every_adapter_interval_is_accepted(exchange, symbol):
    for interval in supported_intervals(exchange):
        parse(exchange=exchange, symbol=symbol, interval=interval)


@pytest.mark.parametrize("lookback", [60, 1000, 300])
def test_lookback_bounds_accepted(lookback):
    assert parse(lookback=lookback).lookback == lookback


@pytest.mark.parametrize("lookback", [59, 1001, 0, -1])
def test_lookback_outside_bounds_rejected(lookback):
    rejected(lookback=lookback)


def test_naive_until_is_rejected():
    assert "time zone" in rejected(until="2026-01-01T00:00:00")
    assert "time zone" in rejected(until=datetime(2026, 1, 1))


def test_future_until_is_rejected():
    assert "future" in rejected(until=(datetime.now(UTC) + timedelta(minutes=5)).isoformat())


@pytest.mark.parametrize("until", [
    "0001-01-01T00:30:00+01:00",  # UTC conversion underflows datetime.min
    "9999-12-31T23:59:59-01:00",  # UTC conversion overflows datetime.max
    datetime(1, 1, 1, 0, 30, tzinfo=timezone(timedelta(hours=1))),
    datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-1))),
])
def test_out_of_range_until_is_a_validation_error_not_overflow(until):
    assert "outside the supported datetime range" in rejected(until=until)


def test_out_of_range_until_is_a_validation_error_in_json_too():
    with pytest.raises(PydanticValidationError, match="outside the supported datetime range"):
        AnalysisJobRequest.model_validate_json(
            '{"exchange": "BINANCE", "symbol": "BTCUSDT", "interval": "1h",'
            ' "until": "9999-12-31T23:59:59-01:00"}')


@pytest.mark.parametrize("until", ["2008-12-31T23:59:59.999999Z", "2009-01-01T06:59:59+07:00",
                                   "0005-01-01T00:00:00Z"])
def test_until_before_the_lower_bound_is_rejected(until):
    assert "before 2009-01-01T00:00:00Z" in rejected(until=until)


@pytest.mark.parametrize("until", ["2009-01-01T00:00:00Z", "2009-01-01T07:00:00+07:00",
                                   "2008-12-31T19:00:00-05:00"])
def test_until_at_the_lower_bound_is_accepted(until):
    assert canonical_payload(parse(until=until))["until"] == "2009-01-01T00:00:00.000000Z"


def test_normal_aware_until_is_accepted_and_canonicalised():
    assert canonical_payload(parse(until="2024-06-15T12:34:56.5+02:00"))["until"] == (
        "2024-06-15T10:34:56.500000Z")


def test_equivalent_offsets_give_identical_canonical_payloads():
    payloads = [canonical_payload(parse(until=value)) for value in (
        "2026-01-01T00:00:00Z", "2026-01-01T00:00:00+00:00", "2026-01-01T07:00:00+07:00",
        "2025-12-31T19:00:00-05:00", datetime(2026, 1, 1, tzinfo=UTC))]
    assert all(p == payloads[0] for p in payloads)
    assert payloads[0]["until"] == "2026-01-01T00:00:00.000000Z"


def test_until_keeps_fixed_microsecond_precision():
    payload = canonical_payload(parse(until="2026-01-01T00:00:00.123+00:00"))
    assert payload["until"] == "2026-01-01T00:00:00.123000Z"


def test_include_open_with_until_is_rejected():
    assert "include_open" in rejected(include_open=True, until="2026-01-01T00:00:00Z")


def test_include_open_alone_and_until_alone_are_accepted():
    assert canonical_payload(parse(include_open=True))["include_open"] is True
    assert canonical_payload(parse(until="2026-01-01T00:00:00Z"))["include_open"] is False


# --- idempotency key -----------------------------------------------------------------

@pytest.mark.parametrize("key", ["a", "A" * 100, "order-42", "uipath:run.7_x", "0.1:2-3_4"])
def test_valid_idempotency_keys(key):
    assert validate_idempotency_key(key) == key


@pytest.mark.parametrize("key", [None, ""])
def test_missing_idempotency_key(key):
    with pytest.raises(IdempotencyKeyRequiredError):
        validate_idempotency_key(key)


@pytest.mark.parametrize("key", ["A" * 101, "has space", "slash/x", "abc\n", "ünïcode", "a;b"])
def test_invalid_idempotency_keys(key):
    with pytest.raises(InvalidIdempotencyKeyError):
        validate_idempotency_key(key)


def test_key_pattern_matches_the_database_check():
    assert f"'^{IDEMPOTENCY_KEY_PATTERN.pattern}$'" in JOB_CHECKS["ck_jobs_idempotency_key_format"]
