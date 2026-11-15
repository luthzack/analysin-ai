from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from backend.analysis.trend import Trend
from backend.core.errors import ValidationError
from backend.exchanges.base import MarketType
from backend.ingestion.sync import MarketRef
from backend.market.candles import Candle
from backend.services.market_analysis import analyze_market, default_stale_after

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
        # contract: only candles whose interval has ended by `until` (no look-ahead)
        rows = [c for c in self.candles if until is None or c.open_time + H <= until]
        return rows[-limit:]


def uptrend(n=120, open_last=False, skip=()):
    rows = [candle(i, 100 * 1.01**i) for i in range(n) if i not in skip]
    if open_last:
        rows.append(candle(n, 100 * 1.01**n * 0.5, closed=False))  # wild open candle
    return rows


FRESH = lambda: T0 + 120 * H + timedelta(minutes=10)  # noqa: E731 - candle 119 closed 10 min ago


def test_report_from_closed_candles():
    reader = Reader(uptrend(open_last=True))
    report = analyze_market(reader, MARKET, "1h", lookback=100, now=FRESH)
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
    report = analyze_market(Reader(uptrend(skip=(100, 101, 102))), MARKET, "1h", now=FRESH)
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
    # the 79h candle ends at 80h, after `until`, so the last eligible one is 78h
    assert report.as_of == T0 + 79 * H


def test_until_excludes_candle_not_ended_even_with_include_open():
    rows = uptrend(n=80) + [candle(80, 200.0, closed=False)]
    report = analyze_market(Reader(rows), MARKET, "1h", include_open=True,
                            until=T0 + 80 * H + timedelta(minutes=30))
    assert report.as_of == T0 + 80 * H  # the 80h candle (open, ends 81h) is excluded
    assert not any("still open" in w for w in report.warnings)


def test_no_closed_candles_rejected():
    with pytest.raises(ValidationError):
        analyze_market(Reader([candle(0, 100, closed=False)]), MARKET, "1h")
    with pytest.raises(ValidationError):
        analyze_market(Reader([]), MARKET, "1h")
    with pytest.raises(ValidationError):
        analyze_market(Reader(uptrend()), MARKET, "1h", lookback=1)


# --- staleness -----------------------------------------------------------------
# uptrend(): the latest closed candle (hour 119) closes at T0 + 120 h.
CLOSE = T0 + 120 * H


def stale_warnings(report):
    return [w for w in report.warnings if "stale" in w]


def test_default_thresholds_scale_with_interval():
    assert default_stale_after("1m") == timedelta(minutes=6)
    assert default_stale_after("1h") == timedelta(hours=2)
    assert default_stale_after("1d") == timedelta(days=2)


@pytest.mark.parametrize("age", [timedelta(0), timedelta(minutes=10), timedelta(minutes=59)])
def test_fresh_data_is_not_stale(age):
    report = analyze_market(Reader(uptrend()), MARKET, "1h", now=lambda: CLOSE + age)
    assert stale_warnings(report) == []


@pytest.mark.parametrize("age", [timedelta(hours=1, minutes=10), timedelta(hours=2)])
def test_normal_close_and_sync_delay_is_not_stale(age):
    # the next candle has closed but has not been synced yet: normal delay
    report = analyze_market(Reader(uptrend()), MARKET, "1h", now=lambda: CLOSE + age)
    assert stale_warnings(report) == []


def test_genuinely_stale_data_is_flagged_and_passed_to_evidence():
    report = analyze_market(Reader(uptrend()), MARKET, "1h",
                            now=lambda: CLOSE + timedelta(hours=2, minutes=1))
    [warning] = stale_warnings(report)
    assert "2026-01-06T00:00:00+00:00" in warning
    assert "2 h 1 min before" in warning and "(threshold 2 h)" in warning
    assert warning in report.evidence.known_gaps


def test_threshold_is_configurable():
    now = lambda: CLOSE + timedelta(minutes=30)  # noqa: E731
    strict = analyze_market(Reader(uptrend()), MARKET, "1h", now=now,
                            stale_after=timedelta(minutes=15))
    assert stale_warnings(strict)
    lenient = analyze_market(Reader(uptrend()), MARKET, "1h",
                             now=lambda: CLOSE + timedelta(days=3), stale_after=timedelta(days=7))
    assert stale_warnings(lenient) == []
    with pytest.raises(ValidationError):
        analyze_market(Reader(uptrend()), MARKET, "1h", now=now, stale_after=timedelta(0))


def test_historical_analysis_judged_against_until_not_wall_clock():
    report = analyze_market(Reader(uptrend()), MARKET, "1h", until=T0 + 79 * H,
                            now=lambda: T0 + 10_000 * H)
    assert stale_warnings(report) == []


def test_open_candle_does_not_count_as_fresh_data():
    # only an open candle is recent; the latest *closed* one is 3 h old
    rows = uptrend(n=60) + [candle(63, 100.0, closed=False)]
    report = analyze_market(Reader(rows), MARKET, "1h", include_open=True,
                            now=lambda: T0 + 63 * H + timedelta(minutes=5))
    assert stale_warnings(report)
