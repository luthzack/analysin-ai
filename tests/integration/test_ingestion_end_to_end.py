"""T5.7: end-to-end ingestion on the dedicated test database.

Real adapters (Binance, Bybit, OKX) -> real HTTP client -> httpx.MockTransport
serving deterministic simulated exchanges (tests/_exchange_simulators.py) ->
real ingestion (backfill / repair_gaps / sync_latest) -> PostgresCandleStore ->
PostgreSQL -> PostgresCandleReader. Only the HTTP boundary is simulated.

Isolation vs production semantics: store calls use their existing per-call
transaction boundary (TD-51). Here each call's commit releases a SAVEPOINT,
which makes its completed writes visible to subsequent sessions within the
outer transaction of `db_connection`; that outer transaction is rolled back
after each test, so nothing persists beyond it. This does not prove a real
durable COMMIT or recovery after a crash.
"""

from dataclasses import dataclass
from datetime import timedelta, timezone

import httpx
import pytest
from sqlalchemy import func, select, text

from _exchange_simulators import (
    H,
    T0,
    BinanceSimulator,
    BybitSimulator,
    OkxSimulator,
    SimulatedExchange,
    SimulatedMarket,
    at,
    final_values,
)
from backend.core.errors import ExternalServiceError, RateLimitedError
from backend.database.candle_store import PostgresCandleReader, PostgresCandleStore
from backend.database.models.exchange_market import ExchangeMarket
from backend.database.models.market_candle import MarketCandle
from backend.exchanges.base import ExchangeAdapter, MarketType
from backend.exchanges.binance import BinanceAdapter
from backend.exchanges.bybit import BybitAdapter
from backend.exchanges.http import ExchangeHttpClient
from backend.exchanges.okx import OkxAdapter
from backend.ingestion.sync import MarketRef, backfill, repair_gaps, sync_latest
from backend.market.candles import Candle, Gap, classify_gaps

pytestmark = pytest.mark.integration

INTERVAL = "1h"


def _client(service: str, transport: httpx.MockTransport) -> ExchangeHttpClient:
    return ExchangeHttpClient(service, f"https://{service.lower()}.test", transport=transport,
                              min_request_interval=0, sleep=lambda _s: None)


@dataclass(frozen=True)
class Case:
    name: str
    simulator: type[SimulatedExchange]
    symbol: str
    reports_trade_count: bool
    identity: dict[str, str]  # request params the exchange expects for SPOT BTC/USDT 1h

    def build(self, market: SimulatedMarket) -> tuple[SimulatedExchange, ExchangeAdapter]:
        venue = self.simulator(market, self.identity)
        transport = venue.transport()
        if self.name == "BINANCE":
            adapter = BinanceAdapter(_client("BINANCE", transport), _client("BINANCE", transport),
                                     now=market.clock)
        elif self.name == "BYBIT":
            adapter = BybitAdapter(_client("BYBIT", transport), now=market.clock)
        else:
            adapter = OkxAdapter(_client("OKX", transport))  # closed flag comes from `confirm`
        return venue, adapter

    @property
    def market(self) -> MarketRef:
        return MarketRef(self.name, MarketType.SPOT, self.symbol)


# identity params as documented by each exchange (independent of the adapters' own tables)
CASES = [
    Case("BINANCE", BinanceSimulator, "BTCUSDT", reports_trade_count=True,
         identity={"symbol": "BTCUSDT", "interval": "1h"}),
    Case("BYBIT", BybitSimulator, "BTCUSDT", reports_trade_count=False,
         identity={"category": "spot", "symbol": "BTCUSDT", "interval": "60"}),
    Case("OKX", OkxSimulator, "BTC-USDT", reports_trade_count=False,
         identity={"instId": "BTC-USDT", "bar": "1H"}),
]


@pytest.fixture(params=CASES, ids=lambda c: c.name)
def case(request) -> Case:
    return request.param


