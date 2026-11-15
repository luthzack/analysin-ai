"""Regression tests for ingestion bugs B1-B3 (post-session audit, 2026-11-14).

B1: backfill skipped older missing history when newer candles were stored.
B2: fixed-window paging stopped at the first empty window (e.g. pre-listing).
B3: an outage longer than one window dropped all later candles.

Also: argument validation of chunk_candles / reconcile_candles (no stalled or
partial ingestion) and repair_gaps bounded by the current candle (2026-11-15).
"""

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from _ingestion_fakes import MemoryCandleStore, Venue
from backend.core.errors import ExternalServiceError, ValidationError
from backend.exchanges.base import ExchangeAdapter, MarketType, PaginationMode
from backend.ingestion.fetching import fetch_candle_range
from backend.ingestion.sync import (
    IngestionResult,
    MarketRef,
    _ingest_range,
    backfill,
    repair_gaps,
    sync_latest,
)
from backend.market.candles import Candle

T0 = datetime(2026, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)
MARKET = MarketRef("FAKE", MarketType.SPOT, "BTCUSDT")
NEXT, FIXED = PaginationMode.NEXT_AVAILABLE, PaginationMode.FIXED_WINDOW
BOTH = pytest.mark.parametrize("mode", [NEXT, FIXED])


def candle(hour, close="105"):
    t = T0 + hour * H
    return Candle(t, t + H - timedelta(milliseconds=1), Decimal("100"), Decimal("110"),
                  Decimal("95"), Decimal(close), Decimal("1"), Decimal("100"), None, True)


def series(hours, missing=()):
    missing = set(missing)
    return [candle(h) for h in range(hours) if h not in missing]


def at(hour):
    return lambda: T0 + hour * H + timedelta(minutes=30)


def stored_hours(store, lo=0, hi=10_000):
    return [int((t - T0) / H) for t in store.open_times_between(MARKET, "1h", T0 + lo * H,
                                                                T0 + hi * H)]


def ranges(result):
    return [(int((r.first_missing - T0) / H), int((r.last_missing - T0) / H))
            for r in result.fetched_ranges]


def gaps(gap_list):
    return [(int((g.first_missing - T0) / H), g.count) for g in gap_list]


def seed(store, hours):
    store.upsert(MARKET, "1h", [candle(h) for h in hours])


# --- B1: backfill fills every missing range inside [start, end] -------------

@BOTH
def test_b1_newer_candles_stored_older_history_missing(mode):
    venue, store = Venue(mode, series(200)), MemoryCandleStore()
    seed(store, range(100, 200))
    result = backfill(venue, store, MARKET, "1h", T0, end=T0 + 99 * H, now=at(199))
    assert stored_hours(store, 0, 99) == list(range(100))
    assert result.fetched == 100 and result.written == 100
    assert ranges(result) == [(0, 99)]
    assert result.exchange_gaps == [] and result.unavailable_before is None


@BOTH
def test_b1_candles_stored_in_the_middle(mode):
    venue, store = Venue(mode, series(100)), MemoryCandleStore()
    seed(store, range(40, 60))
    result = backfill(venue, store, MARKET, "1h", T0, end=T0 + 99 * H, now=at(99))
    assert stored_hours(store) == list(range(100))
    # 59 is the latest stored candle in range and is re-checked with the tail
    assert ranges(result) == [(0, 39), (59, 99)]
    assert result.written == 80


@BOTH
def test_b1_multiple_separated_missing_ranges(mode):
    venue, store = Venue(mode, series(100)), MemoryCandleStore()
    for block in (range(10, 20), range(30, 40), range(50, 60)):
        seed(store, block)
    result = backfill(venue, store, MARKET, "1h", T0, end=T0 + 99 * H, now=at(99))
    assert stored_hours(store) == list(range(100))
    assert ranges(result) == [(0, 9), (20, 29), (40, 49), (59, 99)]
    assert result.written == 70


@BOTH
def test_b1_fully_populated_range_only_rechecks_latest(mode):
    venue, store = Venue(mode, series(100)), MemoryCandleStore()
    seed(store, range(100))
    result = backfill(venue, store, MARKET, "1h", T0, now=at(99))
    assert ranges(result) == [(99, 99)] and result.written == 0
    assert "already stored" in result.note


