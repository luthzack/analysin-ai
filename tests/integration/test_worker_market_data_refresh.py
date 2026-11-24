"""T6.6: worker jobs with market-data refresh on PostgreSQL (analysin_test).

Real worker (`run_once`), real refresher (`MarketDataRefresher` -> `backfill` ->
`PostgresCandleStore` -> `upsert_candles`), real BinanceAdapter and
ExchangeHttpClient over httpx.MockTransport serving the deterministic simulator
(tests/_exchange_simulators.py) or scripted faults: only the HTTP boundary is
simulated; no network is ever used. The analysis runs on the simulator's clock
(`analyze_market(now=...)`), so staleness is judged at simulated time.

Isolation: the job tests run inside the rolled-back outer transaction of
`db_connection`, as tests/integration/test_job_worker.py (nothing is committed;
inside one transaction `now()` is constant). The concurrency test needs separate
connections and real commits: it writes only candles of a reserved symbol,
requires none to exist beforehand, and deletes exactly those rows afterwards.
"""

import functools
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from _exchange_simulators import (
    T0,
    BinanceSimulator,
    SimulatedMarket,
    at,
    final_values,
    open_snapshot,
)
from backend.core.errors import ValidationError
from backend.database.candle_store import PostgresCandleReader, PostgresCandleStore
from backend.database.models.exchange_market import ExchangeMarket
from backend.database.models.job import Job
from backend.database.models.market_candle import MarketCandle
from backend.exchanges.base import MarketType
from backend.exchanges.binance import BinanceAdapter
from backend.exchanges.http import ExchangeHttpClient
from backend.ingestion.sync import MarketRef
from backend.jobs import worker
from backend.jobs.payload import AnalysisJobRequest
from backend.jobs.refresh import MarketDataRefresher, fallback_warning
from backend.jobs.result import report_to_result
from backend.jobs.service import create_analysis_job
from backend.jobs.worker import Outcome
from backend.market.candles import Candle
from backend.services.market_analysis import analyze_market

from test_job_recovery_concurrency import TEST_DATABASE, _assert_test_database

pytestmark = pytest.mark.integration

H = timedelta(hours=1)
SYMBOL = "T66REFRESHUSDT"  # not a real market: no stored candles can collide
MARKET = MarketRef("BINANCE", MarketType.SPOT, SYMBOL)
NOW_HOUR = 700  # simulated clock: half-way through hour 700 (that candle is running)
LOOKBACK = 300
WAIT = 30.0


def z(hour):
    """Result timestamp (UTC 'Z') of the open time T0 + hour."""
    return (T0 + hour * H).strftime("%Y-%m-%dT%H:%M:%SZ")


def client(transport):
    return ExchangeHttpClient("BINANCE", "https://binance.test", transport=transport,
                              min_request_interval=0, sleep=lambda _s: None)


class Venue:
    """Simulated Binance spot market for `symbol`, served to real adapters."""

    def __init__(self, symbol=SYMBOL, now_hour=NOW_HOUR, transport=None):
        self.market = SimulatedMarket(range(0, 1000), at(now_hour))
        self.exchange = BinanceSimulator(self.market, {"symbol": symbol, "interval": "1h"})
        self.transport = transport if transport is not None else self.exchange.transport()
        self.adapters = 0

    def adapter(self, exchange):
        assert exchange == "BINANCE"
        self.adapters += 1
        return BinanceAdapter(client(self.transport), client(self.transport),
                              now=self.market.clock)

    def refresher(self):
        return MarketDataRefresher(self.adapter, now=self.market.clock)

    def analyze(self):
        return functools.partial(analyze_market, now=self.market.clock)

    def windows(self):
        return [(r.first_hour, r.last_hour, r.rows) for r in self.exchange.requests]


def scripted(response=None, raises=None):
    def handle(request):
        if raises is not None:
            raise raises
        return response
    return httpx.MockTransport(handle)


def candle(hour, closed=True):
    final = final_values(hour)
    v = final if closed else open_snapshot(final)
    t = T0 + hour * H
    return Candle(t, t + H - timedelta(milliseconds=1), v.open, v.high, v.low, v.close,
                  v.base_volume, v.quote_volume, v.trade_count, closed)


def seed(factory, hours, *, open_hours=()):
    rows = [candle(h) for h in hours] + [candle(h, closed=False) for h in open_hours]
    assert PostgresCandleStore(factory).upsert(MARKET, "1h", rows) == len(rows)


