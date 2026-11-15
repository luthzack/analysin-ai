"""Candle ingestion orchestration: backfill, incremental sync, gap repair.

Storage-agnostic: works against any CandleStore. The PostgreSQL implementation
is `PostgresCandleStore` (backend/database/candle_store.py); the in-memory
`MemoryCandleStore` in tests/_ingestion_fakes.py is the executable specification
both must honour.
"""

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

from backend.core.errors import ValidationError
from backend.exchanges.base import ExchangeAdapter, MarketType
from backend.ingestion.fetching import fetch_candle_range
from backend.market.candles import Candle, Gap, classify_gaps, find_gaps
from backend.market.intervals import ensure_utc, floor_time, interval_delta

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MarketRef:
    """Identifies one exchange instrument. The DB store resolves it to an
    exchange_markets row (Phase 3)."""

    exchange: str
    market_type: MarketType
    native_symbol: str


class CandleStore(Protocol):
    """Persistence contract for candles.

    upsert() must:
    - insert new candles and overwrite existing ones with the same open_time
      (corrections to closed candles are allowed);
    - never turn a stored closed candle back into an open one;
    - be idempotent (same input twice -> same stored state);
    - return the number of rows inserted or changed.
    """

    def latest_open_time(self, market: MarketRef, interval: str) -> datetime | None: ...

    def open_times_between(
        self, market: MarketRef, interval: str, start: datetime, end: datetime
    ) -> list[datetime]: ...

    def upsert(self, market: MarketRef, interval: str, candles: Sequence[Candle]) -> int: ...


@dataclass
class IngestionResult:
    """Outcome of one ingestion call.

    Gap fields describe the requested range after ingestion, based on all
    candles stored in it (not only those fetched in this call):
    - exchange_gaps: candles missing between stored candles; the exchange did
      not provide them (evidence of missing data);
    - unavailable_before / unavailable_after: no candles before the first /
      after the last stored one in the range (e.g. not yet listed, delisted, or
      not yet published). These are not treated as missing market data.
    """

    market: MarketRef
    interval: str
    start: datetime | None = None  # first open time of the requested range
    end: datetime | None = None  # last open time of the requested range
    fetched: int = 0
    written: int = 0
    requests: int = 0
    fetched_ranges: list[Gap] = field(default_factory=list)  # ranges requested from the exchange
    exchange_gaps: list[Gap] = field(default_factory=list)
    unavailable_before: Gap | None = None
    unavailable_after: Gap | None = None
    note: str = ""


Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _check(adapter: ExchangeAdapter, market: MarketRef) -> None:
    if adapter.name != market.exchange:
        raise ValidationError(f"Adapter {adapter.name} cannot serve {market.exchange} markets")
    if market.market_type not in adapter.supported_market_types():
        raise ValidationError(f"{adapter.name} does not support {market.market_type}")


