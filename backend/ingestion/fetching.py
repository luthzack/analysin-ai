"""Paged candle range fetching over any ExchangeAdapter (no database access)."""

import logging
from dataclasses import dataclass, field
from datetime import datetime

from backend.core.errors import ExternalServiceError, ValidationError
from backend.exchanges.base import ExchangeAdapter, MarketType
from backend.market.candles import Candle, Gap, dedupe_candles, find_gaps
from backend.market.intervals import ensure_utc, floor_time, interval_delta

logger = logging.getLogger(__name__)


@dataclass
class FetchResult:
    candles: list[Candle]
    gaps: list[Gap] = field(default_factory=list)
    requests: int = 0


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

    Pages forward using the adapter's per-request limit. Results are validated
    by the adapter, de-duplicated (closed candles win) and sorted. Missing
    candles inside the range are reported as gaps rather than silently ignored;
    an exchange may legitimately have gaps (listing date, maintenance).
    """
    delta = interval_delta(interval)
    first = floor_time(ensure_utc(start), interval)
    last = floor_time(ensure_utc(end), interval)
    if last < first:
        raise ValidationError("end precedes start")

    page_size = adapter.max_candles_per_request(market_type)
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
        page = [c for c in page if first <= c.open_time <= last]
        if not page:
            break  # nothing more available in range (e.g. before listing / after now)
        collected.extend(page)
        next_cursor = max(c.open_time for c in page) + delta
        if next_cursor <= cursor:  # defensive: never loop on a non-advancing page
            break
        cursor = next_cursor

    candles = dedupe_candles(collected)
    gaps = find_gaps([c.open_time for c in candles], interval, first, last)
    if gaps:
        logger.info(
            "Fetched %s %s %s with %d gap(s)",
            adapter.name, native_symbol, interval, len(gaps),
            extra={"missing_candles": sum(g.count for g in gaps)},
        )
    return FetchResult(candles=candles, gaps=gaps, requests=requests)