def stored(factory, symbol=SYMBOL):
    with factory() as session:
        rows = session.scalars(select(MarketCandle).join(ExchangeMarket)
                               .where(ExchangeMarket.native_symbol == symbol)
                               .order_by(MarketCandle.open_time)).all()
        return [(int((r.open_time - T0) / H), r.is_closed, r.close) for r in rows]


def submit(factory, key, **overrides):
    request = AnalysisJobRequest.model_validate(
        {"exchange": "BINANCE", "symbol": SYMBOL, "interval": "1h", "lookback": LOOKBACK,
         **overrides})
    with factory() as session:
        return create_analysis_job(session, request, key).job.public_id


def job(factory, public_id):
    with factory() as session:
        return session.scalar(select(Job).where(Job.public_id == public_id))


def stale(result):
    return [w for w in result["warnings"] if w.startswith("Data may be stale")]


@pytest.fixture(autouse=True)
def no_foreign_due_jobs(db_session):
    """Claims take any due job: refuse to run if committed due jobs already exist."""
    due = db_session.scalar(text(
        "SELECT count(*) FROM jobs WHERE status = 'QUEUED' AND run_after <= now()"))
    assert due == 0, f"{due} due QUEUED job(s) already in the test database; not claiming"


# --- A/E: stale stored data; refresh disabled ------------------------------------------

def test_disabled_refresh_analyses_stored_candles_only(db_session_factory):
    seed(db_session_factory, range(300, 600))
    venue = Venue()
    public_id = submit(db_session_factory, "t66-off")
    outcome = worker.run_once(db_session_factory, "w", analyze=venue.analyze())
    assert outcome == worker.RunResult(Outcome.SUCCEEDED, public_id)
    result = job(db_session_factory, public_id).result
    assert (result["as_of"], result["candle_count"]) == (z(600), 300)  # unchanged, stale
    assert len(stale(result)) == 1 and result["warnings"] == stale(result)
    assert venue.adapters == 0 and venue.windows() == []
    assert len(stored(db_session_factory)) == 300
    expected = analyze_market(PostgresCandleReader(db_session_factory), MARKET, "1h",
                              lookback=LOOKBACK, now=venue.market.clock)
    assert result == report_to_result(expected)  # exactly the pre-T6.6 pipeline


def test_stale_stored_candles_are_refreshed_and_the_analysis_is_current(db_session_factory):
    seed(db_session_factory, range(300, 600))
    venue = Venue()
    public_id = submit(db_session_factory, "t66-stale")
    outcome = worker.run_once(db_session_factory, "w", analyze=venue.analyze(),
                              refresh=venue.refresher())
    assert outcome == worker.RunResult(Outcome.SUCCEEDED, public_id)
    assert venue.windows() == [(599, 700, 102)]  # latest stored re-checked + missing range
    rows = stored(db_session_factory)
    assert [h for h, _, _ in rows] == list(range(300, 701))  # one row per open time
    assert [h for h, closed, _ in rows if not closed] == [700]  # only the running candle
    result = job(db_session_factory, public_id).result
    assert result["result_schema_version"] == 1 and result["candle_count"] == 300
    assert result["as_of"] == z(700)  # end of candle 699, the latest closed one
    assert result["evidence"]["as_of"] == z(699)  # its open time (TD-57)
    assert result["warnings"] == []  # fresh: no stale warning, no refresh warning
    expected = analyze_market(PostgresCandleReader(db_session_factory), MARKET, "1h",
                              lookback=LOOKBACK, now=venue.market.clock)
    assert result == report_to_result(expected)


# --- B: empty database ------------------------------------------------------------------

def test_empty_database_is_backfilled_then_analysed(db_session_factory):
    venue = Venue()
    public_id = submit(db_session_factory, "t66-empty")
    outcome = worker.run_once(db_session_factory, "w", analyze=venue.analyze(),
                              refresh=venue.refresher())
    assert outcome == worker.RunResult(Outcome.SUCCEEDED, public_id)
    assert venue.windows() == [(400, 700, 301)] and venue.adapters == 1
    assert [h for h, _, _ in stored(db_session_factory)] == list(range(400, 701))
    result = job(db_session_factory, public_id).result
    assert (result["candle_count"], result["as_of"], result["warnings"]) == (300, z(700), [])


# --- C: a candle stored open ------------------------------------------------------------

