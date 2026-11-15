"""Shared fakes for ingestion tests (no network, no database)."""

from datetime import datetime, timedelta

from backend.exchanges.base import MarketType, PaginationMode
from backend.market.candles import Candle


class MemoryCandleStore:
    """In-memory CandleStore: the executable specification of the store contract
    (corrections overwrite, closed candles never reopen, idempotent, true rowcount)."""

    def __init__(self, fail_after_upserts: int | None = None):
        self.rows: dict[tuple, Candle] = {}
        self.upsert_calls = 0
        self.fail_after_upserts = fail_after_upserts  # simulate a crash mid-backfill

    def latest_open_time(self, market, interval):
        times = [k[2] for k in self.rows if k[:2] == (market, interval)]
        return max(times, default=None)

    def open_times_between(self, market, interval, start, end):
        keys = (k for k in self.rows if k[:2] == (market, interval))
        return sorted(k[2] for k in keys if start <= k[2] <= end)

    def upsert(self, market, interval, candles):
        if self.fail_after_upserts is not None and self.upsert_calls >= self.fail_after_upserts:
            raise ConnectionError("simulated crash")
        self.upsert_calls += 1
        changed = 0
        for c in candles:
            key = (market, interval, c.open_time)
            old = self.rows.get(key)
            if old is not None and old.is_closed and not c.is_closed:
                continue  # contract: never reopen a closed candle
            if old != c:
                self.rows[key] = c
                changed += 1
        return changed


class Venue:
    """Fake exchange implementing one PaginationMode exactly as documented.

    NEXT_AVAILABLE: earliest `limit` candles with open_time in [start, end].
    FIXED_WINDOW: candles in [start, start + (limit-1)*interval] ∩ [.., end],
    returned newest-first like Bybit/OKX. `overreach` returns that many extra
    candles beyond the window to test that the paging loop ignores them.
    """

    name = "FAKE"

    def __init__(self, pagination, available, *, page=24, step=timedelta(hours=1),
                 overreach=0):
        self.pagination = pagination
        self.data = {c.open_time: c for c in available}
        self.page = page
        self.step = step
        self.overreach = overreach
        self.starts: list[datetime] = []

    def supported_market_types(self):
        return frozenset({MarketType.SPOT})

    def max_candles_per_request(self, market_type):
        return self.page

    def fetch_instruments(self, market_type):
        return []

    def fetch_candles(self, market_type, symbol, interval, start, end=None, limit=None):
        self.starts.append(start)
        times = sorted(t for t in self.data if t >= start and (end is None or t <= end))
        if self.pagination is PaginationMode.NEXT_AVAILABLE:
            return [self.data[t] for t in times[:limit]]
        window_end = start + self.step * (limit - 1 + self.overreach)
        return [self.data[t] for t in reversed(times) if t <= window_end]
