from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from backend.analysis.risk import Side, atr_stop, position_size, reward_to_risk
from backend.analysis.screening import ScreenCriteria, screen, snapshot
from backend.analysis.series import OHLCV
from backend.analysis.trend import Trend
from backend.core.errors import ValidationError
from backend.market.candles import Candle

T0 = datetime(2026, 1, 1, tzinfo=UTC)


# --- risk --------------------------------------------------------------------

def test_long_position_size_exact():
    p = position_size(equity=D("10000"), risk_fraction=D("0.01"), entry=D("100"),
                      stop=D("95"), side=Side.LONG)
    assert p.quantity == D("20")
    assert p.risk_amount == D("100")
    assert p.notional == D("2000")


def test_step_size_rounds_down_never_exceeding_risk():
    p = position_size(equity=D("10000"), risk_fraction=D("0.01"), entry=D("100"),
                      stop=D("97"), side=Side.LONG, step_size=D("0.1"))
    assert p.quantity == D("33.3")
    assert p.risk_amount <= D("100")


def test_short_and_max_notional_cap():
    p = position_size(equity=D("10000"), risk_fraction=D("0.02"), entry=D("100"),
                      stop=D("101"), side=Side.SHORT, max_notional=D("5000"))
    assert p.quantity == D("50")  # uncapped would be 200


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(entry=D("100"), stop=D("100"), side=Side.LONG),
        dict(entry=D("100"), stop=D("105"), side=Side.LONG),
        dict(entry=D("100"), stop=D("95"), side=Side.SHORT),
        dict(entry=D("-1"), stop=D("95"), side=Side.LONG),
    ],
)
def test_invalid_stop_or_entry(kwargs):
    with pytest.raises(ValidationError):
        position_size(equity=D("1000"), risk_fraction=D("0.01"), **kwargs)


def test_risk_fraction_bounds_and_float_rejected():
    with pytest.raises(ValidationError):
        position_size(equity=D("1000"), risk_fraction=D("1.5"), entry=D("10"),
                      stop=D("9"), side=Side.LONG)
    with pytest.raises(ValidationError):
        position_size(equity=1000.0, risk_fraction=D("0.01"), entry=D("10"),  # type: ignore[arg-type]
                      stop=D("9"), side=Side.LONG)


def test_atr_stop_and_reward_to_risk():
    assert atr_stop(entry=D("100"), atr=D("2"), multiple=D("1.5"), side=Side.LONG) == D("97.0")
    assert atr_stop(entry=D("100"), atr=D("2"), multiple=D("1.5"), side=Side.SHORT) == D("103.0")
    with pytest.raises(ValidationError):
        atr_stop(entry=D("1"), atr=D("2"), multiple=D("1"), side=Side.LONG)
    assert reward_to_risk(entry=D("100"), stop=D("95"), target=D("115"), side=Side.LONG) == D("3")
    with pytest.raises(ValidationError):
        reward_to_risk(entry=D("100"), stop=D("95"), target=D("90"), side=Side.LONG)


# --- screening ---------------------------------------------------------------

def _series(closes, last_volume=1.0):
    n = len(closes)
    vol = [1.0] * n
    vol[-1] = last_volume
    return OHLCV(
        open_time=tuple(T0 + timedelta(hours=i) for i in range(n)),
        open=tuple(closes), high=tuple(c * 1.002 for c in closes),
        low=tuple(c * 0.998 for c in closes), close=tuple(closes), volume=tuple(vol),
    )


def test_snapshot_fields_and_serializable():
    s = snapshot("BTCUSDT", _series([100 * 1.01**i for i in range(100)], last_volume=3.0))
    assert s.trend is Trend.UPTREND
    assert s.rsi == 100.0
    assert s.volume_ratio == pytest.approx(3.0 / (22 / 20))
    assert s.atr_pct is not None and s.atr_pct > 0
    assert s.to_dict()["symbol"] == "BTCUSDT"


def test_screen_filters_and_ranks():
    universe = {
        "UP_HOT": _series([100 * 1.01**i for i in range(100)], last_volume=5.0),
        "UP_COLD": _series([100 * 1.01**i for i in range(100)], last_volume=1.5),
        "DOWN": _series([100 * 0.99**i for i in range(100)], last_volume=9.0),
    }
    result = screen(universe, ScreenCriteria(trends=frozenset({Trend.UPTREND})))
    assert [s.symbol for s in result] == ["UP_HOT", "UP_COLD"]

    oversold = screen(universe, ScreenCriteria(rsi_below=30))
    assert [s.symbol for s in oversold] == ["DOWN"]

    assert screen(universe, ScreenCriteria(min_volume_ratio=4, rsi_above=70))[0].symbol == "UP_HOT"
    assert screen(universe, ScreenCriteria(require_divergence=True)) == []


def test_series_from_candles():
    c = Candle(T0, T0 + timedelta(minutes=1), D("1.5"), D("2"), D("1"), D("1.75"),
               D("10"), D("15"), 3, True)
    s = OHLCV.from_candles([c])
    assert s.close == (1.75,) and s.volume == (10.0,)
