"""T6.6: worker-side market-data refresh (backend/jobs/refresh.py); no database, no network.

The real BinanceAdapter and ExchangeHttpClient run over httpx.MockTransport (the
deterministic simulator in tests/_exchange_simulators.py, or a scripted transport
for faults the simulator does not model); candles go to the in-memory store, the
executable specification of the CandleStore contract. The worker path on
PostgreSQL is tests/integration/test_worker_market_data_refresh.py.
"""

import logging
import os
import re
from datetime import timedelta

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from _exchange_simulators import T0, BinanceSimulator, SimulatedMarket, at, final_values
from _ingestion_fakes import MemoryCandleStore
from backend.core.config import Settings, get_settings
from backend.core.errors import (
    ExternalServiceError,
    RateLimitedError,
    ServiceNotConfiguredError,
    ValidationError,
)
from backend.exchanges.base import MarketType
from backend.exchanges.binance import BinanceAdapter
from backend.exchanges.http import ExchangeHttpClient
from backend.ingestion.sync import MarketRef
from backend.jobs.refresh import (
    FALLBACK_ERROR_CODES,
    MarketDataRefresher,
    RefreshFallback,
    build_market_data_refresher,
    fallback_for,
    fallback_warning,
    refresh_start,
)
from backend.market.candles import Candle

H = timedelta(hours=1)
SYMBOL = "BTCUSDT"
MARKET = MarketRef("BINANCE", MarketType.SPOT, SYMBOL)
IDENTITY = {"symbol": SYMBOL, "interval": "1h"}
NOW_HOUR = 700  # simulated clock: half-way through hour 700 (that candle is running)
LOOKBACK = 300


def client(transport):
    return ExchangeHttpClient("BINANCE", "https://binance.test", transport=transport,
                              min_request_interval=0, sleep=lambda _s: None)


class CountingAdapter(BinanceAdapter):
    def __init__(self, *args, on_close, **kw):
        super().__init__(*args, **kw)
        self._on_close = on_close

    def close(self):
        self._on_close()
        super().close()


class Venue:
    """A simulated Binance spot market served to real adapters, counted and closed."""

    def __init__(self, now_hour=NOW_HOUR, transport=None):
        self.market = SimulatedMarket(range(0, 1000), at(now_hour))
        self.exchange = BinanceSimulator(self.market, IDENTITY)
        self.transport = transport if transport is not None else self.exchange.transport()
        self.requested: list[str] = []  # exchanges an adapter was created for
        self.closed = 0

    def adapter(self, exchange):
        self.requested.append(exchange)
        return CountingAdapter(client(self.transport), client(self.transport),
                               now=self.market.clock, on_close=self._count_close)

    def _count_close(self):
        self.closed += 1

    def refresher(self, store):
        return MarketDataRefresher(self.adapter, now=self.market.clock,
                                   store_factory=lambda _factory: store)

    def windows(self):
        return [(r.first_hour, r.last_hour, r.rows) for r in self.exchange.requests]


def candle(hour, closed=True):
    v = final_values(hour)
    t = T0 + hour * H
    return Candle(t, t + H - timedelta(milliseconds=1), v.open, v.high, v.low, v.close,
                  v.base_volume, v.quote_volume, v.trade_count, closed)


def stored(store):
    return sorted((c for (m, i, _t), c in store.rows.items() if (m, i) == (MARKET, "1h")),
                  key=lambda c: c.open_time)


def hours(candles):
    return [int((c.open_time - T0) / H) for c in candles]


def scripted(response=None, raises=None):
    """A transport answering every request the same way (or raising)."""
    calls = []

    def handle(request):
        calls.append(request)
        if raises is not None:
            raise raises
        return response

    transport = httpx.MockTransport(handle)
    transport.calls = calls
    return transport


# --- window ----------------------------------------------------------------------------

@pytest.mark.parametrize("now, interval, lookback, first", [
    (at(700), "1h", 300, T0 + 400 * H),
    (T0 + 700 * H, "1h", 300, T0 + 400 * H),  # exactly on the boundary: 700 has just opened
    (T0 + 700 * H - timedelta(microseconds=1), "1h", 300, T0 + 399 * H),
    (T0 + 13 * H, "4h", 60, T0 + 12 * H - 60 * 4 * H),
])
def test_window_is_lookback_closed_candles_plus_the_current_one(now, interval, lookback, first):
    assert refresh_start(now, interval, lookback) == first


