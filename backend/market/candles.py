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
    for name in ("open_time", "close_time"):
        if not isinstance(getattr(candle, name), datetime):
            raise ValidationError(f"{name} must be a datetime")
    open_time = ensure_utc(candle.open_time)
    close_time = ensure_utc(candle.close_time)
    if not isinstance(candle.is_closed, bool):
        raise ValidationError(f"is_closed must be a bool at {open_time.isoformat()}")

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
    volumes = (candle.base_volume, candle.quote_volume)
    if any(not isinstance(v, Decimal) or not v.is_finite() for v in volumes):
        raise ValidationError(f"Non-finite or non-Decimal volume at {open_time.isoformat()}")
    if any(v < 0 for v in volumes):
        raise ValidationError(f"Negative volume at {open_time.isoformat()}")
    trades = candle.trade_count
    if trades is not None and (isinstance(trades, bool) or not isinstance(trades, int)):
        raise ValidationError(f"Non-integer trade count at {open_time.isoformat()}")
    if trades is not None and trades < 0:
        raise ValidationError(f"Negative trade count at {open_time.isoformat()}")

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

    `start` and `end` must be aligned open times. `open_times` may be unsorted,
    contain duplicates and contain values outside the range, but every value
    must be timezone-aware (compared in UTC) and aligned to `interval`, even
    outside the range: an unaligned open time is malformed input, never ignored.
    """
    delta = interval_delta(interval)
    start, end = ensure_utc(start), ensure_utc(end)
    if not (is_aligned(start, interval) and is_aligned(end, interval)):
        raise ValidationError("Gap range bounds must be aligned to the interval")
    if end < start:
        raise ValidationError("Gap range end precedes start")

    if any(not isinstance(t, datetime) for t in open_times):
        raise ValidationError("open times must be datetime values")
    normalized = [ensure_utc(t) for t in open_times]
    for t in normalized:
        if not is_aligned(t, interval):
            raise ValidationError(f"open time {t.isoformat()} is not aligned to {interval}")
    present = sorted({t for t in normalized if start <= t <= end})
    gaps: list[Gap] = []
    expected = start
    for t in [*present, end + delta]:  # sentinel closes a trailing gap
        if t > expected:
            last = t - delta
            gaps.append(Gap(expected, last, int((last - expected) / delta) + 1))
        expected = t + delta
    return gaps


@dataclass(frozen=True, slots=True)
class GapReport:
    """Missing candles in a range, split by how much evidence there is.

    - leading: before the first available candle (e.g. before listing, or
      history the exchange no longer serves). Not evidence of missing data.
    - internal: between two available candles. Evidence of missing data.
    - trailing: after the last available candle (e.g. delisted, an ongoing
      outage, or not yet published). Not evidence of missing data on its own.
    With no candles at all, the whole range is reported as `leading`.
    """

    leading: Gap | None
    internal: list[Gap]
    trailing: Gap | None


def classify_gaps(
    open_times: Sequence[datetime], interval: str, start: datetime, end: datetime
) -> GapReport:
    gaps = find_gaps(open_times, interval, start, end)
    start, end = ensure_utc(start), ensure_utc(end)
    present = [ensure_utc(t) for t in open_times if start <= ensure_utc(t) <= end]
    if not present:
        return GapReport(gaps[0] if gaps else None, [], None)
    first, last = min(present), max(present)
    leading = next((g for g in gaps if g.last_missing < first), None)
    trailing = next((g for g in gaps if g.first_missing > last), None)
    internal = [g for g in gaps if g is not leading and g is not trailing]
    return GapReport(leading, internal, trailing)


def expected_count(start: datetime, end: datetime, interval: str) -> int:
    delta: timedelta = interval_delta(interval)
    return int((ensure_utc(end) - ensure_utc(start)) / delta) + 1
