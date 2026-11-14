"""Rule-based trend classification with explicit evidence."""

from dataclasses import dataclass
from enum import StrEnum

from backend.analysis.indicators import ema
from backend.analysis.series import OHLCV
from backend.core.errors import ValidationError


class Trend(StrEnum):
    UPTREND = "UPTREND"
    DOWNTREND = "DOWNTREND"
    RANGE = "RANGE"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


@dataclass(frozen=True)
class TrendAssessment:
    trend: Trend
    close: float
    ema_fast: float | None
    ema_slow: float | None
    slow_slope_pct: float | None  # % change of slow EMA over `slope_lookback` bars
    reason: str


def classify_trend(
    series: OHLCV,
    *,
    fast: int = 20,
    slow: int = 50,
    slope_lookback: int = 10,
    min_slope_pct: float = 0.5,
) -> TrendAssessment:
    """UPTREND if close > fast EMA > slow EMA and the slow EMA rises by at least
    `min_slope_pct` over `slope_lookback` bars; DOWNTREND mirrored; else RANGE."""
    if fast >= slow:
        raise ValidationError("fast period must be shorter than slow period")
    if len(series) == 0:
        raise ValidationError("series is empty")

    close = series.close[-1]
    fast_ema, slow_ema = ema(series.close, fast), ema(series.close, slow)
    f, s = fast_ema[-1], slow_ema[-1]
    past = slow_ema[-1 - slope_lookback] if len(slow_ema) > slope_lookback else None
    if f is None or s is None or past is None:
        return TrendAssessment(Trend.INSUFFICIENT_DATA, close, f, s, None,
                               f"needs at least {slow + slope_lookback} candles")

    slope = (s - past) / past * 100.0
    if close > f > s and slope >= min_slope_pct:
        return TrendAssessment(Trend.UPTREND, close, f, s, slope,
                               "close above rising fast EMA above slow EMA")
    if close < f < s and slope <= -min_slope_pct:
        return TrendAssessment(Trend.DOWNTREND, close, f, s, slope,
                               "close below falling fast EMA below slow EMA")
    return TrendAssessment(Trend.RANGE, close, f, s, slope,
                           "EMAs not stacked or slow EMA slope below threshold")
