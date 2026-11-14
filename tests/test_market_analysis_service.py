from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from backend.analysis.trend import Trend
from backend.core.errors import ValidationError
from backend.exchanges.base import MarketType
from backend.ingestion.sync import MarketRef
from backend.market.candles import Candle
from backend.services.market_analysis import analyze_market

T0 = datetime(2026, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)
MARKET = MarketRef("BINANCE", MarketType.SPOT, "BTCUSDT")


def candle(i, price, closed=True):
    p = Decimal(str(round(price, 6)))
    return Candle(T0 + i * H, T0 + (i + 1) * H - timedelta(milliseconds=1), p, p * Decimal("1.002"),
                  p * Decimal("0.998"), p, Decimal("1"), p, None, closed)


class Reader:
    def __init__(self, candles):
        self.candles = sorted(candles, key=lambda c: c.open_time)
        self.calls = []

    def recent_candles(self, market, interval, limit, until=None):
        self.calls.append((market, interval, limit, until))
        rows = [c for c in self.candles if until is None or c.open_time <= until]
        return rows[-limit:]


def uptrend(n=120, open_last=False, skip=()):
    rows = [candle(i, 100 * 1.01**i) for i in range(n) if i not in skip]
    if open_last:
        rows.append(candle(n, 100 * 1.01**n * 0.5, closed=False))  # wild open candle
    return rows


def test_report_from_closed_candles():
    reader = Reader(uptrend(open_last=True))
    report = analyze_market(reader, MARKET, "1h", lookback=100)
    assert report.candle_count == 100
    assert report.snapshot.trend is Trend.UPTREND  # open candle (a 50% drop) excluded
    assert report.as_of == T0 + 120 * H
    assert report.warnings == []
    assert report.evidence.symbol == "BTCUSDT" and report.evidence.exchange == "BINANCE"
    assert reader.calls[0][2] == 101  # one extra to make room for an open candle


def test_include_open_is_explicit_and_warned():
    report = analyze_market(Reader(uptrend(open_last=True)), MARKET, "1h", include_open=True)
    assert any("still open" in w for w in report.warnings)


def test_gaps_are_warned_and_passed_to_evidence():
    report = analyze_market(Reader(uptrend(skip=(100, 101, 102))), MARKET, "1h")
    [warning] = report.warnings
    assert "3 candle(s) missing" in warning
    assert warning in report.evidence.known_gaps


def test_short_history_warned():
    report = analyze_market(Reader(uptrend(n=30)), MARKET, "1h")
    assert report.snapshot.trend is Trend.INSUFFICIENT_DATA
    assert any("at least 60" in w for w in report.warnings)


def test_until_bounds_the_analysis():
    reader = Reader(uptrend())
    report = analyze_market(reader, MARKET, "1h", until=T0 + 79 * H)
    assert report.as_of == T0 + 80 * H


def test_no_closed_candles_rejected():
    with pytest.raises(ValidationError):
        analyze_market(Reader([candle(0, 100, closed=False)]), MARKET, "1h")
    with pytest.raises(ValidationError):
        analyze_market(Reader([]), MARKET, "1h")
    with pytest.raises(ValidationError):
        analyze_market(Reader(uptrend()), MARKET, "1h", lookback=1)
