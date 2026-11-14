"""Candle interval definitions and timestamp alignment.

Only fixed-duration intervals are supported. Calendar intervals ("1M") and
intervals whose alignment differs between exchanges ("3d") are deliberately
excluded until a concrete need exists.

Alignment convention (matches Binance, Bybit and OKX for these intervals):
- intraday and daily candles align to the Unix epoch (00:00 UTC);
- weekly candles start on Monday 00:00 UTC.
"""

from datetime import UTC, datetime, timedelta

from backend.core.errors import ValidationError

INTERVALS: dict[str, timedelta] = {
    "1m": timedelta(minutes=1),
    "3m": timedelta(minutes=3),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "30m": timedelta(minutes=30),
    "1h": timedelta(hours=1),
    "2h": timedelta(hours=2),
    "4h": timedelta(hours=4),
    "6h": timedelta(hours=6),
    "8h": timedelta(hours=8),
    "12h": timedelta(hours=12),
    "1d": timedelta(days=1),
    "1w": timedelta(weeks=1),
}

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FIRST_MONDAY = datetime(1970, 1, 5, tzinfo=UTC)


def interval_delta(interval: str) -> timedelta:
    try:
        return INTERVALS[interval]
    except KeyError:
        raise ValidationError(
            f"Unsupported interval {interval!r}; supported: {', '.join(INTERVALS)}"
        ) from None


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError("Datetime must be timezone-aware")
    return value.astimezone(UTC)


def floor_time(value: datetime, interval: str) -> datetime:
    """Return the open time of the candle that contains `value`."""
    delta = interval_delta(interval)
    value = ensure_utc(value)
    anchor = _FIRST_MONDAY if interval == "1w" else _EPOCH
    return anchor + ((value - anchor) // delta) * delta


def is_aligned(value: datetime, interval: str) -> bool:
    return floor_time(value, interval) == ensure_utc(value)


def from_millis(ms: int) -> datetime:
    return _EPOCH + timedelta(milliseconds=int(ms))


def to_millis(value: datetime) -> int:
    return int((ensure_utc(value) - _EPOCH) // timedelta(milliseconds=1))
