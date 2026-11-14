import math
import random

import pytest

from backend.analysis.indicators import atr, bollinger, ema, last, macd, rsi, sma, true_range
from backend.core.errors import ValidationError


def random_walk(n=400, seed=42):
    rng = random.Random(seed)
    close, high, low = [], [], []
    price = 100.0
    for _ in range(n):
        price *= 1 + rng.gauss(0, 0.01)
        close.append(price)
        high.append(price * (1 + abs(rng.gauss(0, 0.005))))
        low.append(price * (1 - abs(rng.gauss(0, 0.005))))
    return high, low, close


# --- hand-computed -----------------------------------------------------------

def test_sma_hand_computed():
    assert sma([1, 2, 3, 4, 5], 3) == [None, None, 2.0, 3.0, 4.0]


def test_ema_seeded_with_sma():
    # alpha = 0.5; seed = mean(1,2,3) = 2; then 0.5*4 + 0.5*2 = 3; 0.5*5 + 0.5*3 = 4
    assert ema([1, 2, 3, 4, 5], 3) == [None, None, 2.0, 3.0, 4.0]


def test_ema_skips_leading_none():
    assert ema([None, None, 2, 4, 6], 2) == [None, None, None, 3.0, 5.0]


def test_rsi_extremes_and_flat():
    assert last(rsi(list(range(1, 30)), 14)) == 100.0
    assert last(rsi(list(range(30, 1, -1)), 14)) == 0.0
    assert last(rsi([5.0] * 30, 14)) == 50.0
    assert rsi(list(range(14)), 14) == [None] * 14  # needs period+1 values


def test_true_range_uses_previous_close():
    assert true_range([10, 12], [8, 11], [9, 9]) == [2, 3]  # gap up: 12 - 9


def test_bollinger_constant_series_has_zero_width():
    bands = bollinger([10.0] * 25, 20, 2)
    assert bands.upper[-1] == bands.middle[-1] == bands.lower[-1] == 10.0
    assert bands.upper[18] is None


def test_macd_fast_must_be_shorter():
    with pytest.raises(ValidationError):
        macd([1.0] * 50, fast=26, slow=12)


@pytest.mark.parametrize("period", [0, -1, 1.5])
def test_invalid_period(period):
    with pytest.raises(ValidationError):
        sma([1, 2, 3], period)


def test_output_lengths_match_input():
    h, low, c = random_walk(100)
    for series in (sma(c, 10), ema(c, 10), rsi(c), atr(h, low, c),
                   macd(c).macd, macd(c).signal, bollinger(c).upper):
        assert len(series) == 100


# --- independent reference: the `ta` library ---------------------------------
# Different seeding conventions make early values differ; after warm-up the
# exponential/Wilder recursions converge, so compare the tail tightly.

def _tail_close(ours, theirs, n=50, rel=1e-9):
    for a, b in zip(ours[-n:], list(theirs)[-n:], strict=True):
        assert a is not None and not math.isnan(b)
        assert a == pytest.approx(b, rel=rel, abs=1e-9)


def test_matches_ta_reference():
    ta = pytest.importorskip("ta")
    pd = pytest.importorskip("pandas")
    h, low, c = random_walk()
    H, L, C = pd.Series(h), pd.Series(low), pd.Series(c)

    _tail_close(sma(c, 20), ta.trend.SMAIndicator(C, 20).sma_indicator())
    _tail_close(ema(c, 20), ta.trend.EMAIndicator(C, 20).ema_indicator())
    _tail_close(rsi(c, 14), ta.momentum.RSIIndicator(C, 14).rsi())
    ref = ta.trend.MACD(C, window_slow=26, window_fast=12, window_sign=9)
    ours = macd(c)
    _tail_close(ours.macd, ref.macd())
    _tail_close(ours.signal, ref.macd_signal())
    bb = ta.volatility.BollingerBands(C, window=20, window_dev=2)
    ob = bollinger(c, 20, 2)
    _tail_close(ob.upper, bb.bollinger_hband())
    _tail_close(ob.lower, bb.bollinger_lband())
    ref_atr = ta.volatility.AverageTrueRange(H, L, C, 14).average_true_range()
    _tail_close(atr(h, low, c, 14), ref_atr)