def test_previously_open_candle_is_closed_without_a_duplicate_identity(db_session_factory):
    seed(db_session_factory, range(351, 650), open_hours=[650])
    assert stored(db_session_factory)[-1] == (650, False, open_snapshot(final_values(650)).close)
    venue = Venue()
    public_id = submit(db_session_factory, "t66-open")
    assert worker.run_once(db_session_factory, "w", analyze=venue.analyze(),
                           refresh=venue.refresher()).outcome is Outcome.SUCCEEDED
    assert venue.windows() == [(650, 700, 51)]  # the open candle is re-fetched
    rows = stored(db_session_factory)
    assert [h for h, _, _ in rows] == list(range(351, 701))
    assert rows[[h for h, _, _ in rows].index(650)] == (650, True, final_values(650).close)
    with db_session_factory() as session:
        duplicates = session.scalar(text(
            "SELECT count(*) - count(DISTINCT c.open_time) FROM market_candles AS c "
            "JOIN exchange_markets AS m ON m.id = c.exchange_market_id "
            "WHERE m.exchange = 'BINANCE' AND m.market_type = 'SPOT' AND m.native_symbol = :s "
            "AND c.interval = '1h'"), {"s": SYMBOL})
    assert duplicates == 0
    assert job(db_session_factory, public_id).result["as_of"] == z(700)


# --- D: historical analysis -------------------------------------------------------------

def test_historical_jobs_do_not_refresh_and_keep_point_in_time_results(db_session_factory):
    seed(db_session_factory, range(300, 600))
    venue = Venue()
    until = (T0 + 500 * H).isoformat()
    with_refresh = submit(db_session_factory, "t66-hist-on", until=until)
    assert worker.run_once(db_session_factory, "w", analyze=venue.analyze(),
                           refresh=venue.refresher()).outcome is Outcome.SUCCEEDED
    without = submit(db_session_factory, "t66-hist-off", until=until)
    assert worker.run_once(db_session_factory, "w").outcome is Outcome.SUCCEEDED
    assert venue.adapters == 0 and venue.windows() == []  # nothing fetched
    assert len(stored(db_session_factory)) == 300
    result = job(db_session_factory, with_refresh).result
    assert result == job(db_session_factory, without).result
    assert (result["as_of"], result["candle_count"]) == (z(500), 200)  # candles 300..499


# --- F: upstream failure with stored candles --------------------------------------------

def fail_503(venue):
    venue.exchange.fail_from_hour = 0


def rate_limit(retry_after):
    def apply(venue):
        venue.exchange.rate_limit_from_hour = 0
        venue.exchange.retry_after = retry_after
    return apply


FAILURES = [
    pytest.param(fail_503, None, "upstream_unavailable", 503, id="http-503"),
    pytest.param(rate_limit("1"), None, "upstream_rate_limited", 429, id="http-429"),
    pytest.param(rate_limit("100000"), None, "upstream_retry_after_exceeded", 429,
                 id="http-429-long-retry-after"),
    pytest.param(None, lambda: scripted(httpx.Response(418, json={})), "upstream_banned", 418,
                 id="http-418"),
    pytest.param(None, lambda: scripted(raises=httpx.ConnectTimeout("timed out")),
                 "upstream_unavailable", None, id="timeout"),
    pytest.param(None, lambda: scripted(raises=httpx.ConnectError("unreachable")),
                 "upstream_unavailable", None, id="connection"),
]


def failing_venue(configure, transport):
    venue = Venue(transport=transport() if transport is not None else None)
    if configure is not None:
        configure(venue)
    return venue


@pytest.mark.parametrize("configure, transport, code, status", FAILURES)
def test_upstream_failure_falls_back_to_stored_candles_with_a_warning(
        db_session_factory, configure, transport, code, status):
    seed(db_session_factory, range(300, 600))
    venue = failing_venue(configure, transport)
    public_id = submit(db_session_factory, f"t66-fallback-{code}-{status}")
    outcome = worker.run_once(db_session_factory, "w", analyze=venue.analyze(),
                              refresh=venue.refresher())
    assert outcome == worker.RunResult(Outcome.SUCCEEDED, public_id)
    stored_job = job(db_session_factory, public_id)
    assert (stored_job.status, stored_job.error_code) == ("SUCCEEDED", None)
    result = stored_job.result
    warning = fallback_warning("BINANCE", code, status)
    assert result["warnings"][0] == warning
    assert len(stale(result)) == 1  # the stale-data warning is kept
    assert warning in result["evidence"]["known_gaps"]
    assert stale(result)[0] in result["evidence"]["known_gaps"]
    assert (result["as_of"], result["candle_count"]) == (z(600), 300)  # real latest candle
    assert len(stored(db_session_factory)) == 300  # nothing fabricated


