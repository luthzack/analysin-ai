"""PostgresCandleStore and PostgresCandleReader on the dedicated test database.

All sessions come from `db_session_factory`: they share one connection and one
outer transaction that is rolled back after each test, while each store call
commits (releases) its own SAVEPOINT exactly as it would commit in production.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text

from _ingestion_fakes import MemoryCandleStore, Venue
from backend.core.errors import ValidationError
from backend.database import candle_store as candle_store_module
from backend.database.candle_store import (
    PostgresCandleReader,
    PostgresCandleStore,
    SessionOwnershipError,
)
from backend.database.models.asset import Asset
from backend.exchanges.base import MarketType, PaginationMode
from backend.ingestion.sync import MarketRef, backfill, repair_gaps, sync_latest
from backend.market.candles import Candle
from backend.services.market_analysis import analyze_market

pytestmark = pytest.mark.integration

T0 = datetime(2026, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)
BYBIT = MarketRef("BYBIT", MarketType.SPOT, "BTCUSDT")  # FAKE venue name below
MARKET = MarketRef("FAKE", MarketType.SPOT, "BTCUSDT")
BANGKOK = timezone(timedelta(hours=7))


def candle(hour, close="105", closed=True, trade_count=None, **kw):
    t = T0 + hour * H
    c = Candle(t, t + H - timedelta(milliseconds=1), Decimal("100"), Decimal("110"),
               Decimal("95"), Decimal(close), Decimal("1.5"), Decimal("150"), trade_count, closed)
    return replace(c, **kw)


def series(hours, missing=()):
    return [candle(h) for h in range(hours) if h not in set(missing)]


def at(hour):
    return lambda: T0 + hour * H + timedelta(minutes=30)


@pytest.fixture
def store(db_session_factory):
    return PostgresCandleStore(db_session_factory)


@pytest.fixture
def reader(db_session_factory):
    return PostgresCandleReader(db_session_factory)


def hours(times):
    return [int((t - T0) / H) for t in times]


def stored_hours(store, market=MARKET, interval="1h"):
    return hours(store.open_times_between(market, interval, T0, T0 + 10_000 * H))


# --- round trips and change counts ------------------------------------------

def test_round_trip_preserves_decimals_null_and_int_trade_counts(store, reader):
    exact = candle(0, open=Decimal("999999999999999999.999999999999"),
                   high=Decimal("999999999999999999.999999999999"),
                   low=Decimal("0.000000000001"), close=Decimal("1.000000000001"),
                   base_volume=Decimal("99999999999999999999.999999999999999999"),
                   quote_volume=Decimal("0.000000000000000001"))
    batch = [exact, candle(1, trade_count=42), candle(2, trade_count=None)]
    assert store.upsert(BYBIT, "1h", batch) == 3
    back = reader.recent_candles(BYBIT, "1h", 10)
    assert back == batch  # Decimal equality is exact; no rounding happened
    assert [c.trade_count for c in back] == [None, 42, None]
    assert all(c.open_time.utcoffset() == timedelta(0) for c in back)


@pytest.mark.parametrize("before, after, changed", [
    (None, None, 0),
    (None, 5, 1),
    (5, None, 1),
    (5, 5, 0),
    (5, 6, 1),
])
def test_trade_count_change_counts(store, reader, before, after, changed):
    assert store.upsert(BYBIT, "1h", [candle(0, trade_count=before)]) == 1
    assert store.upsert(BYBIT, "1h", [candle(0, trade_count=after)]) == changed
    [stored] = reader.recent_candles(BYBIT, "1h", 1)
    assert stored.trade_count == after


def test_upsert_semantics_match_the_contract(store, reader):
    assert store.upsert(BYBIT, "1h", [candle(0, closed=False, close="101")]) == 1
    assert store.upsert(BYBIT, "1h", [candle(0, closed=False, close="101")]) == 0  # no-op
    assert store.upsert(BYBIT, "1h", [candle(0, closed=True, close="102")]) == 1   # closes
    assert store.upsert(BYBIT, "1h", [candle(0, closed=False, close="99")]) == 0   # no reopen
    assert store.upsert(BYBIT, "1h", [candle(0, closed=True, close="103")]) == 1   # correction
    [stored] = reader.recent_candles(BYBIT, "1h", 1)
    assert stored.is_closed is True and stored.close == Decimal("103")


def test_duplicates_within_one_batch_closed_wins(store, reader):
    batch = [candle(0, close="101"), candle(0, closed=False, close="108"), candle(0, close="102")]
    assert store.upsert(BYBIT, "1h", batch) == 1
    [stored] = reader.recent_candles(BYBIT, "1h", 1)
    assert stored.close == Decimal("102") and stored.is_closed


def test_invalid_candle_writes_nothing(store):
    good = [candle(h) for h in range(3)]
    with pytest.raises(ValidationError):
        store.upsert(BYBIT, "1h", good + [candle(3, low=Decimal("0.0000000000001"),
                                                  open=Decimal("1"), close=Decimal("1"),
                                                  high=Decimal("1"))])
    assert stored_hours(store, BYBIT) == []


# --- transactions: per-call durability and rollback --------------------------

def test_failure_inside_one_call_rolls_back_that_call_only(store, monkeypatch):
    assert store.upsert(BYBIT, "1h", [candle(0), candle(1)]) == 2
    real = candle_store_module.upsert_candles

    def write_then_fail(session, rows):
        real(session, rows)  # rows reach the database inside this call's transaction
        raise ConnectionError("simulated failure after writing")

    monkeypatch.setattr(candle_store_module, "upsert_candles", write_then_fail)
    with pytest.raises(ConnectionError):
        store.upsert(BYBIT, "1h", [candle(2), candle(3)])
    assert stored_hours(store, BYBIT) == [0, 1]  # earlier call durable, failed call gone


def _spy(session, calls):
    """Record commit/close/rollback calls on a real Session instance."""
    for name in ("commit", "close", "rollback"):
        real = getattr(session, name)
        setattr(session, name, lambda real=real, name=name: (calls.append(name), real())[1])


def test_caller_owned_session_with_pending_work_is_refused(store, db_session_factory):
    caller = db_session_factory()
    asset = Asset(symbol="UOW", name="Caller-owned", coingecko_id="caller-owned")
    caller.add(asset)
    calls: list[str] = []
    _spy(caller, calls)
    hijacking = PostgresCandleStore(lambda: caller)  # factory hands out the caller's session
    try:
        with pytest.raises(SessionOwnershipError):
            hijacking.upsert(BYBIT, "1h", [candle(0)])
        with pytest.raises(SessionOwnershipError):
            PostgresCandleReader(lambda: caller).recent_candles(BYBIT, "1h", 5)
        assert calls == []                         # no commit, rollback or close
        assert asset in caller.new                 # pending caller work untouched
        assert asset in caller                     # not expunged, so the session was not closed
        assert stored_hours(store, BYBIT) == []    # nothing was written
        assert store.upsert(BYBIT, "1h", [candle(0)]) == 1  # a proper factory still works
        assert asset in caller.new
    finally:
        caller.rollback()
        caller.close()


def test_caller_session_inside_a_transaction_is_refused(db_session_factory):
    caller = db_session_factory()
    caller.execute(text("SELECT 1"))  # caller has begun its own transaction
    calls: list[str] = []
    _spy(caller, calls)
    try:
        assert caller.in_transaction()
        with pytest.raises(SessionOwnershipError):
            PostgresCandleStore(lambda: caller).latest_open_time(BYBIT, "1h")
        assert calls == [] and caller.in_transaction()
    finally:
        caller.rollback()
        caller.close()


class FailAfter:
    """Delegates to a store but raises on upsert number `n + 1` (a crash mid-backfill)."""

    def __init__(self, store, n):
        self.store, self.n, self.calls = store, n, 0

    def latest_open_time(self, *a):
        return self.store.latest_open_time(*a)

    def open_times_between(self, *a):
        return self.store.open_times_between(*a)

    def upsert(self, *a):
        if self.n is not None and self.calls >= self.n:
            raise ConnectionError("simulated crash")
        self.calls += 1
        return self.store.upsert(*a)


@pytest.mark.parametrize("mode", [PaginationMode.NEXT_AVAILABLE, PaginationMode.FIXED_WINDOW])
def test_interrupted_backfill_keeps_written_chunks_and_resumes(store, mode):
    venue = Venue(mode, series(300))
    crashing = FailAfter(store, 2)
    with pytest.raises(ConnectionError):
        backfill(venue, crashing, MARKET, "1h", T0, now=at(299), chunk_candles=50)
    assert stored_hours(store) == list(range(100))  # two committed chunks survived

    crashing.n = None
    resumed = backfill(venue, crashing, MARKET, "1h", T0, now=at(299), chunk_candles=50)
    assert stored_hours(store) == list(range(300))
    assert resumed.written == 200 and resumed.exchange_gaps == []


# --- parity with the executable specification (MemoryCandleStore) ------------

def _scenario(store):
    venue = Venue(PaginationMode.FIXED_WINDOW, series(300, missing=range(150, 180)))
    first = backfill(venue, store, MARKET, "1h", T0, end=T0 + 99 * H, now=at(299))
    later = backfill(venue, store, MARKET, "1h", T0, now=at(299), chunk_candles=60)
    venue.data.update({c.open_time: c for c in series(300)})  # exchange fills the outage
    repaired = repair_gaps(venue, store, MARKET, "1h", T0, T0 + 299 * H, now=at(299))
    synced = sync_latest(venue, store, MARKET, "1h", now=at(299))
    summary = [(r.fetched, r.written, [(g.first_missing, g.count) for g in r.exchange_gaps])
               for r in (first, later, repaired, synced)]
    return summary, store.open_times_between(MARKET, "1h", T0, T0 + 299 * H)


def test_backfill_repair_sync_match_memory_store(store):
    assert _scenario(store) == _scenario(MemoryCandleStore())


# --- reads: identity isolation and inclusive boundaries ----------------------

def test_identity_isolation(store, reader):
    store.upsert(BYBIT, "1h", [candle(0), candle(1)])
    others = [MarketRef("OKX", MarketType.SPOT, "BTCUSDT"),
              MarketRef("BYBIT", MarketType.PERP_LINEAR, "BTCUSDT"),
              MarketRef("BYBIT", MarketType.SPOT, "ETHUSDT")]
    for other in others:
        store.upsert(other, "1h", [candle(5)])
    store.upsert(BYBIT, "4h", [Candle(T0 + 8 * H, T0 + 12 * H - timedelta(milliseconds=1),
                                      *(Decimal(v) for v in ("100", "110", "95", "105", "1",
                                                             "100")), None, True)])
    assert store.latest_open_time(BYBIT, "1h") == T0 + H
    assert stored_hours(store, BYBIT) == [0, 1]
    assert [c.open_time for c in reader.recent_candles(BYBIT, "1h", 10)] == [T0, T0 + H]
    assert store.latest_open_time(BYBIT, "4h") == T0 + 8 * H


def test_latest_open_time_empty(store):
    assert store.latest_open_time(BYBIT, "1h") is None


def test_open_times_between_inclusive_sorted_and_utc(store):
    store.upsert(BYBIT, "1h", [candle(h) for h in (4, 0, 3, 1, 2)])
    start, end = (T0 + H).astimezone(BANGKOK), (T0 + 3 * H).astimezone(BANGKOK)
    times = store.open_times_between(BYBIT, "1h", start, end)
    assert hours(times) == [1, 2, 3]  # both bounds included
    assert all(t.utcoffset() == timedelta(0) for t in times)
    assert store.open_times_between(BYBIT, "1h", T0 + 5 * H, T0 + 9 * H) == []


# --- reader: ordering, limits, cutoff, open candles ---------------------------

@pytest.fixture
def ten_hours(store):
    store.upsert(BYBIT, "1h", [candle(h) for h in range(9)] + [candle(9, closed=False)])


def test_reader_most_recent_n_oldest_first(reader, ten_hours):
    assert hours(c.open_time for c in reader.recent_candles(BYBIT, "1h", 3)) == [7, 8, 9]
    assert hours(c.open_time for c in reader.recent_candles(BYBIT, "1h", 50)) == list(range(10))


def test_reader_empty(reader):
    assert reader.recent_candles(BYBIT, "1h", 5) == []


def test_reader_returns_open_candles_without_until(reader, ten_hours):
    latest = reader.recent_candles(BYBIT, "1h", 1)[0]
    assert latest.open_time == T0 + 9 * H and latest.is_closed is False


@pytest.mark.parametrize("until, last_hour", [
    (T0 + 5 * H, 4),                                       # 4h candle ends exactly at 5h: included
    (T0 + 5 * H - timedelta(milliseconds=1), 3),           # 4h candle has not ended yet
    (T0 + 5 * H + timedelta(minutes=30), 4),               # 5h candle still running
    (T0 + 10 * H, 9),                                      # everything has ended
])
def test_reader_point_in_time_cutoff(reader, ten_hours, until, last_hour):
    rows = reader.recent_candles(BYBIT, "1h", 3, until=until)
    assert hours(c.open_time for c in rows) == [last_hour - 2, last_hour - 1, last_hour]
    assert all(c.open_time + H <= until for c in rows)


def test_reader_until_normalised_from_other_timezone(reader, ten_hours):
    utc = reader.recent_candles(BYBIT, "1h", 3, until=T0 + 5 * H)
    local = reader.recent_candles(BYBIT, "1h", 3, until=(T0 + 5 * H).astimezone(BANGKOK))
    assert utc == local


def test_reader_until_before_all_data(reader, ten_hours):
    assert reader.recent_candles(BYBIT, "1h", 5, until=T0 + 30 * timedelta(minutes=1)) == []


# --- analysis on stored candles ----------------------------------------------

def test_analysis_runs_on_stored_candles_with_point_in_time_cutoff(store, reader):
    rising = [candle(h, open=Decimal(100 + h), high=Decimal(101 + h), low=Decimal(99 + h),
                     close=Decimal(100 + h)) for h in range(120)]
    store.upsert(BYBIT, "1h", rising)
    report = analyze_market(reader, BYBIT, "1h", until=T0 + 100 * H, now=at(500))
    assert report.as_of == T0 + 100 * H  # last eligible candle: 99h, ended at 100h
    assert report.candle_count == 100
    assert not any("stale" in w.lower() for w in report.warnings)


# --- MarketRef -> exchange_markets resolution (T3.2, TD-51) -------------------------

def _markets(db_session_factory, native_symbol="BTCUSDT"):
    with db_session_factory() as session:
        return [tuple(r) for r in session.execute(text(
            "SELECT exchange, market_type, native_symbol, base_asset_id, quote_asset_id, "
            "settle_asset_id, is_trading, tick_size, step_size, contract_size "
            "FROM exchange_markets WHERE native_symbol = :s ORDER BY exchange, market_type"),
            {"s": native_symbol}).all()]


def _market_id(db_session_factory, market):
    with db_session_factory() as session:
        return session.scalar(text(
            "SELECT id FROM exchange_markets WHERE exchange = :e AND market_type = :t "
            "AND native_symbol = :s"),
            {"e": market.exchange, "t": market.market_type.value, "s": market.native_symbol})


def test_first_upsert_creates_one_identity_only_market(store, db_session_factory):
    assert _markets(db_session_factory) == []
    assert store.upsert(BYBIT, "1h", [candle(0)]) == 1
    assert store.upsert(BYBIT, "1h", [candle(1)]) == 1
    assert store.upsert(BYBIT, "4h", [candle(0, close_time=T0 + 4 * H - timedelta(seconds=1))]) == 1
    # One row per market (not per interval or call); no asset mapping or metadata inferred.
    assert _markets(db_session_factory) == [
        ("BYBIT", "SPOT", "BTCUSDT", None, None, None, None, None, None, None)]
    with db_session_factory() as session:
        keyed = session.execute(text(
            "SELECT DISTINCT exchange_market_id FROM market_candles")).scalars().all()
    assert keyed == [_market_id(db_session_factory, BYBIT)]


def test_reads_of_an_unknown_market_create_nothing(store, reader, db_session_factory):
    assert store.latest_open_time(BYBIT, "1h") is None
    assert store.open_times_between(BYBIT, "1h", T0, T0 + 10 * H) == []
    assert reader.recent_candles(BYBIT, "1h", 5) == []
    assert _markets(db_session_factory) == []


def test_same_native_symbol_isolated_by_exchange_and_market_type(store, reader,
                                                                  db_session_factory):
    perp = MarketRef("BYBIT", MarketType.PERP_LINEAR, "BTCUSDT")
    other = MarketRef("OKXTEST", MarketType.SPOT, "BTCUSDT")
    store.upsert(BYBIT, "1h", [candle(0, close="101")])
    store.upsert(perp, "1h", [candle(0, close="102"), candle(1, close="102")])
    store.upsert(other, "1h", [candle(5, close="103")])
    assert [c.close for c in reader.recent_candles(BYBIT, "1h", 9)] == [Decimal("101")]
    assert [c.close for c in reader.recent_candles(perp, "1h", 9)] == [Decimal("102")] * 2
    assert hours(c.open_time for c in reader.recent_candles(other, "1h", 9)) == [5]
    assert store.latest_open_time(perp, "1h") == T0 + H
    assert [m[:3] for m in _markets(db_session_factory)] == [
        ("BYBIT", "PERP_LINEAR", "BTCUSDT"), ("BYBIT", "SPOT", "BTCUSDT"),
        ("OKXTEST", "SPOT", "BTCUSDT")]


def test_existing_mapped_market_is_reused_and_left_untouched(store, reader, db_session_factory):
    with db_session_factory() as session, session.begin():
        asset = Asset(symbol="BTC", name="Bitcoin", coingecko_id="t32-store-bitcoin")
        session.add(asset)
        session.flush()
        session.execute(text(
            "INSERT INTO exchange_markets (exchange, market_type, native_symbol, base_asset_id, "
            "is_trading, tick_size) VALUES ('BYBIT', 'SPOT', 'BTCUSDT', :a, true, 0.01)"),
            {"a": asset.id})
        asset_id = asset.id
    before = _markets(db_session_factory)
    assert store.upsert(BYBIT, "1h", [candle(0)]) == 1
    assert _markets(db_session_factory) == before == [
        ("BYBIT", "SPOT", "BTCUSDT", asset_id, None, None, True, Decimal("0.01"), None, None)]
    assert len(reader.recent_candles(BYBIT, "1h", 5)) == 1


def test_failed_first_upsert_leaves_no_market_row(store, db_session_factory, monkeypatch):
    def fail(session, rows):
        raise ConnectionError("simulated failure after resolving the market")

    monkeypatch.setattr(candle_store_module, "upsert_candles", fail)
    with pytest.raises(ConnectionError):
        store.upsert(BYBIT, "1h", [candle(0)])
    assert _markets(db_session_factory) == []  # market row rolled back with the candles


def test_invalid_market_type_or_batch_resolves_nothing(store, db_session_factory):
    with pytest.raises(ValidationError):
        store.upsert(MarketRef("BYBIT", "OPTION", "BTCUSDT"), "1h", [candle(0)])
    with pytest.raises(ValidationError):
        store.upsert(BYBIT, "1h", [candle(0), candle(1, low=Decimal("0"))])
    assert store.upsert(BYBIT, "1h", []) == 0
    assert _markets(db_session_factory) == []