def test_empty_store_is_backfilled_over_the_analysis_window():
    venue, store = Venue(), MemoryCandleStore()
    assert venue.refresher(store)(None, MARKET, "1h", LOOKBACK) is None
    rows = stored(store)
    assert hours(rows) == list(range(400, 701))  # lookback + 1 = 301 candles
    assert all(c.is_closed for c in rows[:-1]) and not rows[-1].is_closed  # 700 is running
    assert venue.windows() == [(400, 700, 301)]  # one request; nothing after the current one
    assert venue.requested == ["BINANCE"] and venue.closed == 1


def test_stale_store_fetches_only_the_missing_range_and_the_latest_stored_candle():
    venue, store = Venue(), MemoryCandleStore()
    store.upsert(MARKET, "1h", [candle(h) for h in range(300, 600)])
    assert venue.refresher(store)(None, MARKET, "1h", LOOKBACK) is None
    assert venue.windows() == [(599, 700, 102)]  # 599 re-checked, 600..700 missing
    rows = stored(store)
    assert hours(rows) == list(range(300, 701))
    assert [c for c in rows if not c.is_closed] == [rows[-1]]
    assert rows[hours(rows).index(650)] == candle(650)  # exactly the exchange's values


def test_a_candle_stored_open_is_closed_by_the_next_refresh():
    venue, store = Venue(now_hour=650), MemoryCandleStore()
    refresh = venue.refresher(store)
    assert refresh(None, MARKET, "1h", LOOKBACK) is None
    open_650 = stored(store)[-1]
    assert hours([open_650]) == [650] and not open_650.is_closed
    assert open_650.close == open_650.open  # the running snapshot

    venue.market.now = at(NOW_HOUR)
    assert refresh(None, MARKET, "1h", LOOKBACK) is None
    assert venue.windows()[-1] == (650, 700, 51)  # the open candle is re-fetched
    rows = stored(store)
    assert hours(rows) == list(range(350, 701))  # one row per open time, none duplicated
    assert rows[hours(rows).index(650)] == candle(650)  # closed, final values
    assert venue.closed == 2


def test_rerun_is_idempotent_and_rechecks_only_the_latest_candle():
    venue, store = Venue(), MemoryCandleStore()
    refresh = venue.refresher(store)
    refresh(None, MARKET, "1h", LOOKBACK)
    before = dict(store.rows)
    assert refresh(None, MARKET, "1h", LOOKBACK) is None
    assert venue.windows()[-1] == (700, 700, 1) and store.rows == before


# --- fallback policy -------------------------------------------------------------------

UPSTREAM_FALLBACKS = [
    # (transport, expected error code, HTTP status shown in the warning)
    (lambda: scripted(httpx.Response(503, json={})), "upstream_unavailable", 503),
    (lambda: scripted(httpx.Response(429, headers={"Retry-After": "1"}, json={})),
     "upstream_rate_limited", 429),
    (lambda: scripted(httpx.Response(429, json={})), "upstream_rate_limited", 429),
    (lambda: scripted(httpx.Response(429, headers={"Retry-After": "100000"}, json={})),
     "upstream_retry_after_exceeded", 429),
    (lambda: scripted(httpx.Response(429, headers={"Retry-After": "soon"}, json={})),
     "upstream_retry_after_exceeded", 429),
    (lambda: scripted(httpx.Response(418, json={})), "upstream_banned", 418),
    (lambda: scripted(raises=httpx.ConnectTimeout("timed out")), "upstream_unavailable", None),
    (lambda: scripted(raises=httpx.ReadTimeout("timed out")), "upstream_unavailable", None),
    (lambda: scripted(raises=httpx.ConnectError("refused")), "upstream_unavailable", None),
    (lambda: scripted(httpx.Response(200, content=b"<html>")), "upstream_unavailable", None),
    (lambda: scripted(httpx.Response(200, json={"not": "a list"})), "upstream_unavailable",
     None),
]