def test_fallback_with_recent_stored_candles_warns_without_a_stale_warning(db_session_factory):
    seed(db_session_factory, range(400, 700))  # candle 699 closed 30 min ago
    venue = Venue()
    fail_503(venue)
    public_id = submit(db_session_factory, "t66-fallback-recent")
    assert worker.run_once(db_session_factory, "w", analyze=venue.analyze(),
                           refresh=venue.refresher()).outcome is Outcome.SUCCEEDED
    result = job(db_session_factory, public_id).result
    assert result["warnings"] == [fallback_warning("BINANCE", "upstream_unavailable", 503)]
    assert result["as_of"] == z(700)


# --- G: upstream failure without usable stored candles ----------------------------------

@pytest.mark.parametrize("open_hours", [(), (699,)], ids=["no-candles", "only-open-candle"])
def test_upstream_failure_without_usable_candles_does_not_succeed(db_session_factory,
                                                                  open_hours):
    if open_hours:
        seed(db_session_factory, (), open_hours=open_hours)
    venue = Venue()
    fail_503(venue)
    public_id = submit(db_session_factory, f"t66-nothing-{len(open_hours)}")
    outcome = worker.run_once(db_session_factory, "w", analyze=venue.analyze(),
                              refresh=venue.refresher())
    assert (outcome.outcome, outcome.error_code) == (Outcome.RETRYING, "upstream_unavailable")
    stored_job = job(db_session_factory, public_id)
    assert (stored_job.status, stored_job.retry_count, stored_job.result) == ("QUEUED", 1, None)
    assert stored_job.error_message.startswith("ExternalServiceError")


def test_upstream_failure_without_candles_fails_once_retries_are_exhausted(db_session_factory):
    venue = Venue()
    fail_503(venue)
    public_id = submit(db_session_factory, "t66-nothing-exhausted")
    with db_session_factory() as session, session.begin():
        session.execute(update(Job).where(Job.public_id == public_id)
                        .values(retry_count=Job.max_retries))
    outcome = worker.run_once(db_session_factory, "w", analyze=venue.analyze(),
                              refresh=venue.refresher())
    assert (outcome.outcome, outcome.error_code) == (Outcome.FAILED, "upstream_unavailable")
    stored_job = job(db_session_factory, public_id)
    assert (stored_job.status, stored_job.result) == ("FAILED", None)


# --- H: invalid requests and configuration ----------------------------------------------