@BOTH
def test_b1_interrupted_backfill_resumes_without_duplicates(mode):
    venue = Venue(mode, series(300))
    store = MemoryCandleStore(fail_after_upserts=2)
    with pytest.raises(ConnectionError):
        backfill(venue, store, MARKET, "1h", T0, now=at(299), chunk_candles=50)
    assert stored_hours(store) == list(range(100))  # two chunks were persisted

    store.fail_after_upserts = None
    resumed = backfill(venue, store, MARKET, "1h", T0, now=at(299), chunk_candles=50)
    assert stored_hours(store) == list(range(300))
    assert ranges(resumed) == [(99, 299)]  # nothing before the last persisted candle
    assert resumed.written == 200  # 99 is unchanged, so not rewritten


# --- B2: fixed-window paging continues through empty windows ----------------

def test_b2_backfill_starting_before_listing():
    venue, store = Venue(FIXED, series(300, missing=range(100))), MemoryCandleStore()
    result = backfill(venue, store, MARKET, "1h", T0, now=at(299))
    assert stored_hours(store) == list(range(100, 300))
    assert result.exchange_gaps == []  # pre-listing is not missing market data
    assert gaps([result.unavailable_before]) == [(0, 100)]


def test_b2_empty_windows_then_data():
    venue = Venue(FIXED, series(200, missing=range(72)), page=24)  # windows 0-2 empty
    result = fetch_candle_range(venue, MarketType.SPOT, "X", "1h", T0, T0 + 199 * H)
    assert len(result.candles) == 128 and result.gaps == []
    assert gaps([result.leading_empty]) == [(0, 72)] and result.trailing_empty is None


def test_b2_entirely_empty_range_is_bounded():
    venue = Venue(FIXED, [], page=24)
    result = fetch_candle_range(venue, MarketType.SPOT, "X", "1h", T0, T0 + 99 * H)
    assert result.candles == [] and result.gaps == []
    assert gaps([result.leading_empty]) == [(0, 100)]
    assert result.requests == math.ceil(100 / 24)


def test_b2_cursor_boundaries():
    venue = Venue(FIXED, series(100), page=24)
    result = fetch_candle_range(venue, MarketType.SPOT, "X", "1h", T0, T0 + 99 * H)
    assert [int((s - T0) / H) for s in venue.starts] == [0, 24, 48, 72, 96]
    assert [int((c.open_time - T0) / H) for c in result.candles] == list(range(100))


def test_b2_overreaching_adapter_produces_no_duplicates_or_out_of_range():
    venue = Venue(FIXED, series(120), page=24, overreach=5)
    result = fetch_candle_range(venue, MarketType.SPOT, "X", "1h", T0 + 10 * H, T0 + 99 * H)
    hours = [int((c.open_time - T0) / H) for c in result.candles]
    assert hours == list(range(10, 100))  # sorted, unique, within [start, end]


def test_b2_request_count_is_exactly_ceil_range_over_window():
    for n, page in ((1, 24), (24, 24), (25, 24), (1000, 100)):
        venue = Venue(FIXED, series(n), page=page)
        result = fetch_candle_range(venue, MarketType.SPOT, "X", "1h", T0, T0 + (n - 1) * H)
        assert result.requests == math.ceil(n / page), (n, page)


# --- B3: outages do not drop later data -------------------------------------

def test_b3_outage_shorter_than_window():
    venue, store = Venue(FIXED, series(300, missing=range(150, 155))), MemoryCandleStore()
    result = backfill(venue, store, MARKET, "1h", T0, now=at(299))
    assert len(stored_hours(store)) == 295
    assert gaps(result.exchange_gaps) == [(150, 5)]


def test_b3_outage_longer_than_window():
    venue, store = Venue(FIXED, series(300, missing=range(150, 180))), MemoryCandleStore()
    result = backfill(venue, store, MARKET, "1h", T0, now=at(299))
    assert len(stored_hours(store)) == 270
    assert gaps(result.exchange_gaps) == [(150, 30)]
    assert result.unavailable_after is None


def test_b3_multiple_outages():
    missing = [*range(30, 60), *range(100, 150), *range(200, 201)]
    venue, store = Venue(FIXED, series(300, missing=missing)), MemoryCandleStore()
    result = backfill(venue, store, MARKET, "1h", T0, now=at(299))
    assert len(stored_hours(store)) == 300 - len(missing)
    assert gaps(result.exchange_gaps) == [(30, 30), (100, 50), (200, 1)]


