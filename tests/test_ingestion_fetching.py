from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from backend.core.errors import ExternalServiceError, ValidationError
from backend.exchanges.base import MarketType, PaginationMode
from backend.ingestion.fetching import fetch_candle_range
from backend.market.candles import Candle

T0 = datetime(2026, 1, 1, tzinfo=UTC)
MIN = timedelta(minutes=1)


def c(t, closed=True):
    return Candle(t, t + MIN - timedelta(milliseconds=1), Decimal(1), Decimal(2), Decimal(1),
                  Decimal(1), Decimal(0), Decimal(0), 0, closed)


class FakeAdapter:
    """In-memory adapter: serves `available` candles like an exchange would."""

    name = "FAKE"
    pagination = PaginationMode.NEXT_AVAILABLE

    def __init__(self, available, page_size=3, overlap=0):
        self.available = sorted(available, key=lambda x: x.open_time)
        self.page_size = page_size
        self.overlap = overlap  # re-send the last N candles of the previous page
        self.calls = []

    def supported_market_types(self):
        return frozenset({MarketType.SPOT})

    def max_candles_per_request(self, market_type):
        return self.page_size

    def fetch_instruments(self, market_type):
        return []

    def fetch_candles(self, market_type, native_symbol, interval, start, end=None, limit=None):
        self.calls.append(start)
        start = start - self.overlap * MIN
        rows = [x for x in self.available
                if x.open_time >= start and (end is None or x.open_time <= end)]
        return rows[:limit]


def times(result):
    return [x.open_time for x in result.candles]


def test_pages_through_full_range():
    adapter = FakeAdapter([c(T0 + i * MIN) for i in range(10)], page_size=3)
    result = fetch_candle_range(adapter, MarketType.SPOT, "X", "1m", T0, T0 + 9 * MIN)
    assert times(result) == [T0 + i * MIN for i in range(10)]
    assert result.gaps == []
    assert result.requests == 4


def test_unaligned_bounds_are_floored():
    adapter = FakeAdapter([c(T0 + i * MIN) for i in range(3)])
    result = fetch_candle_range(adapter, MarketType.SPOT, "X", "1m",
                                T0 + timedelta(seconds=10), T0 + 2 * MIN + timedelta(seconds=59))
    assert len(result.candles) == 3


def test_overlapping_pages_are_deduplicated():
    adapter = FakeAdapter([c(T0 + i * MIN) for i in range(8)], page_size=3, overlap=1)
    result = fetch_candle_range(adapter, MarketType.SPOT, "X", "1m", T0, T0 + 7 * MIN)
    assert times(result) == [T0 + i * MIN for i in range(8)]


def test_exchange_gap_is_reported_not_hidden():
    available = [c(T0 + i * MIN) for i in (0, 1, 2, 5, 6)]
    adapter = FakeAdapter(available, page_size=2)
    result = fetch_candle_range(adapter, MarketType.SPOT, "X", "1m", T0, T0 + 6 * MIN)
    assert len(result.candles) == 5
    assert [(g.first_missing, g.count) for g in result.gaps] == [(T0 + 3 * MIN, 2)]


def test_range_beyond_available_data_stops_and_reports_trailing_gap():
    adapter = FakeAdapter([c(T0 + i * MIN) for i in range(3)], page_size=10)
    result = fetch_candle_range(adapter, MarketType.SPOT, "X", "1m", T0, T0 + 5 * MIN)
    assert result.requests == 2  # second request returns nothing -> stop
    assert result.gaps == []  # no evidence of missing data inside the available range
    assert result.trailing_empty.count == 3 and result.trailing_empty.first_missing == T0 + 3 * MIN


def test_request_budget_enforced():
    adapter = FakeAdapter([c(T0 + i * MIN) for i in range(10)], page_size=1)
    with pytest.raises(ExternalServiceError):
        fetch_candle_range(adapter, MarketType.SPOT, "X", "1m", T0, T0 + 9 * MIN, max_requests=3)


def test_end_before_start_rejected():
    with pytest.raises(ValidationError):
        fetch_candle_range(FakeAdapter([]), MarketType.SPOT, "X", "1m", T0 + MIN, T0)