@pytest.mark.parametrize("response, code", [
    (httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."}), "upstream_rejected"),
    (httpx.Response(200, json=[["not", "a", "kline"]]), "analysis_failed"),
], ids=["http-400", "malformed-rows"])
def test_invalid_upstream_requests_and_data_are_not_fallbacks(db_session_factory, response,
                                                              code):
    seed(db_session_factory, range(300, 600))  # usable candles exist, and are not used
    venue = Venue(transport=scripted(response))
    public_id = submit(db_session_factory, f"t66-invalid-{code}")
    outcome = worker.run_once(db_session_factory, "w", analyze=venue.analyze(),
                              refresh=venue.refresher())
    assert (outcome.outcome, outcome.error_code) == (Outcome.FAILED, code)
    stored_job = job(db_session_factory, public_id)
    assert (stored_job.status, stored_job.result) == ("FAILED", None)
    assert len(stored(db_session_factory)) == 300


def test_unsupported_configuration_is_not_a_fallback(db_session_factory):
    seed(db_session_factory, range(300, 600))

    def unsupported(exchange):
        raise ValidationError(f"Unsupported exchange {exchange!r}")
    public_id = submit(db_session_factory, "t66-unsupported")
    outcome = worker.run_once(db_session_factory, "w", analyze=Venue().analyze(),
                              refresh=MarketDataRefresher(unsupported))
    assert (outcome.outcome, outcome.error_code) == (Outcome.FAILED, "analysis_failed")
    assert job(db_session_factory, public_id).result is None


# --- I: concurrent refreshes (real commits) ---------------------------------------------

CONCURRENT_SYMBOL = "T66CONCURRENTUSDT"
CONCURRENT_MARKET = MarketRef("BINANCE", MarketType.SPOT, CONCURRENT_SYMBOL)


def _concurrent_rows(engine):
    """(candles, exchange_markets rows) stored for the reserved market."""
    with engine.connect() as conn:
        return tuple(conn.execute(text(
            "SELECT (SELECT count(*) FROM market_candles AS c JOIN exchange_markets AS m "
            "ON m.id = c.exchange_market_id WHERE m.native_symbol = :s), "
            "(SELECT count(*) FROM exchange_markets WHERE native_symbol = :s)"),
            {"s": CONCURRENT_SYMBOL}).one())


@pytest.fixture
def committing(migrated_engine):
    """Session factory on separate connections that commit (analysin_test only)."""
    _assert_test_database(migrated_engine)
    engine = create_engine(migrated_engine.url, poolclass=NullPool, connect_args={
        "options": "-c timezone=UTC -c lock_timeout=5000"})
    _assert_test_database(engine)
    assert _concurrent_rows(engine) == (0, 0), "reserved market already exists; not writing"
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        with engine.begin() as conn:
            assert conn.execute(text("SELECT current_database()")).scalar_one() == TEST_DATABASE
            conn.execute(text(
                "DELETE FROM market_candles WHERE exchange_market_id = (SELECT id FROM "
                "exchange_markets WHERE exchange = 'BINANCE' AND market_type = 'SPOT' "
                "AND native_symbol = :s)"), {"s": CONCURRENT_SYMBOL})
            conn.execute(text(
                "DELETE FROM exchange_markets WHERE exchange = 'BINANCE' "
                "AND market_type = 'SPOT' AND native_symbol = :s"), {"s": CONCURRENT_SYMBOL})
        assert _concurrent_rows(engine) == (0, 0)
        engine.dispose()


def _refresh_concurrently(factory, market, workers=2):
    """`workers` refreshers fetch, then all write at once (a barrier between the two)."""
    barrier = threading.Barrier(workers, timeout=WAIT)

    def one():
        simulator = BinanceSimulator(market, {"symbol": CONCURRENT_SYMBOL, "interval": "1h"})
        inner = simulator.transport()

        def handle(request):
            response = inner.handle_request(request)
            barrier.wait()  # every refresher has its candles before any writes them
            return response
        transport = httpx.MockTransport(handle)
        refresher = MarketDataRefresher(
            lambda exchange: BinanceAdapter(client(transport), client(transport),
                                            now=market.clock), now=market.clock)
        return refresher(factory, CONCURRENT_MARKET, "1h", LOOKBACK)

    with ThreadPoolExecutor(workers) as pool:
        futures = [pool.submit(one) for _ in range(workers)]
        return [f.result(timeout=WAIT) for f in futures]


def test_concurrent_refreshes_never_duplicate_or_corrupt_candles(committing):
    market = SimulatedMarket(range(0, 1000), at(NOW_HOUR))
    assert _refresh_concurrently(committing, market) == [None, None]
    market.now = at(NOW_HOUR + 1)  # 700 has closed, 701 is running
    assert _refresh_concurrently(committing, market) == [None, None]

    with committing() as session:
        rows = session.execute(
            select(MarketCandle.open_time, MarketCandle.is_closed, MarketCandle.open,
                   MarketCandle.close, MarketCandle.base_volume, MarketCandle.trade_count)
            .join(ExchangeMarket).where(ExchangeMarket.native_symbol == CONCURRENT_SYMBOL)
            .order_by(MarketCandle.open_time)).all()
        identities = session.scalar(
            select(func.count(func.distinct(MarketCandle.open_time))).join(ExchangeMarket)
            .where(ExchangeMarket.native_symbol == CONCURRENT_SYMBOL))
        markets = session.scalar(select(func.count()).select_from(ExchangeMarket)
                                 .where(ExchangeMarket.native_symbol == CONCURRENT_SYMBOL))
    hours = [int((r.open_time - T0) / H) for r in rows]
    assert hours == list(range(400, 702)) and identities == len(rows) == 302
    assert markets == 1  # concurrent first writes of a new market created exactly one row
    for hour, row in zip(hours, rows, strict=True):
        final = final_values(hour)
        expected = final if hour < 701 else open_snapshot(final)
        assert (row.is_closed, row.open, row.close, row.base_volume, row.trade_count) == (
            hour < 701, expected.open, expected.close, expected.base_volume,
            expected.trade_count), hour