def test_b3_recovery_after_outage_in_order_and_via_sync_and_repair():
    venue, store = Venue(FIXED, series(200, missing=range(120, 170))), MemoryCandleStore()
    backfill(venue, store, MARKET, "1h", T0, end=T0 + 110 * H, now=at(199))
    synced = sync_latest(venue, store, MARKET, "1h", now=at(199))
    assert stored_hours(store, 170, 199) == list(range(170, 200))
    assert gaps(synced.exchange_gaps) == [(120, 50)]

    venue.data.update({c.open_time: c for c in series(200)[120:170]})  # exchange backfills
    repaired = repair_gaps(venue, store, MARKET, "1h", T0, T0 + 199 * H)
    assert stored_hours(store) == list(range(200)) and repaired.exchange_gaps == []
    assert ranges(repaired) == [(120, 169)]


def test_b3_binance_next_available_control_case():
    missing = [*range(0, 100), *range(150, 180)]
    venue, store = Venue(NEXT, series(300, missing=missing), page=24), MemoryCandleStore()
    result = backfill(venue, store, MARKET, "1h", T0, now=at(299))
    assert len(stored_hours(store)) == 170
    assert gaps(result.exchange_gaps) == [(150, 30)]
    assert gaps([result.unavailable_before]) == [(0, 100)]
    assert result.requests < math.ceil(300 / 24)  # skips empty periods without requests


# --- termination and contract ------------------------------------------------

class StuckAdapter(Venue):
    """Pathological adapter that always returns the same stale candle."""

    def fetch_candles(self, market_type, symbol, interval, start, end=None, limit=None):
        self.starts.append(start)
        return [candle(0)]


@BOTH
def test_pathological_adapter_terminates(mode):
    venue = StuckAdapter(mode, [])
    result = fetch_candle_range(venue, MarketType.SPOT, "X", "1h", T0 + 5 * H, T0 + 500 * H,
                                max_requests=1_000)
    assert result.candles == []  # the stale candle is outside the range
    assert result.requests <= math.ceil(496 / 24)


def test_request_budget_still_enforced_for_fixed_windows():
    with pytest.raises(ExternalServiceError):
        fetch_candle_range(Venue(FIXED, [], page=24), MarketType.SPOT, "X", "1h",
                           T0, T0 + 999 * H, max_requests=5)


def test_real_adapters_declare_their_pagination():
    from backend.exchanges.binance import BinanceAdapter
    from backend.exchanges.bybit import BybitAdapter
    from backend.exchanges.okx import OkxAdapter

    assert BinanceAdapter.pagination is NEXT
    assert BybitAdapter.pagination is FIXED
    assert OkxAdapter.pagination is FIXED
    assert isinstance(Venue(FIXED, []), ExchangeAdapter)


# --- chunk_candles validation: the chunk loop can never stall or reverse ------

BAD_CHUNKS = pytest.mark.parametrize("chunk", [0, -1, -5_000, True, False, 2.5, "10", None])


@BAD_CHUNKS
def test_ingest_range_rejects_invalid_chunk_size(chunk):
    venue, store = Venue(FIXED, series(10)), MemoryCandleStore()
    with pytest.raises(ValidationError):
        _ingest_range(venue, store, MARKET, "1h", T0, T0 + 9 * H,
                      IngestionResult(MARKET, "1h"), chunk)
    assert venue.starts == [] and store.upsert_calls == 0


@BAD_CHUNKS
def test_backfill_rejects_invalid_chunk_size(chunk):
    venue, store = Venue(NEXT, series(10)), MemoryCandleStore()
    with pytest.raises(ValidationError):
        backfill(venue, store, MARKET, "1h", T0, now=at(9), chunk_candles=chunk)
    assert venue.starts == []


@BAD_CHUNKS
def test_sync_latest_rejects_invalid_chunk_size_even_without_stored_candles(chunk):
    venue = Venue(NEXT, series(10))
    with pytest.raises(ValidationError):  # empty store: would otherwise return early
        sync_latest(venue, MemoryCandleStore(), MARKET, "1h", now=at(9), chunk_candles=chunk)
    store = MemoryCandleStore()
    seed(store, range(5))
    with pytest.raises(ValidationError):
        sync_latest(venue, store, MARKET, "1h", now=at(9), chunk_candles=chunk)
    assert venue.starts == []


