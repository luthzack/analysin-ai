"""Normalized candle representation, validation, de-duplication and gap detection."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from backend.core.errors import ValidationError
from backend.market.intervals import ensure_utc, interval_delta, is_aligned


@dataclass(frozen=True, slots=True)
class Candle:
    """One OHLCV candle as returned by an exchange, already normalized.

    Prices and volumes are Decimal (never float) to preserve exchange precision.
    `close_time` is the last instant inside the candle (exchange convention:
    open_time + interval - 1 ms).
    """

    open_time: datetime
    close_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    base_volume: Decimal
    quote_volume: Decimal
    trade_count: int | None  # None: the exchange does not report it (e.g. Bybit)
    is_closed: bool


def validate_candle(candle: Candle, interval: str) -> Candle:
    """Raise ValidationError if the candle violates OHLCV or timing invariants."""
    delta = interval_delta(interval)
    open_time = ensure_utc(candle.open_time)
    close_time = ensure_utc(candle.close_time)

    if not is_aligned(open_time, interval):
        raise ValidationError(f"open_time {open_time.isoformat()} is not aligned to {interval}")
    if not (open_time < close_time < open_time + delta):
        raise ValidationError(f"close_time outside candle window at {open_time.isoformat()}")

    prices = (candle.open, candle.high, candle.low, candle.close)
    if any(not isinstance(p, Decimal) or not p.is_finite() for p in prices):
        raise ValidationError(f"Non-finite or non-Decimal price at {open_time.isoformat()}")
    if candle.low <= 0:
        raise ValidationError(f"Non-positive low price at {open_time.isoformat()}")
    if candle.high < max(candle.open, candle.close) or candle.low > min(candle.open, candle.close):
        raise ValidationError(f"OHLC range inconsistent at {open_time.isoformat()}")
    negative_trades = candle.trade_count is not None and candle.trade_count < 0
    if candle.base_volume < 0 or candle.quote_volume < 0 or negative_trades:
        raise ValidationError(f"Negative volume or trade count at {open_time.isoformat()}")

    return candle


def dedupe_candles(candles: Iterable[Candle]) -> list[Candle]:
    """Collapse duplicates by open_time, keeping the most authoritative version.

    A closed candle always wins over an open snapshot; otherwise the later
    occurrence in the input wins (newer data). Output is sorted by open_time.
    """
    chosen: dict[datetime, Candle] = {}
    for candle in candles:
        current = chosen.get(candle.open_time)
        if current is None or candle.is_closed or not current.is_closed:
            chosen[candle.open_time] = candle
    return [chosen[key] for key in sorted(chosen)]


@dataclass(frozen=True, slots=True)
class Gap:
    """Inclusive range of missing candle open times."""

    first_missing: datetime
    last_missing: datetime
    count: int


def find_gaps(
    open_times: Sequence[datetime],
    interval: str,
    start: datetime,
    end: datetime,
) -> list[Gap]:
    """Find missing candles whose open time lies in [start, end].

    `start` and `end` must be aligned open times. `open_times` may be unsorted
    and may contain values outside the range.
    """
    delta = interval_delta(interval)
    start, end = ensure_utc(start), ensure_utc(end)
    if not (is_aligned(start, interval) and is_aligned(end, interval)):
        raise ValidationError("Gap range bounds must be aligned to the interval")
    if end < start:
        raise ValidationError("Gap range end precedes start")

    present = sorted({ensure_utc(t) for t in open_times if start <= ensure_utc(t) <= end})
    gaps: list[Gap] = []
    expected = start
    for t in [*present, end + delta]:  # sentinel closes a trailing gap
        if t > expected:
            last = t - delta
            gaps.append(Gap(expected, last, int((last - expected) / delta) + 1))
        expected = t + delta
    return gaps


def expected_count(start: datetime, end: datetime, interval: str) -> int:
    delta: timedelta = interval_delta(interval)
    return int((ensure_utc(end) - ensure_utc(start)) / delta) + 1
