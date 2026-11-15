from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from backend.core.errors import ValidationError
from backend.market.candles import (
    Candle,
    classify_gaps,
    dedupe_candles,
    expected_count,
    find_gaps,
    validate_candle,
)
from backend.market.intervals import (
    floor_time,
    from_millis,
    interval_delta,
    is_aligned,
    to_millis,
)

T0 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)


def candle(open_time=T0, **kw):
    base = dict(
        open_time=open_time,
        close_time=open_time + MIN - timedelta(milliseconds=1),
        open=Decimal("100"),
        high=Decimal("110"),
        low=Decimal("95"),
        close=Decimal("105"),
        base_volume=Decimal("1"),
        quote_volume=Decimal("100"),
        trade_count=3,
        is_closed=True,
    )
    base.update(kw)
    return Candle(**base)


# --- intervals ---------------------------------------------------------------

def test_interval_delta_and_unsupported():
    assert interval_delta("4h") == timedelta(hours=4)
    for bad in ("1M", "3d", "7m", ""):
        with pytest.raises(ValidationError):
            interval_delta(bad)


def test_floor_time_intraday_and_daily():
    t = datetime(2026, 3, 4, 13, 47, 12, tzinfo=UTC)
    assert floor_time(t, "15m") == datetime(2026, 3, 4, 13, 45, tzinfo=UTC)
    assert floor_time(t, "4h") == datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
    assert floor_time(t, "1d") == datetime(2026, 3, 4, tzinfo=UTC)


def test_weekly_candles_start_on_monday():
    t = datetime(2026, 11, 14, 9, 0, tzinfo=UTC)  # a Saturday
    week = floor_time(t, "1w")
    assert week == datetime(2026, 11, 9, tzinfo=UTC)
    assert week.weekday() == 0


def test_floor_time_normalizes_other_timezones():
    bangkok = timezone(timedelta(hours=7))
    t = datetime(2026, 1, 1, 7, 30, tzinfo=bangkok)  # 00:30 UTC
    assert floor_time(t, "1h") == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


def test_naive_datetime_rejected():
    with pytest.raises(ValidationError):
        floor_time(datetime(2026, 1, 1), "1m")


def test_millis_round_trip():
    assert from_millis(to_millis(T0)) == T0
    assert to_millis(datetime(1970, 1, 1, tzinfo=UTC)) == 0
    assert is_aligned(T0, "1h") and not is_aligned(T0 + timedelta(seconds=1), "1m")


# --- validation --------------------------------------------------------------

def test_valid_candle_passes():
    assert validate_candle(candle(), "1m") is not None


@pytest.mark.parametrize(
    "overrides",
    [
        {"open_time": T0 + timedelta(seconds=30)},  # misaligned
        {"close_time": T0},  # close == open
        {"close_time": T0 + MIN},  # spills into next candle
        {"high": Decimal("104")},  # high below close
        {"low": Decimal("101")},  # low above open
        {"low": Decimal("0")},
        {"base_volume": Decimal("-1")},
        {"trade_count": -1},
        {"close": Decimal("NaN")},
    ],
)
def test_invalid_candles_rejected(overrides):
    with pytest.raises(ValidationError):
        validate_candle(candle(**overrides), "1m")


# --- dedupe ------------------------------------------------------------------

def test_dedupe_later_wins_and_sorted():
    a = candle(T0 + MIN, close=Decimal("105"))
    b = candle(T0, close=Decimal("101"))
    c = candle(T0 + MIN, close=Decimal("106"))
    result = dedupe_candles([a, b, c])
    assert [x.open_time for x in result] == [T0, T0 + MIN]
    assert result[1].close == Decimal("106")


def test_dedupe_closed_beats_later_open_snapshot():
    closed = candle(T0, is_closed=True, close=Decimal("105"))
    stale_open = candle(T0, is_closed=False, close=Decimal("103"))
    [result] = dedupe_candles([closed, stale_open])
    assert result.is_closed and result.close == Decimal("105")


# --- gaps --------------------------------------------------------------------

def test_no_gaps():
    times = [T0 + i * MIN for i in range(5)]
    assert find_gaps(times, "1m", T0, T0 + 4 * MIN) == []


def test_internal_leading_and_trailing_gaps():
    present = [T0 + 2 * MIN, T0 + 3 * MIN, T0 + 6 * MIN]
    gaps = find_gaps(present, "1m", T0, T0 + 8 * MIN)
    assert [(g.first_missing, g.last_missing, g.count) for g in gaps] == [
        (T0, T0 + MIN, 2),
        (T0 + 4 * MIN, T0 + 5 * MIN, 2),
        (T0 + 7 * MIN, T0 + 8 * MIN, 2),
    ]


def test_all_missing_and_out_of_range_ignored():
    gaps = find_gaps([T0 - MIN, T0 + 10 * MIN], "1m", T0, T0 + 2 * MIN)
    assert len(gaps) == 1 and gaps[0].count == 3
    assert expected_count(T0, T0 + 2 * MIN, "1m") == 3


def test_gap_bounds_validated():
    with pytest.raises(ValidationError):
        find_gaps([], "1m", T0 + timedelta(seconds=1), T0 + MIN)
    with pytest.raises(ValidationError):
        find_gaps([], "1m", T0 + MIN, T0)


# --- volume / trade-count validation (audit hardening) -----------------------