@BAD_CHUNKS
def test_repair_gaps_rejects_invalid_chunk_size_even_without_gaps(chunk):
    venue, store = Venue(FIXED, series(10)), MemoryCandleStore()
    seed(store, range(10))  # no gaps: would otherwise never reach _ingest_range
    with pytest.raises(ValidationError):
        repair_gaps(venue, store, MARKET, "1h", T0, T0 + 9 * H, chunk_candles=chunk)
    assert venue.starts == []


@BOTH
def test_chunk_size_one_still_ingests_every_candle(mode):
    venue, store = Venue(mode, series(5)), MemoryCandleStore()
    result = backfill(venue, store, MARKET, "1h", T0, now=at(4), chunk_candles=1)
    assert stored_hours(store) == list(range(5)) and store.upsert_calls == 5
    assert result.fetched == 5


# --- reconcile_candles validation: rejected before any read, fetch or write ---

class SpyStore(MemoryCandleStore):
    """MemoryCandleStore that records every read and write."""

    def __init__(self):
        super().__init__()
        self.calls: list[str] = []

    def latest_open_time(self, market, interval):
        self.calls.append("latest_open_time")
        return super().latest_open_time(market, interval)

    def open_times_between(self, market, interval, start, end):
        self.calls.append("open_times_between")
        return super().open_times_between(market, interval, start, end)

    def upsert(self, market, interval, candles):
        self.calls.append("upsert")
        return super().upsert(market, interval, candles)


@pytest.mark.parametrize("reconcile", [0, -1, True, False, 2.5, "3", None])
def test_sync_latest_rejects_invalid_reconcile_candles_before_any_io(reconcile):
    venue, store = Venue(FIXED, series(10)), SpyStore()
    seed(store, range(5))
    store.calls.clear()
    with pytest.raises(ValidationError, match="reconcile_candles"):
        sync_latest(venue, store, MARKET, "1h", now=at(9), reconcile_candles=reconcile)
    assert store.calls == [] and venue.starts == []
    assert stored_hours(store) == list(range(5))  # no partial ingestion


def test_sync_latest_valid_reconcile_candles_unchanged():
    venue, store = Venue(FIXED, series(10)), MemoryCandleStore()
    seed(store, range(5))
    result = sync_latest(venue, store, MARKET, "1h", now=at(9), reconcile_candles=2)
    assert ranges(result) == [(3, 9)] and stored_hours(store) == list(range(10))


# --- repair_gaps is bounded by the current candle --------------------------

@BOTH
def test_repair_gaps_future_end_capped_at_current_candle(mode):
    venue, store = Venue(mode, series(10)), MemoryCandleStore()
    seed(store, range(5))
    result = repair_gaps(venue, store, MARKET, "1h", T0, T0 + 1000 * H, now=at(9))
    assert result.end == T0 + 9 * H and ranges(result) == [(5, 9)]
    assert all(s <= T0 + 9 * H for s in venue.starts)  # no future windows requested
    assert result.requests == 1
    assert result.unavailable_after is None and result.exchange_gaps == []
    assert stored_hours(store) == list(range(10))


def test_repair_gaps_end_inside_current_interval_includes_current_candle():
    venue, store = Venue(FIXED, series(10)), MemoryCandleStore()
    seed(store, range(8))
    result = repair_gaps(venue, store, MARKET, "1h", T0, T0 + 9 * H + timedelta(minutes=45),
                         now=at(9))
    assert result.end == T0 + 9 * H and ranges(result) == [(8, 9)]


def test_repair_gaps_historical_end_unchanged():
    venue, store = Venue(FIXED, series(10)), MemoryCandleStore()
    seed(store, [0, 1, 4])
    result = repair_gaps(venue, store, MARKET, "1h", T0, T0 + 6 * H, now=at(9))
    assert result.end == T0 + 6 * H and ranges(result) == [(2, 3), (5, 6)]
    assert stored_hours(store) == list(range(7))


def test_repair_gaps_range_entirely_in_future_is_a_noop():
    venue, store = Venue(FIXED, series(10)), SpyStore()
    result = repair_gaps(venue, store, MARKET, "1h", T0 + 20 * H, T0 + 30 * H, now=at(9))
    assert venue.starts == [] and store.calls == []
    assert result.start is None and result.end is None and result.fetched_ranges == []
    assert result.unavailable_after is None and "future" in result.note


def test_repair_gaps_end_before_start_still_rejected():
    with pytest.raises(ValidationError):
        repair_gaps(Venue(FIXED, []), MemoryCandleStore(), MARKET, "1h", T0 + 5 * H, T0,
                    now=at(9))
