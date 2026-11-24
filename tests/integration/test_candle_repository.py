"""Ported from scripts/test_candle_repository.py, plus additional coverage."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DataError, IntegrityError

from backend.database.repositories.candle_repository import (
    get_candles,
    get_latest_candle,
    upsert_candles,
)
from backend.database.repositories.exchange_market_repository import (
    ensure_exchange_market_id,
)

pytestmark = pytest.mark.integration

T0 = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
INTERVAL = "1m"
# exchange_markets ids for this test's markets, created per test by `markets` (rolled back).
MARKETS: dict[str, int] = {}


@pytest.fixture(autouse=True)
def markets(db_session):
    MARKETS.clear()
    for name, identity in {"binance_spot": ("BINANCE", "SPOT", "TESTUSDT"),
                           "bybit_spot": ("BYBIT", "SPOT", "TESTUSDT"),
                           "binance_perp": ("BINANCE", "PERP_LINEAR", "TESTUSDT")}.items():
        MARKETS[name] = ensure_exchange_market_id(db_session, *identity)
    yield MARKETS
    MARKETS.clear()


def key():
    return dict(exchange_market_id=MARKETS["binance_spot"], interval=INTERVAL)


def make_candle(open_time, close="105", is_closed=True, **overrides):
    candle = {
        **key(),
        "open_time": open_time,
        "close_time": open_time + timedelta(seconds=59, microseconds=999000),
        "open": Decimal("100"),
        "high": Decimal("110"),
        "low": Decimal("95"),
        "close": Decimal(close),
        "base_volume": Decimal("12.5"),
        "quote_volume": Decimal("1250"),
        "trade_count": 100,
        "is_closed": is_closed,
    }
    candle.update(overrides)
    return candle


def fetch(db_session, **kwargs):
    return get_candles(db_session, **key(), **kwargs)


def test_bulk_insert(db_session):
    batch = [make_candle(T0), make_candle(T0 + timedelta(minutes=1))]
    assert upsert_candles(db_session, batch) == 2
    assert len(fetch(db_session)) == 2


def test_empty_batch(db_session):
    assert upsert_candles(db_session, []) == 0


def test_upsert_corrects_existing_candle(db_session):
    upsert_candles(db_session, [make_candle(T0, close="105")])
    upsert_candles(db_session, [make_candle(T0, close="108", base_volume=Decimal("20"))])

    [candle] = fetch(db_session)
    assert candle.close == Decimal("108")
    assert candle.base_volume == Decimal("20")


def test_results_in_chronological_order(db_session):
    times = [T0 + timedelta(minutes=m) for m in (2, 0, 1)]
    upsert_candles(db_session, [make_candle(t) for t in times])

    assert [c.open_time for c in fetch(db_session)] == sorted(times)


def test_time_range_filter_is_inclusive(db_session):
    times = [T0 + timedelta(minutes=m) for m in range(5)]
    upsert_candles(db_session, [make_candle(t) for t in times])

    result = fetch(db_session, start_time=times[1], end_time=times[3])
    assert [c.open_time for c in result] == times[1:4]


def test_limit(db_session):
    upsert_candles(db_session, [make_candle(T0 + timedelta(minutes=m)) for m in range(5)])
    assert len(fetch(db_session, limit=3)) == 3


@pytest.mark.parametrize("limit", [0, -1])
def test_invalid_limit_rejected(db_session, limit):
    with pytest.raises(ValueError):
        fetch(db_session, limit=limit)


def test_latest_candle(db_session):
    upsert_candles(db_session, [make_candle(T0), make_candle(T0 + timedelta(minutes=1))])
    assert get_latest_candle(db_session, **key()).open_time == T0 + timedelta(minutes=1)


def test_latest_candle_none_when_empty(db_session):
    assert get_latest_candle(db_session, **key()) is None


def test_identity_isolates_exchanges_and_market_types(db_session):
    upsert_candles(
        db_session,
        [
            make_candle(T0),
            make_candle(T0, exchange_market_id=MARKETS["bybit_spot"], close="107"),
            make_candle(T0, exchange_market_id=MARKETS["binance_perp"], close="108"),
        ],
    )

    [binance_spot] = fetch(db_session)
    assert binance_spot.close == Decimal("105")
    [bybit] = get_candles(db_session, MARKETS["bybit_spot"], INTERVAL)
    [perp] = get_candles(db_session, MARKETS["binance_perp"], INTERVAL)
    assert (bybit.close, perp.close) == (Decimal("107"), Decimal("108"))
    assert len({binance_spot.id, bybit.id, perp.id}) == 3


def test_identity_isolates_intervals(db_session):
    upsert_candles(db_session, [make_candle(T0), make_candle(T0, interval="5m", close="107",
                                                             close_time=T0 + timedelta(minutes=4))])
    [one_minute] = fetch(db_session)
    [five_minute] = get_candles(db_session, MARKETS["binance_spot"], "5m")
    assert (one_minute.close, five_minute.close) == (Decimal("105"), Decimal("107"))


def test_unknown_exchange_market_is_rejected_by_the_foreign_key(db_session):
    with pytest.raises(IntegrityError, match="market_candles_exchange_market_id_fkey"):
        with db_session.begin_nested():
            upsert_candles(db_session, [make_candle(T0, exchange_market_id=2_000_000_000)])


@pytest.mark.parametrize("overrides, constraint", [
    ({"interval": "1M"}, "ck_market_candles_interval"),
    ({"close_time": T0}, "ck_market_candles_close_after_open"),
    ({"low": Decimal("0")}, "ck_market_candles_prices"),
    ({"high": Decimal("99")}, "ck_market_candles_prices"),
    ({"low": Decimal("106")}, "ck_market_candles_prices"),
    ({"base_volume": Decimal("-1")}, "ck_market_candles_volumes"),
    ({"quote_volume": Decimal("-1")}, "ck_market_candles_volumes"),
    ({"trade_count": -1}, "ck_market_candles_trade_count"),
])
def test_check_constraints_reject_invalid_candles(db_session, overrides, constraint):
    with pytest.raises(IntegrityError, match=constraint):
        with db_session.begin_nested():
            upsert_candles(db_session, [make_candle(T0, **overrides)])
    assert fetch(db_session) == []


NUMERIC_COLUMNS = ("open", "high", "low", "close", "base_volume", "quote_volume")


@pytest.mark.parametrize("column", NUMERIC_COLUMNS)
def test_nan_is_rejected_by_the_finite_check(db_session, column):
    # NUMERIC(p,s) stores NaN, which compares greater than every number, so before
    # ck_market_candles_finite a NaN high or volume passed every other CHECK. PostgreSQL
    # evaluates CHECKs in name order, so the finite check reports first.
    with pytest.raises(IntegrityError) as error:
        with db_session.begin_nested():
            upsert_candles(db_session, [make_candle(T0, **{column: Decimal("NaN")})])
    assert error.value.orig.diag.constraint_name == "ck_market_candles_finite"
    assert fetch(db_session) == []


@pytest.mark.parametrize("value", ["Infinity", "-Infinity"])
@pytest.mark.parametrize("column", NUMERIC_COLUMNS)
def test_infinities_are_rejected_by_the_column_type(db_session, column, value):
    # A constrained NUMERIC(p,s) cannot hold an infinite value: rejected with SQLSTATE
    # 22003 before any CHECK runs (the finite CHECK only matters if the type changes).
    with pytest.raises(DataError) as error:
        with db_session.begin_nested():
            upsert_candles(db_session, [make_candle(T0, **{column: Decimal(value)})])
    assert error.value.orig.sqlstate == "22003"
    assert "infinite" in str(error.value.orig)
    assert fetch(db_session) == []


@pytest.mark.parametrize("value, error_type", [("NaN", IntegrityError),
                                               ("Infinity", DataError)])
def test_non_finite_value_rejected_on_conflict_update_too(db_session, value, error_type):
    upsert_candles(db_session, [make_candle(T0)])
    with pytest.raises(error_type):
        with db_session.begin_nested():
            upsert_candles(db_session, [make_candle(T0, high=Decimal(value))])
    [candle] = fetch(db_session)
    assert candle.high == Decimal("110")


def test_finite_check_also_rejects_infinity_when_the_type_would_allow_it(db_session):
    # Defence in depth: evaluate the exact CHECK expression on unconstrained NUMERIC values.
    from backend.database.models.market_candle import MARKET_CANDLE_CHECKS
    condition = MARKET_CANDLE_CHECKS["ck_market_candles_finite"]
    sql = (f"SELECT ({condition}) FROM (SELECT CAST(:v AS numeric) AS open, 1::numeric AS high, "
           "1::numeric AS low, 1::numeric AS close, 1::numeric AS base_volume, "
           "1::numeric AS quote_volume) AS candle")
    results = {v: db_session.execute(text(sql), {"v": v}).scalar_one()
               for v in ("NaN", "Infinity", "-Infinity", "1", "0.000000000001")}
    assert results == {"NaN": False, "Infinity": False, "-Infinity": False, "1": True,
                       "0.000000000001": True}


def test_extreme_finite_values_are_accepted(db_session):
    extreme = make_candle(T0, open=Decimal("999999999999999999.999999999999"),
                          high=Decimal("999999999999999999.999999999999"),
                          low=Decimal("0.000000000001"), close=Decimal("0.000000000001"),
                          base_volume=Decimal("0"),
                          quote_volume=Decimal("99999999999999999999.999999999999999999"))
    assert upsert_candles(db_session, [extreme]) == 1
    [candle] = fetch(db_session)
    assert (candle.high, candle.low, candle.quote_volume) == (
        extreme["high"], extreme["low"], extreme["quote_volume"])
    assert all(getattr(candle, c).is_finite() for c in NUMERIC_COLUMNS)


def test_trade_count_may_be_null(db_session):
    assert upsert_candles(db_session, [make_candle(T0, trade_count=None)]) == 1
    assert fetch(db_session)[0].trade_count is None


# --- Upsert correctness (audit finding H5, fixed in T2.5) --------------------


def test_duplicate_keys_within_one_batch(db_session):
    upsert_candles(db_session, [make_candle(T0, close="105"), make_candle(T0, close="106")])
    [candle] = fetch(db_session)
    assert candle.close == Decimal("106")


def test_closed_candle_is_not_reopened(db_session):
    upsert_candles(db_session, [make_candle(T0, is_closed=True)])
    upsert_candles(db_session, [make_candle(T0, is_closed=False, close="99")])
    [candle] = fetch(db_session)
    assert candle.is_closed is True
    assert candle.close == Decimal("105")  # open snapshot did not overwrite values


def test_open_candle_is_closed_and_closed_candle_can_be_corrected(db_session):
    upsert_candles(db_session, [make_candle(T0, is_closed=False, close="101")])
    assert upsert_candles(db_session, [make_candle(T0, is_closed=True, close="102")]) == 1
    assert upsert_candles(db_session, [make_candle(T0, is_closed=True, close="103")]) == 1
    [candle] = fetch(db_session)
    assert candle.is_closed is True and candle.close == Decimal("103")


def test_rowcount_counts_only_inserted_or_changed_rows(db_session):
    batch = [make_candle(T0 + timedelta(minutes=m)) for m in range(3)]
    assert upsert_candles(db_session, batch) == 3
    assert upsert_candles(db_session, batch) == 0  # identical data: no-op
    batch[1] = make_candle(T0 + timedelta(minutes=1), close="109")
    assert upsert_candles(db_session, batch) == 1


def test_large_batch_beyond_parameter_limit(db_session):
    n = 10_000  # 140,000 parameters if sent as one statement
    batch = [make_candle(T0 + timedelta(minutes=m)) for m in range(n)]
    assert upsert_candles(db_session, batch) == n
    assert len(fetch(db_session)) == n