@pytest.fixture
def store(db_session_factory):
    return PostgresCandleStore(db_session_factory)


@pytest.fixture
def reader(db_session_factory):
    return PostgresCandleReader(db_session_factory)


# --- helpers: observable outcomes only ---------------------------------------

def hours(times) -> list[int]:
    return [int((t - T0) / H) for t in times]


def stored_hours(store, case) -> list[int]:
    return hours(store.open_times_between(case.market, INTERVAL, T0 - 1000 * H, T0 + 10_000 * H))


def row_count(db_session, case) -> int:
    """Rows physically present for this identity (duplicates would show up here)."""
    m = case.market
    return db_session.scalar(select(func.count()).select_from(MarketCandle).join(
        ExchangeMarket, ExchangeMarket.id == MarketCandle.exchange_market_id).where(
        ExchangeMarket.exchange == m.exchange, ExchangeMarket.market_type == m.market_type.value,
        ExchangeMarket.native_symbol == m.native_symbol, MarketCandle.interval == INTERVAL))


def expected(case, market: SimulatedMarket, hour: int) -> Candle:
    """The normalized candle the exchange's data must become (exchange-specific fields)."""
    v = market.served(hour)
    open_time = T0 + hour * H
    return Candle(open_time, open_time + H - timedelta(milliseconds=1), v.open, v.high, v.low,
                  v.close, v.base_volume, v.quote_volume,
                  v.trade_count if case.reports_trade_count else None, market.is_closed(hour))


def gaps(gap_list) -> list[tuple[int, int]]:
    return [(int((g.first_missing - T0) / H), g.count) for g in gap_list]


def ranges(result) -> list[tuple[int, int]]:
    return [(int((r.first_missing - T0) / H), int((r.last_missing - T0) / H))
            for r in result.fetched_ranges]


def windows(venue) -> list[tuple[int, int]]:
    return [(r.first_hour, r.last_hour) for r in venue.requests]


# --- simulator self-checks: identity params are enforced -------------------------

# which request param carries the symbol / the interval, per exchange
IDENTITY_PARAM = {"symbol": {"BINANCE": "symbol", "BYBIT": "symbol", "OKX": "instId"},
                  "interval": {"BINANCE": "interval", "BYBIT": "interval", "OKX": "bar"}}


@pytest.mark.parametrize("wrong", ["symbol", "interval"])
def test_simulator_rejects_wrong_identity_params(case, wrong):
    venue, adapter = case.build(SimulatedMarket(range(10), now=at(9)))
    symbol = "ETH" + case.symbol[3:] if wrong == "symbol" else case.symbol  # ETHUSDT / ETH-USDT
    interval = "4h" if wrong == "interval" else INTERVAL
    with pytest.raises(AssertionError, match="unexpected identity params") as error:
        adapter.fetch_candles(MarketType.SPOT, symbol, interval, T0, end=T0 + 5 * H, limit=5)
    assert repr(IDENTITY_PARAM[wrong][case.name]) in str(error.value)  # names the bad param
    assert venue.requests == []  # rejected before any window was served


RAW_WINDOWS = {  # a valid window but no identity params at all
    "BINANCE": {"startTime": "0", "endTime": "1", "limit": "5"},
    "BYBIT": {"start": "0", "end": "1", "limit": "5"},
    "OKX": {"before": "0", "after": "1", "limit": "5"},
}


def test_simulator_rejects_missing_identity_params(case):
    venue = case.simulator(SimulatedMarket(range(10), now=at(9)), case.identity)
    with httpx.Client(transport=venue.transport(), base_url="https://exchange.test") as raw:
        with pytest.raises(AssertionError, match="None = missing"):
            raw.get(venue.path, params=RAW_WINDOWS[case.name])
    assert venue.requests == []


def test_target_is_the_dedicated_test_database(db_connection):
    assert db_connection.execute(text("SELECT current_database()")).scalar().endswith("_test")


# --- A: historical backfill ----------------------------------------------------