@pytest.mark.parametrize("make_transport, code, status", UPSTREAM_FALLBACKS)
def test_upstream_availability_failures_fall_back_and_keep_stored_candles(
        make_transport, code, status, caplog):
    transport = make_transport()
    venue, store = Venue(transport=transport), MemoryCandleStore()
    store.upsert(MARKET, "1h", [candle(h) for h in range(300, 600)])
    before = dict(store.rows)
    with caplog.at_level(logging.WARNING, logger="backend.jobs.refresh"):
        fallback = venue.refresher(store)(None, MARKET, "1h", LOOKBACK)
    assert isinstance(fallback, RefreshFallback) and fallback.error_code == code
    assert fallback.error_code in FALLBACK_ERROR_CODES
    assert fallback.warning == fallback_warning("BINANCE", code, status)
    assert store.rows == before  # nothing fabricated, nothing removed
    assert venue.closed == 1 and transport.calls  # the exchange was asked
    assert any(code in r.getMessage() and "BINANCE" in r.getMessage() for r in caplog.records)


def test_fallback_warning_names_the_exchange_and_code_without_request_details():
    venue = Venue(transport=scripted(httpx.Response(503, json={})))
    fallback = venue.refresher(MemoryCandleStore())(None, MARKET, "1h", LOOKBACK)
    assert fallback.warning == (
        "Market data refresh from BINANCE failed (upstream_unavailable, HTTP 503); the "
        "analysis used candles already stored in the database as a fallback, so it may not "
        "include the latest market data.")
    for detail in ("binance.test", "/api/v3/klines", "symbol=", "startTime", "BTCUSDT"):
        assert detail not in fallback.warning
    for claim in (r"\bfresh\b", r"\bup[- ]to[- ]date\b", r"\bcurrent\b"):  # never claims these
        assert re.search(claim, fallback.warning, re.IGNORECASE) is None


