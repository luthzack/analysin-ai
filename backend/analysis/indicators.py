"""Technical indicators.

Conventions (documented so results are reproducible and comparable):
- SMA: arithmetic mean of the last `period` values.
- EMA: alpha = 2 / (period + 1), seeded with the SMA of the first `period` values.
- RSI, ATR: Wilder smoothing (alpha = 1 / period), seeded with a simple average.
- Bollinger Bands: SMA +/- k * population standard deviation.
Outputs have the same length as the input; values before warm-up are None.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass

from backend.core.errors import ValidationError

Series = list[float | None]


def _check_period(period: int) -> None:
    if not isinstance(period, int) or period < 1:
        raise ValidationError("period must be a positive integer")


def sma(values: Sequence[float], period: int) -> Series:
    _check_period(period)
    out: Series = [None] * len(values)
    window_sum = 0.0
    for i, v in enumerate(values):
        window_sum += v
        if i >= period:
            window_sum -= values[i - period]
        if i >= period - 1:
            out[i] = window_sum / period
    return out


def ema(values: Sequence[float | None], period: int) -> Series:
    """EMA over a series that may start with None (e.g. MACD line warm-up)."""
    _check_period(period)
    out: Series = [None] * len(values)
    start = next((i for i, v in enumerate(values) if v is not None), None)
    if start is None or len(values) - start < period:
        return out
    alpha = 2.0 / (period + 1)
    seed_end = start + period - 1
    prev = sum(values[start : seed_end + 1]) / period  # type: ignore[arg-type]
    out[seed_end] = prev
    for i in range(seed_end + 1, len(values)):
        prev = alpha * values[i] + (1 - alpha) * prev  # type: ignore[operator]
        out[i] = prev
    return out


def _wilder(values: Sequence[float], period: int, first_index: int) -> Series:
    """Wilder-smoothed average of `values`, whose first valid element is first_index."""
    out: Series = [None] * len(values)
    seed_end = first_index + period - 1
    if seed_end >= len(values):
        return out
    prev = sum(values[first_index : seed_end + 1]) / period
    out[seed_end] = prev
    for i in range(seed_end + 1, len(values)):
        prev = (prev * (period - 1) + values[i]) / period
        out[i] = prev
    return out


def rsi(close: Sequence[float], period: int = 14) -> Series:
    _check_period(period)
    n = len(close)
    gains = [0.0] * n
    losses = [0.0] * n
    for i in range(1, n):
        change = close[i] - close[i - 1]
        gains[i] = max(change, 0.0)
        losses[i] = max(-change, 0.0)
    avg_gain = _wilder(gains, period, 1)
    avg_loss = _wilder(losses, period, 1)
    out: Series = [None] * n
    for i in range(n):
        g, loss = avg_gain[i], avg_loss[i]
        if g is None or loss is None:
            continue
        if loss == 0:
            out[i] = 100.0 if g > 0 else 50.0
        else:
            out[i] = 100.0 - 100.0 / (1.0 + g / loss)
    return out


@dataclass(frozen=True)
class MACD:
    macd: Series
    signal: Series
    histogram: Series


def macd(close: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9) -> MACD:
    if fast >= slow:
        raise ValidationError("MACD fast period must be shorter than slow period")
    fast_ema, slow_ema = ema(close, fast), ema(close, slow)
    line: Series = [
        f - s if f is not None and s is not None else None
        for f, s in zip(fast_ema, slow_ema, strict=True)
    ]
    signal_line = ema(line, signal)
    hist: Series = [
        m - s if m is not None and s is not None else None
        for m, s in zip(line, signal_line, strict=True)
    ]
    return MACD(line, signal_line, hist)


@dataclass(frozen=True)
class Bands:
    upper: Series
    middle: Series
    lower: Series


def bollinger(close: Sequence[float], period: int = 20, k: float = 2.0) -> Bands:
    middle = sma(close, period)
    upper: Series = [None] * len(close)
    lower: Series = [None] * len(close)
    for i, m in enumerate(middle):
        if m is None:
            continue
        window = close[i - period + 1 : i + 1]
        std = math.sqrt(sum((x - m) ** 2 for x in window) / period)
        upper[i], lower[i] = m + k * std, m - k * std
    return Bands(upper, middle, lower)


def true_range(high: Sequence[float], low: Sequence[float], close: Sequence[float]) -> list[float]:
    out = []
    for i in range(len(close)):
        if i == 0:
            out.append(high[0] - low[0])
        else:
            prev = close[i - 1]
            out.append(max(high[i] - low[i], abs(high[i] - prev), abs(low[i] - prev)))
    return out


def atr(
    high: Sequence[float], low: Sequence[float], close: Sequence[float], period: int = 14
) -> Series:
    _check_period(period)
    return _wilder(true_range(high, low, close), period, 0)


def last(series: Series) -> float | None:
    """Most recent value, or None if the series has not warmed up."""
    return series[-1] if series else None