# listed at hour 150, latest hour 2549 (running): range 0..2549, 2400 candles available
FIRST_WINDOWS = {
    "BINANCE": [(0, 2549), (1150, 2549), (2150, 2549)],       # NEXT_AVAILABLE: skips pre-listing
    "BYBIT": [(0, 999), (1000, 1999), (2000, 2549)],          # FIXED_WINDOW, 1000 per window
    "OKX": [(s, min(s + 99, 2549)) for s in range(0, 2550, 100)],  # FIXED_WINDOW, 100 per window
}
EMPTY_PAGES = {"BINANCE": 0, "BYBIT": 0, "OKX": 1}  # OKX window 0..99 is entirely pre-listing


def test_backfill_from_before_listing_persists_and_reads_back(case, store, reader):
    market = SimulatedMarket(range(150, 2550), now=at(2549))
    venue, adapter = case.build(market)
    bangkok = timezone(timedelta(hours=7))
    result = backfill(adapter, store, case.market, INTERVAL, T0.astimezone(bangkok),
                      now=market.clock)

    assert windows(venue) == FIRST_WINDOWS[case.name]
    assert sum(1 for r in venue.requests if r.rows == 0) == EMPTY_PAGES[case.name]
    assert result.requests == len(FIRST_WINDOWS[case.name])
    assert result.fetched == result.written == 2400
    assert result.unavailable_before == Gap(T0, T0 + 149 * H, 150)
    assert result.exchange_gaps == [] and result.unavailable_after is None

    assert stored_hours(store, case) == list(range(150, 2550))
    back = reader.recent_candles(case.market, INTERVAL, 5000)
    assert back == [expected(case, market, h) for h in range(150, 2550)]  # oldest first, exact
    assert all(c.open_time.utcoffset() == timedelta(0) for c in back)
    assert back[-1].is_closed is False and all(c.is_closed for c in back[:-1])
    assert (back[0].trade_count is None) is (not case.reports_trade_count)


def test_backfill_rerun_is_idempotent(case, store, db_session):
    market = SimulatedMarket(range(0, 1200), now=at(1199))
    venue, adapter = case.build(market)
    first = backfill(adapter, store, case.market, INTERVAL, T0, now=market.clock)
    assert first.written == 1200 and row_count(db_session, case) == 1200

    venue.requests.clear()
    again = backfill(adapter, store, case.market, INTERVAL, T0, now=market.clock)
    assert ranges(again) == [(1199, 1199)]  # only the running candle is re-checked
    assert windows(venue) == [(1199, 1199)]
    assert again.fetched == 1 and again.written == 0  # unchanged: nothing rewritten
    assert row_count(db_session, case) == 1200 and stored_hours(store, case) == list(range(1200))


def test_duplicate_and_out_of_range_rows_are_not_persisted(case, store, reader, db_session):
    market = SimulatedMarket(range(0, 1000), now=at(999))
    venue, adapter = case.build(market)
    venue.duplicate_rows, venue.overreach = True, 3  # misbehaving exchange pages
    result = backfill(adapter, store, case.market, INTERVAL, T0, end=T0 + 299 * H,
                      now=market.clock)
    assert result.written == 300 and row_count(db_session, case) == 300
    assert stored_hours(store, case) == list(range(300))  # nothing beyond the requested end
    assert reader.recent_candles(case.market, INTERVAL, 1000) == [
        expected(case, market, h) for h in range(300)]


# hours 1000..2199 missing: longer than one Bybit (1000) or OKX (100) window
LONG_OUTAGE_EMPTY_PAGES = {"BINANCE": 0, "BYBIT": 1, "OKX": 12}


