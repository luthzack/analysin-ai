"""Pivots, divergence, trend, and patterns on constructed price paths."""

from datetime import UTC, datetime, timedelta

import pytest

from backend.analysis.divergence import DivergenceType, detect_divergences
from backend.analysis.patterns import (
    PatternType,
    detect_candlestick_patterns,
    detect_double_tops_bottoms,
)
from backend.analysis.pivots import PivotKind, find_pivots
from backend.analysis.series import OHLCV
from backend.analysis.trend import Trend, classify_trend
from backend.core.errors import ValidationError

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def series_from_close(close, spread=0.5):
    n = len(close)
    return OHLCV(
        open_time=tuple(T0 + timedelta(hours=i) for i in range(n)),
        open=tuple(close),
        high=tuple(x + spread for x in close),
        low=tuple(x - spread for x in close),
        close=tuple(close),
        volume=tuple([1.0] * n),
    )


def bars(*ohlc):
    n = len(ohlc)
    return OHLCV(
        open_time=tuple(T0 + timedelta(hours=i) for i in range(n)),
        open=tuple(b[0] for b in ohlc), high=tuple(b[1] for b in ohlc),
        low=tuple(b[2] for b in ohlc), close=tuple(b[3] for b in ohlc),
        volume=tuple([1.0] * n),
    )


# --- series ------------------------------------------------------------------

def test_series_validation():
    with pytest.raises(ValidationError):
        OHLCV((T0, T0), (1, 1), (1, 1), (1, 1), (1, 1), (1, 1))  # not increasing
    with pytest.raises(ValidationError):
        OHLCV((T0,), (1, 2), (1,), (1,), (1,), (1,))


# --- pivots ------------------------------------------------------------------

def test_pivots_and_no_lookahead():
    values = [1, 2, 3, 2, 1, 2, 3, 4]
    pivots = find_pivots(values, 2, 2)
    assert [(p.index, p.kind) for p in pivots] == [(2, PivotKind.HIGH), (4, PivotKind.LOW)]
    # index 7 is the max but cannot be confirmed (no right-hand bars)
    assert all(p.index <= len(values) - 3 for p in pivots)


# --- divergence --------------------------------------------------------------

def _two_lows(price_lows, osc_lows, n=40, a=10, b=25):
    price = [100.0] * n
    osc = [50.0] * n
    price[a], price[b] = price_lows
    osc[a], osc[b] = osc_lows
    return price, osc


def test_regular_bullish_divergence():
    price, osc = _two_lows((90.0, 85.0), (30.0, 35.0))
    [d] = detect_divergences([p + 1 for p in price], price, osc)
    assert d.type is DivergenceType.REGULAR_BULLISH
    assert (d.first_index, d.second_index) == (10, 25)


def test_hidden_bullish_divergence_and_toggle():
    price, osc = _two_lows((85.0, 90.0), (35.0, 30.0))
    high = [p + 1 for p in price]
    assert detect_divergences(high, price, osc)[0].type is DivergenceType.HIDDEN_BULLISH
    assert detect_divergences(high, price, osc, include_hidden=False) == []


def test_regular_bearish_divergence():
    n = 40
    high = [100.0] * n
    osc = [50.0] * n
    high[10], high[25] = 110.0, 115.0
    osc[10], osc[25] = 75.0, 68.0
    [d] = detect_divergences(high, [h - 1 for h in high], osc)
    assert d.type is DivergenceType.REGULAR_BEARISH


def test_no_divergence_when_confirming():
    price, osc = _two_lows((90.0, 85.0), (30.0, 25.0))
    assert detect_divergences([p + 1 for p in price], price, osc) == []


def test_divergence_distance_limits():
    price, osc = _two_lows((90.0, 85.0), (30.0, 35.0), a=10, b=13)
    assert detect_divergences([p + 1 for p in price], price, osc, min_bars_apart=5) == []


# --- trend -------------------------------------------------------------------

def test_uptrend_downtrend_range_insufficient():
    up = series_from_close([100 * 1.01**i for i in range(100)])
    down = series_from_close([100 * 0.99**i for i in range(100)])
    flat = series_from_close([100 + (1 if i % 2 else -1) for i in range(100)])
    short = series_from_close([100.0] * 30)

    assert classify_trend(up).trend is Trend.UPTREND
    assert classify_trend(down).trend is Trend.DOWNTREND
    assert classify_trend(flat).trend is Trend.RANGE
    result = classify_trend(short)
    assert result.trend is Trend.INSUFFICIENT_DATA and "60" in result.reason


# --- candlestick patterns ----------------------------------------------------

def _types(series):
    return {(m.type, m.index) for m in detect_candlestick_patterns(series)}


def test_single_bar_patterns():
    s = bars(
        (100, 105, 95, 100.2),  # doji
        (100, 103.2, 90, 103),  # hammer: body 3 (> 10% of range), lower shadow 10
        (103, 113, 100, 100.2),  # shooting star: body 2.8, upper shadow 10
    )
    found = _types(s)
    assert (PatternType.DOJI, 0) in found
    assert (PatternType.HAMMER, 1) in found
    assert (PatternType.SHOOTING_STAR, 2) in found
    assert (PatternType.DOJI, 1) not in found and (PatternType.DOJI, 2) not in found


def test_engulfing_patterns():
    bull = bars((105, 106, 99, 100), (99, 108, 98, 107))
    bear = bars((100, 106, 99, 105), (106, 107, 97, 98))
    assert (PatternType.BULLISH_ENGULFING, 1) in _types(bull)
    assert (PatternType.BEARISH_ENGULFING, 1) in _types(bear)


def test_zero_range_bar_ignored():
    assert detect_candlestick_patterns(bars((100, 100, 100, 100))) == []


# --- chart patterns ----------------------------------------------------------

def test_double_top_confirmed_on_neckline_break():
    close = ([100 + i for i in range(10)] + [109 - i for i in range(1, 9)]
             + [101 + i for i in range(1, 9)] + [109 - i for i in range(1, 15)])
    s = series_from_close(close, spread=0.2)
    [m] = [m for m in detect_double_tops_bottoms(s) if m.type is PatternType.DOUBLE_TOP]
    assert s.close[m.index] < min(s.low[10:26])


def test_double_bottom_requires_depth():
    close = ([100 - i for i in range(10)] + [91 + i for i in range(1, 9)]
             + [99 - i for i in range(1, 9)] + [91 + i for i in range(1, 15)])
    s = series_from_close(close, spread=0.2)
    assert any(m.type is PatternType.DOUBLE_BOTTOM for m in detect_double_tops_bottoms(s))
    assert detect_double_tops_bottoms(s, min_depth_pct=50) == []
