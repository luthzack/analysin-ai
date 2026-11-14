"""Candle ingestion orchestration: backfill, incremental sync, gap repair.

Storage-agnostic: works against any CandleStore. The PostgreSQL store
(task T5.3) must honour the same contract as the test store.
"""

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from backend.core.errors import ValidationError
from backend.exchanges.base import ExchangeAdapter, MarketType
from backend.ingestion.fetching import fetch_candle_range
from backend.market.candles import Candle, Gap, find_gaps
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
    market: MarketRef
    interval: str
    start: datetime | None = None  # first open time requested
    end: datetime | None = None  # last open time requested
    fetched: int = 0
    written: int = 0
    requests: int = 0
    exchange_gaps: list[Gap] = field(default_factory=list)  # missing at the exchange
    note: str = ""


Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _check(adapter: ExchangeAdapter, market: MarketRef) -> None:
    if adapter.name != market.exchange:
        raise ValidationError(f"Adapter {adapter.name} cannot serve {market.exchange} markets")
    if market.market_type not in adapter.supported_market_types():
        raise ValidationError(f"{adapter.name} does not support {market.market_type}")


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
    delta = interval_delta(interval)
    cursor = first
    while cursor <= last:
        chunk_end = min(last, cursor + delta * (chunk_candles - 1))
        fetched = fetch_candle_range(
            adapter, market.market_type, market.native_symbol, interval, cursor, chunk_end
        )
        result.fetched += len(fetched.candles)
        result.requests += fetched.requests
        result.exchange_gaps.extend(fetched.gaps)
        if fetched.candles:
            result.written += store.upsert(market, interval, fetched.candles)
        cursor = chunk_end + delta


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
    """Load history from `start` up to `end` (default: the current candle).

    Resumable: if the store already holds candles at or after `start`, fetching
    resumes from the latest stored candle (re-fetching it, as it may have been
    open). Earlier holes are handled by repair_gaps, not by re-downloading.
    """
    _check(adapter, market)
    if chunk_candles < 1:
        raise ValidationError("chunk_candles must be >= 1")
    current = floor_time(ensure_utc(now()), interval)
    first = floor_time(ensure_utc(start), interval)
    last = min(current, floor_time(ensure_utc(end), interval)) if end is not None else current
    result = IngestionResult(market, interval)
    if last < first:
        result.note = "range ends before it starts (or in the future)"
        return result

    latest = store.latest_open_time(market, interval)
    if latest is not None and latest >= first:
        first = min(latest, last)
        result.note = f"resumed from stored candle {first.isoformat()}"

    result.start, result.end = first, last
    _ingest_range(adapter, store, market, interval, first, last, result, chunk_candles)
    logger.info("Backfill %s %s %s: fetched=%d written=%d",
                market.exchange, market.native_symbol, interval, result.fetched, result.written)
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
    if reconcile_candles < 1:
        raise ValidationError("reconcile_candles must be >= 1")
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
    return result


def repair_gaps(
    adapter: ExchangeAdapter,
    store: CandleStore,
    market: MarketRef,
    interval: str,
    start: datetime,
    end: datetime,
    *,
    chunk_candles: int = 5_000,
) -> IngestionResult:
    """Fetch only the candles missing from the store in [start, end].

    Candles the exchange does not have either are reported in exchange_gaps.
    """
    _check(adapter, market)
    first, last = floor_time(ensure_utc(start), interval), floor_time(ensure_utc(end), interval)
    result = IngestionResult(market, interval, start=first, end=last)
    stored = store.open_times_between(market, interval, first, last)
    for gap in find_gaps(stored, interval, first, last):
        _ingest_range(adapter, store, market, interval, gap.first_missing, gap.last_missing,
                      result, chunk_candles)
    return result