def test_outage_longer_than_a_window_does_not_stop_paging(case, store):
    market = SimulatedMarket([h for h in range(2550) if not 1000 <= h < 2200], now=at(2549))
    venue, adapter = case.build(market)
    result = backfill(adapter, store, case.market, INTERVAL, T0, now=market.clock)
    assert sum(1 for r in venue.requests if r.rows == 0) == LONG_OUTAGE_EMPTY_PAGES[case.name]
    assert stored_hours(store, case) == list(range(1000)) + list(range(2200, 2550))
    assert gaps(result.exchange_gaps) == [(1000, 1200)]


# --- B: missing-candle detection and repair ------------------------------------

def test_gap_detected_and_repaired_within_requested_range(case, store, reader):
    market = SimulatedMarket(range(400), now=at(399))
    market.hidden = set(range(200, 250)) | set(range(300, 310))  # exchange outage
    venue, adapter = case.build(market)
    initial = backfill(adapter, store, case.market, INTERVAL, T0, now=market.clock)
    assert gaps(initial.exchange_gaps) == [(200, 50), (300, 10)]

    stored = store.open_times_between(case.market, INTERVAL, T0, T0 + 399 * H)
    report = classify_gaps(stored, INTERVAL, T0, T0 + 399 * H)  # existing detection on DB data
    assert gaps(report.internal) == [(200, 50), (300, 10)]

    before = reader.recent_candles(case.market, INTERVAL, 1000)
    market.hidden.clear()  # the exchange now serves the missing candles
    market.correct(100, close=final_values(100).close - 1)  # an unrelated stored candle changes
    venue.requests.clear()

    partial = repair_gaps(adapter, store, case.market, INTERVAL, T0, T0 + 260 * H,
                          now=market.clock)
    assert ranges(partial) == [(200, 249)]
    assert windows(venue) == [(200, 249)]  # only the missing range was requested
    assert partial.written == 50 and partial.exchange_gaps == []
    assert stored_hours(store, case) == [h for h in range(400) if not 300 <= h < 310]

    repaired = repair_gaps(adapter, store, case.market, INTERVAL, T0, T0 + 399 * H,
                           now=market.clock)
    assert ranges(repaired) == [(300, 309)] and repaired.written == 10
    assert stored_hours(store, case) == list(range(400))  # nothing outside 0..399

    after = {c.open_time: c for c in reader.recent_candles(case.market, INTERVAL, 1000)}
    for old in before:  # existing candles neither duplicated nor overwritten (incl. hour 100)
        assert after[old.open_time] == old
    for h in [*range(200, 250), *range(300, 310)]:
        assert after[T0 + h * H] == expected(case, market, h)


# --- C: incremental synchronization --------------------------------------------

def test_incremental_sync_appends_reconciles_and_is_idempotent(case, store, reader):
    market = SimulatedMarket(range(306), now=at(299))
    venue, adapter = case.build(market)
    backfill(adapter, store, case.market, INTERVAL, T0, now=market.clock)
    assert reader.recent_candles(case.market, INTERVAL, 1)[0].is_closed is False  # 299 running

    market.now = at(305)  # time passes: 299 closes, 300..305 appear (305 running)
    market.correct(298, close=final_values(298).close + 1)  # late correction of a closed candle
    venue.requests.clear()
    synced = sync_latest(adapter, store, case.market, INTERVAL, now=market.clock)

    assert synced.start == T0 + 297 * H  # latest stored (299) minus 2 reconciled candles
    assert ranges(synced) == [(297, 305)]
    assert all(r.first_hour >= 297 for r in venue.requests)
    assert synced.written == 8  # 298 corrected + 299 closed + 300..305 new; 297 unchanged
    assert stored_hours(store, case) == list(range(306))
    tail = reader.recent_candles(case.market, INTERVAL, 9)
    assert tail == [expected(case, market, h) for h in range(297, 306)]
    assert [c.is_closed for c in tail] == [True] * 8 + [False]

    venue.requests.clear()
    again = sync_latest(adapter, store, case.market, INTERVAL, now=market.clock)
    assert again.written == 0 and stored_hours(store, case) == list(range(306))
    assert reader.recent_candles(case.market, INTERVAL, 9) == tail