@pytest.mark.parametrize("response, error", [
    (httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."}), ExternalServiceError),
    (httpx.Response(404, json={}), ExternalServiceError),
    (httpx.Response(200, json=[["not", "a", "kline"]]), ValidationError),  # malformed rows
])
def test_rejected_requests_and_malformed_data_are_not_fallbacks(response, error):
    """upstream_rejected (other 4xx) and malformed kline rows propagate unchanged."""
    venue, store = Venue(transport=scripted(response)), MemoryCandleStore()
    with pytest.raises(error):
        venue.refresher(store)(None, MARKET, "1h", LOOKBACK)
    assert venue.closed == 1 and store.rows == {}


@pytest.mark.parametrize("error, code", [
    (ExternalServiceError("x", service="BINANCE", status_code=503), "upstream_unavailable"),
    (ExternalServiceError("x", service="BINANCE"), "upstream_unavailable"),
    (RateLimitedError("x", service="BINANCE", status_code=429, retry_after=5),
     "upstream_rate_limited"),
    (RateLimitedError("x", service="BINANCE", status_code=429, retry_after=1e9),
     "upstream_retry_after_exceeded"),
    (RateLimitedError("x", service="BINANCE", status_code=429, retry_after_malformed=True),
     "upstream_retry_after_exceeded"),
    (RateLimitedError("x", service="BINANCE", status_code=418), "upstream_banned"),
    (TimeoutError("t"), "upstream_unavailable"),
    (ConnectionError("c"), "upstream_unavailable"),
    (ExternalServiceError("x", service="BINANCE", status_code=400), None),
    (ExternalServiceError("x", service="BINANCE", status_code=404), None),
    (ValidationError("unsupported"), None),
    (OperationalError("SELECT 1", {}, Exception("db down")), None),
    (RuntimeError("bug"), None),
    (KeyError("bug"), None),
])
def test_fallback_categories(error, code):
    fallback = fallback_for(error, "BINANCE")
    if code is None:
        assert fallback is None
    else:
        assert (fallback.error, fallback.error_code) == (error, code)


class FailingStore(MemoryCandleStore):
    def open_times_between(self, *args):
        raise OperationalError("SELECT ...", {}, Exception("connection refused"))


def test_database_errors_during_the_refresh_propagate():
    venue = Venue()
    with pytest.raises(OperationalError):
        venue.refresher(FailingStore())(None, MARKET, "1h", LOOKBACK)
    assert venue.closed == 1 and venue.windows() == []


def test_adapter_is_closed_when_interrupted():
    venue = Venue(transport=scripted(raises=KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        venue.refresher(MemoryCandleStore())(None, MARKET, "1h", LOOKBACK)
    assert venue.closed == 1


def test_adapter_factory_errors_propagate():
    def unsupported(exchange):
        raise ValidationError(f"Unsupported exchange {exchange!r}")
    with pytest.raises(ValidationError):
        MarketDataRefresher(unsupported, store_factory=lambda f: MemoryCandleStore())(
            None, MARKET, "1h", LOOKBACK)


def test_a_failing_close_does_not_mask_the_outcome(caplog):
    venue, store = Venue(), MemoryCandleStore()

    def broken_close():
        raise RuntimeError("close failed")
    venue._count_close = broken_close
    with caplog.at_level(logging.WARNING, logger="backend.jobs.refresh"):
        assert venue.refresher(store)(None, MARKET, "1h", LOOKBACK) is None
    assert len(stored(store)) == 301
    assert any("closing the BINANCE adapter failed" in r.getMessage() for r in caplog.records)


def test_one_clock_reading_per_refresh():
    venue, store = Venue(), MemoryCandleStore()
    readings = iter([at(700), at(9999)])  # a second reading would move the window
    MarketDataRefresher(venue.adapter, now=lambda: next(readings),
                        store_factory=lambda f: store)(None, MARKET, "1h", LOOKBACK)
    assert venue.windows() == [(400, 700, 301)]


# --- configuration ---------------------------------------------------------------------

def settings(**overrides):
    values = {"DATABASE_URL": "postgresql+psycopg://user@db.invalid:5432/x_test",
              "WORKER_REFRESH_MARKET_DATA": True,
              "BINANCE_BASE_URL": "https://binance.test", "BYBIT_BASE_URL": "https://bybit.test",
              "OKX_BASE_URL": "https://okx.test", **overrides}
    return Settings(_env_file=None, **values)


def test_setting_defaults_to_disabled_and_parses_booleans(monkeypatch):
    monkeypatch.delenv("WORKER_REFRESH_MARKET_DATA", raising=False)
    base = {"_env_file": None, "DATABASE_URL": "postgresql://u@h/x_test"}
    assert Settings(**base).WORKER_REFRESH_MARKET_DATA is False
    for value, expected in (("true", True), ("1", True), ("false", False), ("0", False)):
        monkeypatch.setenv("WORKER_REFRESH_MARKET_DATA", value)
        assert Settings(**base).WORKER_REFRESH_MARKET_DATA is expected


def test_test_session_never_enables_the_refresh():
    assert os.environ["WORKER_REFRESH_MARKET_DATA"] == "false"  # set by tests/conftest.py
    assert get_settings().WORKER_REFRESH_MARKET_DATA is False


def test_builder_uses_the_registry_with_the_configured_hosts():
    refresher = build_market_data_refresher(settings())
    assert isinstance(refresher, MarketDataRefresher)
    adapter = refresher._adapter_factory("BINANCE")  # constructed only: no request is sent
    try:
        assert isinstance(adapter, BinanceAdapter)
        assert adapter._client(MarketType.SPOT)._client.base_url.host == "binance.test"
    finally:
        adapter.close()


@pytest.mark.parametrize("name, value", [
    ("BINANCE_BASE_URL", "data-api.binance.vision"),  # no scheme
    ("BINANCE_BASE_URL", "ftp://data-api.binance.vision"),
    ("BYBIT_BASE_URL", "https://"),
    ("OKX_BASE_URL", ""),
    ("OKX_BASE_URL", "http://[::1"),
])
def test_builder_rejects_unusable_exchange_urls_without_echoing_them(name, value):
    with pytest.raises(ServiceNotConfiguredError) as error:
        build_market_data_refresher(settings(**{name: value}))
    assert name in str(error.value)
    assert value == "" or value not in str(error.value)