@pytest.mark.parametrize(
    "overrides",
    [
        {"base_volume": Decimal("-1")},
        {"quote_volume": Decimal("-1")},
        {"base_volume": Decimal("NaN")},
        {"quote_volume": Decimal("NaN")},
        {"base_volume": Decimal("sNaN")},  # signalling NaN must not leak InvalidOperation
        {"base_volume": Decimal("Infinity")},
        {"quote_volume": Decimal("-Infinity")},
        {"base_volume": 1.0},  # float
        {"quote_volume": 100},  # int: no silent coercion
        {"trade_count": -1},
        {"trade_count": 3.0},
        {"trade_count": True},
        {"trade_count": False},
        {"trade_count": "3"},
    ],
)
def test_invalid_volume_and_trade_count_rejected(overrides):
    with pytest.raises(ValidationError):
        validate_candle(candle(**overrides), "1m")


def test_trade_count_none_and_zero_values_accepted():
    assert validate_candle(candle(trade_count=None), "1m") is not None
    zero = candle(base_volume=Decimal("0"), quote_volume=Decimal("0"), trade_count=0)
    assert validate_candle(zero, "1m") is not None


# --- gap timestamp alignment --------------------------------------------------

def test_unaligned_open_time_inside_range_rejected():
    with pytest.raises(ValidationError):
        find_gaps([T0, T0 + MIN + timedelta(seconds=30)], "1m", T0, T0 + 4 * MIN)


def test_unaligned_open_time_outside_range_rejected():
    # Policy: malformed input is rejected even when it would be filtered out.
    with pytest.raises(ValidationError):
        find_gaps([T0, T0 + 10 * MIN + timedelta(seconds=1)], "1m", T0, T0 + 4 * MIN)


def test_naive_open_time_rejected():
    with pytest.raises(ValidationError):
        find_gaps([datetime(2026, 1, 1, 10, 1)], "1m", T0, T0 + 4 * MIN)


def test_other_timezone_equivalent_to_aligned_utc_accepted():
    bangkok = timezone(timedelta(hours=7))
    t = (T0 + 2 * MIN).astimezone(bangkok)  # 17:02 +07:00 == 10:02 UTC
    gaps = find_gaps([T0, T0 + MIN, t], "1m", T0, T0 + 2 * MIN)
    assert gaps == []


def test_unaligned_in_other_timezone_rejected():
    odd = timezone(timedelta(hours=5, minutes=30, seconds=15))
    t = (T0 + MIN).replace(tzinfo=odd)  # wall clock aligned, UTC instant is not
    with pytest.raises(ValidationError):
        find_gaps([t], "1m", T0, T0 + 2 * MIN)


def test_unsorted_and_duplicate_open_times_still_accepted():
    present = [T0 + 3 * MIN, T0, T0 + 3 * MIN, T0 + MIN, T0]
    gaps = find_gaps(present, "1m", T0, T0 + 4 * MIN)
    assert [(g.first_missing, g.count) for g in gaps] == [(T0 + 2 * MIN, 1), (T0 + 4 * MIN, 1)]


def test_empty_open_times_whole_range_missing():
    [gap] = find_gaps([], "1m", T0, T0 + 2 * MIN)
    assert (gap.first_missing, gap.last_missing, gap.count) == (T0, T0 + 2 * MIN, 3)


@pytest.mark.parametrize("bad", ["2026-01-01T10:00:00Z", 1767261600000, None])
def test_non_datetime_open_time_rejected(bad):
    with pytest.raises(ValidationError):
        find_gaps([T0, bad], "1m", T0, T0 + 2 * MIN)


def test_classify_gaps_shares_find_gaps_validation():
    with pytest.raises(ValidationError):
        classify_gaps([T0, T0 + timedelta(seconds=30)], "1m", T0, T0 + 2 * MIN)
    report = classify_gaps([T0 + 3 * MIN, T0 + MIN, T0 + MIN, T0 - MIN], "1m", T0, T0 + 4 * MIN)
    assert (report.leading.first_missing, report.leading.count) == (T0, 1)
    assert [(g.first_missing, g.count) for g in report.internal] == [(T0 + 2 * MIN, 1)]
    assert (report.trailing.first_missing, report.trailing.count) == (T0 + 4 * MIN, 1)


# --- timestamp and is_closed field types ------------------------------------

@pytest.mark.parametrize(
    "overrides",
    [
        {"open_time": "2026-01-01T10:00:00Z"},
        {"close_time": "2026-01-01T10:00:59Z"},
        {"open_time": None},
        {"close_time": None},
        {"open_time": datetime(2026, 1, 1, 10, 0),
         "close_time": datetime(2026, 1, 1, 10, 0, 59)},  # both naive
        {"close_time": datetime(2026, 1, 1, 10, 0, 59)},  # naive close only
        {"is_closed": "no"},
        {"is_closed": "true"},
        {"is_closed": 1},
        {"is_closed": 0},
        {"is_closed": None},
    ],
)
def test_invalid_field_types_rejected(overrides):
    bad = replace(candle(), **overrides)  # replace(): the helper derives close_time
    with pytest.raises(ValidationError):
        validate_candle(bad, "1m")


@pytest.mark.parametrize("is_closed", [True, False])
def test_bool_is_closed_and_aware_timestamps_accepted(is_closed):
    bangkok = timezone(timedelta(hours=7))
    c = candle(T0.astimezone(bangkok), is_closed=is_closed)  # same instant, other offset
    assert validate_candle(c, "1m") is c