def test_stale_open_snapshot_cannot_reopen_a_closed_candle(case, store, reader):
    market = SimulatedMarket(range(306), now=at(305))
    _venue, adapter = case.build(market)
    backfill(adapter, store, case.market, INTERVAL, T0, now=market.clock)
    closed_303 = reader.recent_candles(case.market, INTERVAL, 3)[0]
    assert closed_303.open_time == T0 + 303 * H and closed_303.is_closed

    market.now = at(303)  # a lagging replica: serves 303 as a running snapshot again
    stale = sync_latest(adapter, store, case.market, INTERVAL, now=market.clock)
    assert ranges(stale) == [(303, 303)] and stale.fetched == 1
    assert stale.written == 0  # the open snapshot did not overwrite the closed candle
    assert reader.recent_candles(case.market, INTERVAL, 3)[0] == closed_303


# --- D: interrupted operation and recovery ----------------------------------------

def test_rate_limited_backfill_propagates_and_resumes_without_duplicates(case, store, reader,
                                                                         db_session):
    """T6.5 Step 1: a 429 asking for more than 60 s is not slept on inside the request;
    it propagates, the committed chunk stays, and a rerun completes the range."""
    market = SimulatedMarket(range(600), now=at(599))
    venue, adapter = case.build(market)
    venue.rate_limit_from_hour = 300  # the second chunk (300..599) is rate limited
    venue.retry_after = "120"

    with pytest.raises(RateLimitedError) as info:
        backfill(adapter, store, case.market, INTERVAL, T0, now=market.clock, chunk_candles=300)
    error = info.value
    assert (error.service, error.status_code, error.retry_after) == (case.name, 429, 120.0)
    assert error.retry_after_malformed is False
    assert venue.rate_limited == 1  # raised at once: no in-request retry, no wait
    assert stored_hours(store, case) == list(range(300))  # the first chunk is committed
    assert row_count(db_session, case) == 300

    venue.rate_limit_from_hour = None
    venue.requests.clear()
    resumed = backfill(adapter, store, case.market, INTERVAL, T0, now=market.clock,
                       chunk_candles=300)
    assert ranges(resumed) == [(299, 599)]  # resumes at the last persisted candle
    assert min(r.first_hour for r in venue.requests) == 299  # nothing earlier fetched again
    assert resumed.written == 300  # 300..599; 299 is unchanged
    assert stored_hours(store, case) == list(range(600))  # final range: 0..599, no holes
    assert row_count(db_session, case) == 600  # one row per candle: no duplicates
    assert reader.recent_candles(case.market, INTERVAL, 1000) == [
        expected(case, market, h) for h in range(600)]


def test_interrupted_backfill_resumes_from_last_persisted_candle(case, store, reader, db_session):
    market = SimulatedMarket(range(900), now=at(899))
    venue, adapter = case.build(market)
    venue.fail_from_hour = 600  # the exchange fails from the third chunk (600..899) on

    with pytest.raises(ExternalServiceError):
        backfill(adapter, store, case.market, INTERVAL, T0, now=market.clock, chunk_candles=300)
    assert venue.failures == 4  # the HTTP client retried, then gave up
    assert stored_hours(store, case) == list(range(600))  # chunks 1-2 committed by the store
    assert row_count(db_session, case) == 600

    venue.fail_from_hour = None
    venue.requests.clear()
    resumed = backfill(adapter, store, case.market, INTERVAL, T0, now=market.clock,
                       chunk_candles=300)
    assert ranges(resumed) == [(599, 899)]  # resumes at the last persisted candle
    assert min(r.first_hour for r in venue.requests) == 599  # nothing earlier is fetched again
    assert resumed.written == 300  # 600..899; 599 is unchanged
    assert row_count(db_session, case) == 900
    assert reader.recent_candles(case.market, INTERVAL, 1000) == [
        expected(case, market, h) for h in range(900)]
