"""Ingestion orchestration against an in-memory CandleStore.

MemoryCandleStore implements the CandleStore contract and doubles as an
executable specification for the PostgreSQL store (T5.3).
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from backend.core.errors import ValidationError
from backend.exchanges.base import MarketType
from backend.ingestion.sync import MarketRef, backfill, repair_gaps, sync_latest
from backend.market.candles import Candle

T0 = datetime(2026, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)
MARKET = MarketRef("FAKE", MarketType.SPOT, "BTCUSDT")


def candle(t, close="105", closed=True):
    return Candle(t, t + H - timedelta(milliseconds=1), Decimal("100"), Decimal("110"),
                  Decimal("95"), Decimal(close), Decimal("1"), Decimal("100"), None, closed)


class MemoryCandleStore:
    def __init__(self):
        self.rows: dict[tuple, Candle] = {}
        self.upsert_calls = 0

    def latest_open_time(self, market, interval):
        times = [k[2] for k in self.rows if k[:2] == (market, interval)]
        return max(times, default=None)

    def open_times_between(self, market, interval, start, end):
        keys = (k for k in self.rows if k[:2] == (market, interval))
        return sorted(k[2] for k in keys if start <= k[2] <= end)

    def upsert(self, market, interval, candles):
        self.upsert_calls += 1
        changed = 0
        for c in candles:
            key = (market, interval, c.open_time)
            old = self.rows.get(key)
            new = c
            if old is not None and old.is_closed and not c.is_closed:
                continue  # contract: never reopen a closed candle
            if old != new:
                self.rows[key] = new
                changed += 1
        return changed


class Exchange:
    """Fake adapter whose data can change over time (corrections, new candles)."""

    name = "FAKE"

    def __init__(self, hours, page=24, now_hour=None, missing=()):
        self.data = {T0 + i * H: candle(T0 + i * H) for i in range(hours) if i not in missing}
        self.page = page
        self.calls = 0
        if now_hour is not None:  # the candle at now_hour is still open
            t = T0 + now_hour * H
            if t in self.data:
                self.data[t] = candle(t, closed=False)

    def supported_market_types(self):
        return frozenset({MarketType.SPOT})

    def max_candles_per_request(self, market_type):
        return self.page

    def fetch_instruments(self, market_type):
        return []

    def fetch_candles(self, market_type, symbol, interval, start, end=None, limit=None):
        self.calls += 1
        rows = [self.data[t] for t in sorted(self.data) if t >= start and (end is None or t <= end)]
        return rows[:limit]


def clock(hour):
    return lambda: T0 + hour * H + timedelta(minutes=30)


# --- backfill ----------------------------------------------------------------

def test_backfill_loads_history_in_chunks_and_is_idempotent():
    ex, store = Exchange(100, now_hour=99), MemoryCandleStore()
    first = backfill(ex, store, MARKET, "1h", T0, now=clock(99), chunk_candles=30)
    assert first.fetched == 100 and first.written == 100
    assert store.upsert_calls == 4  # written per chunk, not at the end
    assert first.exchange_gaps == []

    again = backfill(ex, store, MARKET, "1h", T0, now=clock(99), chunk_candles=30)
    assert again.written == 0 and "resumed" in again.note
    assert again.start == T0 + 99 * H  # only the latest candle is re-fetched
    assert len(store.rows) == 100


def test_backfill_resumes_after_interruption():
    ex, store = Exchange(100), MemoryCandleStore()
    backfill(ex, store, MARKET, "1h", T0, end=T0 + 39 * H, now=clock(99))
    resumed = backfill(ex, store, MARKET, "1h", T0, now=clock(99))
    assert resumed.start == T0 + 39 * H
    assert len(store.rows) == 100


def test_backfill_reports_exchange_gaps_and_never_exceeds_now():
    ex, store = Exchange(200, missing=(10, 11)), MemoryCandleStore()
    result = backfill(ex, store, MARKET, "1h", T0, now=clock(49))
    assert result.end == T0 + 49 * H
    assert max(store.open_times_between(MARKET, "1h", T0, T0 + 500 * H)) == T0 + 49 * H
    assert [(g.first_missing, g.count) for g in result.exchange_gaps] == [(T0 + 10 * H, 2)]


def test_backfill_future_start_is_noop():
    result = backfill(Exchange(10), MemoryCandleStore(), MARKET, "1h", T0 + 50 * H, now=clock(5))
    assert result.fetched == 0 and result.note


# --- incremental sync --------------------------------------------------------

def test_sync_closes_open_candle_and_picks_up_corrections_and_new_data():
    ex, store = Exchange(50, now_hour=49), MemoryCandleStore()
    backfill(ex, store, MARKET, "1h", T0, now=clock(49))
    assert store.rows[(MARKET, "1h", T0 + 49 * H)].is_closed is False

    # Time passes: candle 49 closes, a correction lands on 48, candles 50-51 appear.
    ex.data[T0 + 49 * H] = candle(T0 + 49 * H, close="107")
    ex.data[T0 + 48 * H] = candle(T0 + 48 * H, close="104")
    for i in (50, 51):
        ex.data[T0 + i * H] = candle(T0 + i * H)

    result = sync_latest(ex, store, MARKET, "1h", now=clock(51), reconcile_candles=2)
    assert result.start == T0 + 48 * H
    assert store.rows[(MARKET, "1h", T0 + 49 * H)].is_closed is True
    assert store.rows[(MARKET, "1h", T0 + 48 * H)].close == Decimal("104")
    assert store.latest_open_time(MARKET, "1h") == T0 + 51 * H
    assert result.written == 4


def test_sync_never_reopens_closed_candle():
    ex, store = Exchange(10), MemoryCandleStore()
    backfill(ex, store, MARKET, "1h", T0, now=clock(9))
    ex.data[T0 + 9 * H] = candle(T0 + 9 * H, close="999", closed=False)  # stale snapshot
    sync_latest(ex, store, MARKET, "1h", now=clock(9))
    stored = store.rows[(MARKET, "1h", T0 + 9 * H)]
    assert stored.is_closed is True and stored.close == Decimal("105")


def test_sync_without_backfill_does_nothing():
    result = sync_latest(Exchange(10), MemoryCandleStore(), MARKET, "1h", now=clock(9))
    assert result.fetched == 0 and "backfill" in result.note


# --- gap repair --------------------------------------------------------------

def test_repair_fetches_only_missing_ranges():
    ex, store = Exchange(60, page=100), MemoryCandleStore()
    store.upsert(MARKET, "1h", [ex.data[T0 + i * H] for i in range(60) if not 20 <= i < 25])
    ex.calls = 0
    result = repair_gaps(ex, store, MARKET, "1h", T0, T0 + 59 * H)
    assert result.written == 5 and len(store.rows) == 60
    assert ex.calls == 1  # one targeted request, not a re-download


def test_repair_reports_gaps_the_exchange_cannot_fill():
    ex, store = Exchange(30, missing=(7,)), MemoryCandleStore()
    backfill(ex, store, MARKET, "1h", T0, now=clock(29))
    result = repair_gaps(ex, store, MARKET, "1h", T0, T0 + 29 * H)
    assert result.written == 0
    assert [(g.first_missing, g.count) for g in result.exchange_gaps] == [(T0 + 7 * H, 1)]


# --- validation --------------------------------------------------------------

def test_adapter_market_mismatch_rejected():
    other = MarketRef("BINANCE", MarketType.SPOT, "BTCUSDT")
    with pytest.raises(ValidationError):
        backfill(Exchange(5), MemoryCandleStore(), other, "1h", T0, now=clock(4))
    perp = MarketRef("FAKE", MarketType.PERP_LINEAR, "BTCUSDT")
    with pytest.raises(ValidationError):
        sync_latest(Exchange(5), MemoryCandleStore(), perp, "1h", now=clock(4))