def _check_count(name: str, value: int) -> None:
    """Require a candle count that is a real int >= 1.

    Guards chunk_candles (0 or less would stall or reverse the _ingest_range
    cursor) and reconcile_candles (a non-integer would misalign the range).
    bool is rejected explicitly because it is an int subclass.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{name} must be an integer")
    if value < 1:
        raise ValidationError(f"{name} must be >= 1")


def _ingest_range(
    adapter: ExchangeAdapter,
    store: CandleStore,
    market: MarketRef,
    interval: str,
    first: datetime,
    last: datetime,
    result: IngestionResult,
    chunk_candles: int,
) -> None:
    """Fetch [first, last] in chunks, writing each chunk before fetching the next."""
    _check_count("chunk_candles", chunk_candles)
    delta = interval_delta(interval)
    result.fetched_ranges.append(Gap(first, last, int((last - first) / delta) + 1))
    cursor = first
    while cursor <= last:
        chunk_end = min(last, cursor + delta * (chunk_candles - 1))
        fetched = fetch_candle_range(
            adapter, market.market_type, market.native_symbol, interval, cursor, chunk_end
        )
        result.fetched += len(fetched.candles)
        result.requests += fetched.requests
        if fetched.candles:
            result.written += store.upsert(market, interval, fetched.candles)
        cursor = chunk_end + delta


Range = tuple[datetime, datetime]


def _merge_ranges(ranges: list[Range], delta: timedelta) -> list[Range]:
    """Merge overlapping or adjacent [first, last] open-time ranges."""
    merged: list[Range] = []
    for first, last in sorted(ranges):
        if merged and first <= merged[-1][1] + delta:
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    return merged


def _classify_stored(
    store: CandleStore, market: MarketRef, interval: str, result: IngestionResult
) -> None:
    """Fill the gap fields of `result` from what is now stored in its range."""
    if result.start is None or result.end is None:
        return
    stored = store.open_times_between(market, interval, result.start, result.end)
    report = classify_gaps(stored, interval, result.start, result.end)
    result.exchange_gaps = report.internal
    result.unavailable_before = report.leading
    result.unavailable_after = report.trailing


def backfill(
    adapter: ExchangeAdapter,
    store: CandleStore,
    market: MarketRef,
    interval: str,
    start: datetime,
    *,
    end: datetime | None = None,
    now: Clock = _utc_now,
    chunk_candles: int = 5_000,
) -> IngestionResult:
    """Load all candles missing from the store in [start, end] (default end: the
    current candle).

    Only ranges absent from the store are fetched, so existing candles anywhere
    in the range (newer, older, or in the middle) never prevent earlier or later
    history from being loaded, and re-running an interrupted backfill continues
    where it stopped. The latest stored candle in the range is also re-fetched,
    because it is the only one that can still be stored as open. Each chunk is
    written before the next is fetched.
    """
    _check(adapter, market)
    _check_count("chunk_candles", chunk_candles)
    delta = interval_delta(interval)
    current = floor_time(ensure_utc(now()), interval)
    first = floor_time(ensure_utc(start), interval)
    last = min(current, floor_time(ensure_utc(end), interval)) if end is not None else current
    result = IngestionResult(market, interval)
    if last < first:
        result.note = "range ends before it starts (or in the future)"
        return result

    result.start, result.end = first, last
    stored = store.open_times_between(market, interval, first, last)
    missing = find_gaps(stored, interval, first, last)
    ranges: list[Range] = [(g.first_missing, g.last_missing) for g in missing]
    if stored:
        latest = max(stored)
        ranges.append((latest, latest))
    if stored and not missing:
        result.note = "range already stored; re-checked the latest candle only"
    for range_first, range_last in _merge_ranges(ranges, delta):
        _ingest_range(adapter, store, market, interval, range_first, range_last,
                      result, chunk_candles)

    _classify_stored(store, market, interval, result)
    logger.info("Backfill %s %s %s: fetched=%d written=%d ranges=%d",
                market.exchange, market.native_symbol, interval, result.fetched,
                result.written, len(result.fetched_ranges))
    return result


def sync_latest(
    adapter: ExchangeAdapter,
    store: CandleStore,
    market: MarketRef,
    interval: str,
    *,
    now: Clock = _utc_now,
    reconcile_candles: int = 3,
    chunk_candles: int = 5_000,
) -> IngestionResult:
    """Bring a market up to date and reconcile the most recent candles.

    Re-fetches the last `reconcile_candles` stored candles so that a candle
    stored while open is replaced by its closed version, and late exchange
    corrections are picked up. Requires an existing backfill.
    """
    _check(adapter, market)
    _check_count("chunk_candles", chunk_candles)
    _check_count("reconcile_candles", reconcile_candles)
    delta = interval_delta(interval)
    result = IngestionResult(market, interval)
    latest = store.latest_open_time(market, interval)
    if latest is None:
        result.note = "no stored candles; run backfill first"
        return result

    last = floor_time(ensure_utc(now()), interval)
    first = min(latest - delta * (reconcile_candles - 1), last)
    result.start, result.end = first, last
    _ingest_range(adapter, store, market, interval, first, last, result, chunk_candles)
    _classify_stored(store, market, interval, result)
    return result


def repair_gaps(
    adapter: ExchangeAdapter,
    store: CandleStore,
    market: MarketRef,
    interval: str,
    start: datetime,
    end: datetime,
    *,
    now: Clock = _utc_now,
    chunk_candles: int = 5_000,
) -> IngestionResult:
    """Fetch only the candles missing from the store in [start, end].

    As in backfill(), `end` is capped at the current candle: candle windows
    that cannot exist yet are never requested nor reported as unavailable. A
    range entirely in the future is a no-op with a note. Candles the exchange
    cannot provide either are reported in exchange_gaps (between stored
    candles) or unavailable_before / unavailable_after.
    """
    _check(adapter, market)
    _check_count("chunk_candles", chunk_candles)
    first = floor_time(ensure_utc(start), interval)
    requested_last = floor_time(ensure_utc(end), interval)
    if requested_last < first:
        raise ValidationError("Gap range end precedes start")
    last = min(requested_last, floor_time(ensure_utc(now()), interval))
    if last < first:
        result = IngestionResult(market, interval)
        result.note = "range starts in the future; nothing to repair"
        return result
    result = IngestionResult(market, interval, start=first, end=last)
    stored = store.open_times_between(market, interval, first, last)
    for gap in find_gaps(stored, interval, first, last):
        _ingest_range(adapter, store, market, interval, gap.first_missing, gap.last_missing,
                      result, chunk_candles)
    _classify_stored(store, market, interval, result)
    return result
