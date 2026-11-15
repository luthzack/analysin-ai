"""Paged candle range fetching over any ExchangeAdapter (no database access)."""

import logging
from dataclasses import dataclass, field
from datetime import datetime

from backend.core.errors import ExternalServiceError, ValidationError
from backend.exchanges.base import ExchangeAdapter, MarketType, PaginationMode
from backend.market.candles import Candle, Gap, classify_gaps, dedupe_candles
from backend.market.intervals import ensure_utc, floor_time, interval_delta

logger = logging.getLogger(__name__)


@dataclass
class FetchResult:
    """Candles fetched for a range, plus what is missing and how sure we are.

    `gaps` lists only internal gaps (available candles on both sides), which are
    evidence of missing exchange data. Empty stretches before the first and after
    the last available candle are reported separately, because they usually mean
    "not listed yet" / "no data published yet", not missing data.
    """

    candles: list[Candle]
    gaps: list[Gap] = field(default_factory=list)
    requests: int = 0
    leading_empty: Gap | None = None
    trailing_empty: Gap | None = None


def fetch_candle_range(
    adapter: ExchangeAdapter,
    market_type: MarketType,
    native_symbol: str,
    interval: str,
    start: datetime,
    end: datetime,
    *,
    max_requests: int = 10_000,
) -> FetchResult:
    """Fetch all candles with open_time in [floor(start), floor(end)].

    Paging follows the adapter's PaginationMode:
    - NEXT_AVAILABLE: the cursor moves to just after the newest candle returned;
      an empty page ends the range (the adapter has nothing more up to `end`).
    - FIXED_WINDOW: the cursor always moves forward by exactly one window
      (`page_size` intervals), whether or not the window held candles, so empty
      windows (pre-listing, outages) never end paging early. The number of
      requests is ceil(range / window), bounded and known in advance.
    Results are de-duplicated (closed candles win) and sorted.
    """
    delta = interval_delta(interval)
    first = floor_time(ensure_utc(start), interval)
    last = floor_time(ensure_utc(end), interval)
    if last < first:
        raise ValidationError("end precedes start")
    if max_requests < 1:
        raise ValidationError("max_requests must be >= 1")

    mode = PaginationMode(adapter.pagination)
    page_size = adapter.max_candles_per_request(market_type)
    if page_size < 1:
        raise ValidationError(f"{adapter.name} reported a page size below 1")
    collected: list[Candle] = []
    cursor = first
    requests = 0

    while cursor <= last:
        if requests >= max_requests:
            raise ExternalServiceError(
                f"Exceeded {max_requests} requests fetching {native_symbol} {interval}",
                service=adapter.name,
            )
        page = adapter.fetch_candles(
            market_type, native_symbol, interval, cursor, end=last, limit=page_size
        )
        requests += 1

        if mode is PaginationMode.FIXED_WINDOW:
            window_last = min(last, cursor + delta * (page_size - 1))
            collected.extend(c for c in page if cursor <= c.open_time <= window_last)
            next_cursor = window_last + delta
        else:
            page = [c for c in page if cursor <= c.open_time <= last]
            if not page:
                break  # nothing at or after the cursor up to `last`
            collected.extend(page)
            next_cursor = max(c.open_time for c in page) + delta

        if next_cursor <= cursor:  # defensive: the cursor must always advance
            raise ExternalServiceError(
                f"{adapter.name} pagination did not advance at {cursor.isoformat()}",
                service=adapter.name,
            )
        cursor = next_cursor

    candles = dedupe_candles(collected)
    report = classify_gaps([c.open_time for c in candles], interval, first, last)
    if report.internal:
        logger.info(
            "Fetched %s %s %s with %d internal gap(s)",
            adapter.name, native_symbol, interval, len(report.internal),
            extra={"missing_candles": sum(g.count for g in report.internal)},
        )
    return FetchResult(candles=candles, gaps=report.internal, requests=requests,
                       leading_empty=report.leading, trailing_empty=report.trailing)
