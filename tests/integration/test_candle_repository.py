"""Ported from scripts/test_candle_repository.py, plus additional coverage."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from backend.database.repositories.candle_repository import (
    get_candles,
    get_latest_candle,
    upsert_candles,
)

pytestmark = pytest.mark.integration

T0 = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
KEY = dict(exchange="BINANCE", market_type="SPOT", symbol="TESTUSDT", interval="1m")


def make_candle(open_time, close="105", is_closed=True, **overrides):
    candle = {
        **KEY,
        "open_time": open_time,
        "close_time": open_time + timedelta(seconds=59, microseconds=999000),
        "open": Decimal("100"),
        "high": Decimal("110"),
        "low": Decimal("95"),
        "close": Decimal(close),
        "base_volume": Decimal("12.5"),
        "quote_volume": Decimal("1250"),
        "trade_count": 100,
        "is_closed": is_closed,
    }
    candle.update(overrides)
    return candle


def fetch(db_session, **kwargs):
    return get_candles(db_session, **KEY, **kwargs)


def test_bulk_insert(db_session):
    batch = [make_candle(T0), make_candle(T0 + timedelta(minutes=1))]
    assert upsert_candles(db_session, batch) == 2
    assert len(fetch(db_session)) == 2


def test_empty_batch(db_session):
    assert upsert_candles(db_session, []) == 0


def test_upsert_corrects_existing_candle(db_session):
    upsert_candles(db_session, [make_candle(T0, close="105")])
    upsert_candles(db_session, [make_candle(T0, close="108", base_volume=Decimal("20"))])

    [candle] = fetch(db_session)
    assert candle.close == Decimal("108")
    assert candle.base_volume == Decimal("20")


def test_results_in_chronological_order(db_session):
    times = [T0 + timedelta(minutes=m) for m in (2, 0, 1)]
    upsert_candles(db_session, [make_candle(t) for t in times])

    assert [c.open_time for c in fetch(db_session)] == sorted(times)


def test_time_range_filter_is_inclusive(db_session):
    times = [T0 + timedelta(minutes=m) for m in range(5)]
    upsert_candles(db_session, [make_candle(t) for t in times])

    result = fetch(db_session, start_time=times[1], end_time=times[3])
    assert [c.open_time for c in result] == times[1:4]


def test_limit(db_session):
    upsert_candles(db_session, [make_candle(T0 + timedelta(minutes=m)) for m in range(5)])
    assert len(fetch(db_session, limit=3)) == 3


@pytest.mark.parametrize("limit", [0, -1])
def test_invalid_limit_rejected(db_session, limit):
    with pytest.raises(ValueError):
        fetch(db_session, limit=limit)


def test_latest_candle(db_session):
    upsert_candles(db_session, [make_candle(T0), make_candle(T0 + timedelta(minutes=1))])
    assert get_latest_candle(db_session, **KEY).open_time == T0 + timedelta(minutes=1)


def test_latest_candle_none_when_empty(db_session):
    assert get_latest_candle(db_session, **KEY) is None


def test_identity_isolates_exchanges_and_market_types(db_session):
    upsert_candles(
        db_session,
        [
            make_candle(T0),
            make_candle(T0, exchange="BYBIT", close="200"),
            make_candle(T0, market_type="PERP_LINEAR", close="300"),
        ],
    )

    [binance_spot] = fetch(db_session)
    assert binance_spot.close == Decimal("105")


# --- Upsert correctness (audit finding H5, fixed in T2.5) --------------------


def test_duplicate_keys_within_one_batch(db_session):
    upsert_candles(db_session, [make_candle(T0, close="105"), make_candle(T0, close="106")])
    [candle] = fetch(db_session)
    assert candle.close == Decimal("106")


def test_closed_candle_is_not_reopened(db_session):
    upsert_candles(db_session, [make_candle(T0, is_closed=True)])
    upsert_candles(db_session, [make_candle(T0, is_closed=False, close="99")])
    [candle] = fetch(db_session)
    assert candle.is_closed is True
    assert candle.close == Decimal("105")  # open snapshot did not overwrite values


def test_open_candle_is_closed_and_closed_candle_can_be_corrected(db_session):
    upsert_candles(db_session, [make_candle(T0, is_closed=False, close="101")])
    assert upsert_candles(db_session, [make_candle(T0, is_closed=True, close="102")]) == 1
    assert upsert_candles(db_session, [make_candle(T0, is_closed=True, close="103")]) == 1
    [candle] = fetch(db_session)
    assert candle.is_closed is True and candle.close == Decimal("103")


def test_rowcount_counts_only_inserted_or_changed_rows(db_session):
    batch = [make_candle(T0 + timedelta(minutes=m)) for m in range(3)]
    assert upsert_candles(db_session, batch) == 3
    assert upsert_candles(db_session, batch) == 0  # identical data: no-op
    batch[1] = make_candle(T0 + timedelta(minutes=1), close="109")
    assert upsert_candles(db_session, batch) == 1


def test_large_batch_beyond_parameter_limit(db_session):
    n = 10_000  # 140,000 parameters if sent as one statement
    batch = [make_candle(T0 + timedelta(minutes=m)) for m in range(n)]
    assert upsert_candles(db_session, batch) == n
    assert len(fetch(db_session)) == n
