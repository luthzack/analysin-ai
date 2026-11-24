"""T6.7: refresh hardening (rate-limit cooldown, exchange URL validation, partial
ingestion failure); no database, no network.

The real BinanceAdapter and ExchangeHttpClient run over httpx.MockTransport (the
simulator of tests/_exchange_simulators.py or scripted responses), candles go to
the in-memory store, and worker jobs run on the fake sessions and repository of
tests/test_job_worker_unit.py with the analysis reading that store. Cooldowns use
an injected monotonic clock; threads synchronise on events.
"""

import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from _exchange_simulators import T0, at, final_values
from _ingestion_fakes import MemoryCandleStore
from backend.core.config import Settings
from backend.core.errors import ExternalServiceError, RateLimitedError, ServiceNotConfiguredError
from backend.core.logging import REQUEST_URL_LOGGERS, quiet_request_url_logs
from backend.exchanges.base import MarketType, PaginationMode
from backend.exchanges.registry import ADAPTER_URL_SETTINGS, create_adapter
from backend.ingestion.sync import MarketRef
from backend.jobs import worker
from backend.jobs.cooldown import (
    SEVERITY,
    DEFAULT_BAN_COOLDOWN,
    DEFAULT_RATE_LIMIT_COOLDOWN,
    MAX_COOLDOWN,
    ExchangeCooldownError,
    ExchangeCooldowns,
    cooldown_seconds,
)
from backend.jobs.payload import AnalysisJobRequest, canonical_payload
from backend.jobs.policy import RATE_LIMIT_CODES, classify
from backend.jobs.refresh import (
    REFRESH_URL_SETTINGS,
    MarketDataRefresher,
    build_market_data_refresher,
    cooldown_warning,
    fallback_warning,
    validate_exchange_url,
)
from backend.jobs.result import utc_z
from backend.market.intervals import interval_delta
from backend.services.market_analysis import analyze_market

from test_job_worker_unit import NO_JITTER, Harness
from test_market_data_refresh import LOOKBACK, MARKET, Venue, candle, hours, stored

H = timedelta(hours=1)
WAIT = 10.0  # upper bound for any event wait; never reached when the code is right
BLOCKED = 0.3  # how long a request that must not be sent is waited for


class Monotonic:
    def __init__(self, start=1_000.0):
        self.now = start

    def __call__(self):
        return self.now


def advance(venue, clock, seconds):
    """Move the wall clock (simulator) and the monotonic clock together."""
    venue.market.now += timedelta(seconds=seconds)
    clock.now += seconds


def rate_limit(status=429, retry_after=None, malformed=False):
    return RateLimitedError("rate limited", service="BINANCE", status_code=status,
                            retry_after=retry_after, retry_after_malformed=malformed)


def refresher(venue, store, clock):
    return MarketDataRefresher(venue.adapter, now=venue.market.clock,
                               store_factory=lambda _factory: store,
                               cooldowns=ExchangeCooldowns(clock=clock))


def refresh(r, market=MARKET, lookback=LOOKBACK):
    return r(None, market, "1h", lookback)


# --- 1. cooldown: durations and registry ------------------------------------------------

@pytest.mark.parametrize("error, seconds", [
    (rate_limit(retry_after=120), 120),
    (rate_limit(retry_after=1), 1),
    (rate_limit(retry_after=0.5), 0.5),
    (rate_limit(retry_after=21600), 21600),
    (rate_limit(retry_after=21601), MAX_COOLDOWN.total_seconds()),  # excessive: capped
    (rate_limit(retry_after=1e9), MAX_COOLDOWN.total_seconds()),
    (rate_limit(retry_after=math.inf), MAX_COOLDOWN.total_seconds()),
    (rate_limit(), DEFAULT_RATE_LIMIT_COOLDOWN.total_seconds()),  # no Retry-After
    (rate_limit(malformed=True), DEFAULT_RATE_LIMIT_COOLDOWN.total_seconds()),
    (rate_limit(retry_after=0), DEFAULT_RATE_LIMIT_COOLDOWN.total_seconds()),
    (rate_limit(retry_after=-5), DEFAULT_RATE_LIMIT_COOLDOWN.total_seconds()),
    (rate_limit(retry_after=math.nan), DEFAULT_RATE_LIMIT_COOLDOWN.total_seconds()),
    (rate_limit(retry_after=True), DEFAULT_RATE_LIMIT_COOLDOWN.total_seconds()),
    (rate_limit(retry_after="120"), DEFAULT_RATE_LIMIT_COOLDOWN.total_seconds()),
    (rate_limit(status=418), DEFAULT_BAN_COOLDOWN.total_seconds()),
    (rate_limit(status=418, malformed=True), DEFAULT_BAN_COOLDOWN.total_seconds()),
    (rate_limit(status=418, retry_after=300), 300),
    (rate_limit(status=418, retry_after=math.inf), MAX_COOLDOWN.total_seconds()),
])
def test_cooldown_durations(error, seconds):
    assert cooldown_seconds(error) == seconds


def test_approved_cooldown_limits():
    assert (MAX_COOLDOWN, DEFAULT_RATE_LIMIT_COOLDOWN, DEFAULT_BAN_COOLDOWN) == (
        timedelta(hours=6), timedelta(seconds=60), timedelta(hours=1))


def test_cooldown_expires_on_the_monotonic_clock():
    clock = Monotonic()
    cooldowns = ExchangeCooldowns(clock=clock)
    assert cooldowns.active("BINANCE") is None
    assert cooldowns.record("BINANCE", rate_limit(retry_after=120)) == 120
    assert cooldowns.active("BINANCE").remaining == 120
    clock.now += 119.5
    status = cooldowns.active("BINANCE")
    assert (status.remaining, status.status_code) == (0.5, 429)
    clock.now += 0.5
    assert cooldowns.active("BINANCE") is None


def test_cooldowns_are_isolated_by_exchange():
    cooldowns = ExchangeCooldowns(clock=Monotonic())
    cooldowns.record("BINANCE", rate_limit(retry_after=120))
    assert cooldowns.active("BYBIT") is None and cooldowns.active("OKX") is None
    with cooldowns.guard("BYBIT"):  # another exchange is not paused
        pass


def test_a_shorter_cooldown_never_shortens_a_longer_one():
    cooldowns = ExchangeCooldowns(clock=Monotonic())
    cooldowns.record("BINANCE", rate_limit(retry_after=300))
    assert cooldowns.record("BINANCE", rate_limit(retry_after=10)) == 300
    assert cooldowns.record("BINANCE", rate_limit(status=418, retry_after=600)) == 600
    assert cooldowns.active("BINANCE").status_code == 418


def test_guard_refuses_requests_during_a_cooldown_without_sending_them():
    cooldowns = ExchangeCooldowns(clock=Monotonic())
    cooldowns.record("BINANCE", rate_limit(retry_after=90))
    sent = []
    with pytest.raises(ExchangeCooldownError) as error:
        with cooldowns.guard("BINANCE"):
            sent.append("request")
    assert sent == []
    assert (error.value.remaining, error.value.retry_after, error.value.status_code,
            error.value.original_error_code) == (90, 90, 429, "upstream_rate_limited")
    assert "no request sent" in str(error.value)
    assert cooldowns.active("BINANCE").remaining == 90  # a skip records nothing new


def test_guard_records_rate_limits_only():
    cooldowns = ExchangeCooldowns(clock=Monotonic())
    with pytest.raises(ExternalServiceError):
        with cooldowns.guard("BINANCE"):
            raise ExternalServiceError("server error 503", service="BINANCE", status_code=503)
    with cooldowns.guard("BINANCE"):
        pass  # success records nothing
    assert cooldowns.active("BINANCE") is None
    limited = rate_limit(retry_after=45)
    with pytest.raises(RateLimitedError) as raised:
        with cooldowns.guard("BINANCE"):
            raise limited
    assert raised.value is limited  # re-raised unchanged
    assert cooldowns.active("BINANCE").remaining == 45


@pytest.mark.parametrize("status, code, expected, retryable", [
    (429, "upstream_rate_limited", "upstream_rate_limited", True),
    (None, "upstream_rate_limited", "upstream_rate_limited", True),
    (429, "upstream_retry_after_exceeded", "upstream_retry_after_exceeded", False),
    (418, "upstream_banned", "upstream_banned", False),
    (429, "upstream_unavailable", "upstream_retry_after_exceeded", False),  # not a rate limit
    (429, "", "upstream_retry_after_exceeded", False),  # invalid: fails closed
])
def test_a_cooldown_keeps_the_classification_of_the_rate_limit_that_started_it(
        status, code, expected, retryable):
    failure = classify(ExchangeCooldownError("BINANCE", 90.0, status_code=status,
                                             original_error_code=code))
    assert (failure.error_code, failure.retryable) == (expected, retryable)
    assert failure.min_delay == (timedelta(seconds=90) if retryable else None)


def test_concurrent_requests_cannot_bypass_a_cooldown():
    """A request waits while another one, which may start a cooldown, is in flight."""
    cooldowns = ExchangeCooldowns(clock=Monotonic())
    in_flight, release, second_sent = threading.Event(), threading.Event(), threading.Event()

    def first():
        with cooldowns.guard("BINANCE"):
            in_flight.set()
            assert release.wait(WAIT)
            raise rate_limit(retry_after=120)

    def second():
        with cooldowns.guard("BINANCE"):
            second_sent.set()  # the request would be sent here

    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(first)
        assert in_flight.wait(WAIT)
        b = pool.submit(second)
        assert not second_sent.wait(BLOCKED)  # blocked behind the in-flight request
        release.set()
        with pytest.raises(RateLimitedError) as first_error:
            a.result(WAIT)
        with pytest.raises(ExchangeCooldownError):
            b.result(WAIT)
    assert type(first_error.value) is RateLimitedError and not second_sent.is_set()


# --- 1. cooldown: refreshes across jobs -------------------------------------------------

def test_a_long_retry_after_pauses_the_exchange_across_refreshes(caplog):
    venue, store, clock = Venue(), MemoryCandleStore(), Monotonic()
    venue.exchange.rate_limit_from_hour, venue.exchange.retry_after = 0, "120"
    r = refresher(venue, store, clock)

    first = refresh(r)  # > 60 s: raised at once by the client, one request
    assert (first.error_code, first.warning) == (
        "upstream_rate_limited", fallback_warning("BINANCE", "upstream_rate_limited", 429))
    assert venue.exchange.rate_limited == 1 and r.cooldowns.active("BINANCE").remaining == 120

    advance(venue, clock, 30)
    with caplog.at_level(logging.WARNING, logger="backend.jobs.refresh"):
        second = refresh(r)
    assert second.error_code == "upstream_rate_limited"
    assert second.warning == cooldown_warning("BINANCE", "upstream_rate_limited",
                                              venue.market.now + timedelta(seconds=90))
    assert isinstance(second.error, ExchangeCooldownError) and second.error.remaining == 90
    assert venue.requested == ["BINANCE"]  # no adapter, no request during the cooldown
    assert venue.exchange.rate_limited == 1 and store.rows == {}
    assert any("skipped: rate-limit cooldown" in rec.getMessage() and "90 s left" in
               rec.getMessage() for rec in caplog.records)

    venue.exchange.rate_limit_from_hour = None  # the exchange accepts requests again
    advance(venue, clock, 90)
    assert refresh(r) is None
    assert len(venue.requested) == 2 and len(stored(store)) == 301


@pytest.mark.parametrize("transport, seconds, first_code, paused_code", [
    (lambda v: setattr(v.exchange, "retry_after", "1"), 1, "upstream_rate_limited",
     "upstream_rate_limited"),  # waited in the request, still limited
    (lambda v: setattr(v.exchange, "retry_after", None), 60, "upstream_rate_limited",
     "upstream_rate_limited"),
    (lambda v: setattr(v.exchange, "retry_after", "soon"), 60, "upstream_retry_after_exceeded",
     "upstream_retry_after_exceeded"),  # malformed: default cooldown, classification kept
    (lambda v: setattr(v.exchange, "retry_after", "100000"), 21600,
     "upstream_retry_after_exceeded", "upstream_retry_after_exceeded"),  # excessive: capped
])
def test_rate_limits_start_safe_cooldowns(transport, seconds, first_code, paused_code):
    venue, store, clock = Venue(), MemoryCandleStore(), Monotonic()
    venue.exchange.rate_limit_from_hour = 0
    transport(venue)
    r = refresher(venue, store, clock)
    assert refresh(r).error_code == first_code
    assert r.cooldowns.active("BINANCE").remaining == seconds
    sent = venue.exchange.rate_limited
    assert refresh(r).error_code == paused_code and venue.exchange.rate_limited == sent


@pytest.mark.parametrize("headers, seconds", [({"Retry-After": "300"}, 300), ({}, 3600)])
def test_a_ban_starts_a_cooldown_classified_as_banned(headers, seconds):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(418, headers=headers, json={})
    venue, clock = Venue(transport=httpx.MockTransport(handle)), Monotonic()
    r = refresher(venue, MemoryCandleStore(), clock)
    assert refresh(r).error_code == "upstream_banned"
    assert r.cooldowns.active("BINANCE").remaining == seconds
    paused = refresh(r)
    assert paused.error_code == "upstream_banned" and len(calls) == 1
    assert "paused until" in paused.warning


def test_an_excessive_retry_after_is_capped_then_the_exchange_is_probed_again():
    venue, store, clock = Venue(), MemoryCandleStore(), Monotonic()
    venue.exchange.rate_limit_from_hour, venue.exchange.retry_after = 0, "100000"
    r = refresher(venue, store, clock)
    refresh(r)
    advance(venue, clock, MAX_COOLDOWN.total_seconds() - 1)
    refresh(r)
    assert venue.exchange.rate_limited == 1  # still paused one second before the cap
    venue.exchange.rate_limit_from_hour = None
    advance(venue, clock, 1)
    assert refresh(r) is None and len(stored(store)) == 301  # one probe after 6 h


def test_server_errors_do_not_start_a_cooldown():
    venue, clock = Venue(), Monotonic()
    venue.exchange.fail_from_hour = 0
    r = refresher(venue, MemoryCandleStore(), clock)
    assert refresh(r).error_code == "upstream_unavailable"
    assert r.cooldowns.active("BINANCE") is None
    refresh(r)
    assert venue.exchange.failures == 8  # both refreshes asked (4 attempts each)


def test_a_skipped_refresh_creates_no_adapter_and_reads_no_store():
    venue, clock = Venue(), Monotonic()
    stores = []
    r = MarketDataRefresher(venue.adapter, now=venue.market.clock,
                            store_factory=lambda factory: stores.append(factory),
                            cooldowns=ExchangeCooldowns(clock=clock))
    r.cooldowns.record("BINANCE", rate_limit(retry_after=600))
    fallback = refresh(r)
    assert fallback.error_code == "upstream_rate_limited"
    assert venue.requested == [] and stores == [] and venue.windows() == []


class EmptyAdapter:
    """Minimal adapter for another exchange: records its requests, serves no candles."""

    pagination = PaginationMode.NEXT_AVAILABLE

    def __init__(self, name):
        self.name, self.requests, self.closed = name, 0, False

    def supported_market_types(self):
        return frozenset({MarketType.SPOT})

    def max_candles_per_request(self, market_type):
        return 1000

    def fetch_instruments(self, market_type):
        return []

    def fetch_candles(self, market_type, native_symbol, interval, start, end=None, limit=None):
        self.requests += 1
        return []

    def close(self):
        self.closed = True


def test_a_cooldown_of_one_exchange_does_not_pause_another():
    venue, clock = Venue(), Monotonic()
    bybit = EmptyAdapter("BYBIT")
    r = MarketDataRefresher(lambda exchange: venue.adapter(exchange) if exchange == "BINANCE"
                            else bybit, now=venue.market.clock,
                            store_factory=lambda f: MemoryCandleStore(),
                            cooldowns=ExchangeCooldowns(clock=clock))
    r.cooldowns.record("BINANCE", rate_limit(retry_after=600))
    assert refresh(r, MarketRef("BYBIT", MarketType.SPOT, "BTCUSDT")) is None
    assert bybit.requests == 1 and bybit.closed
    assert refresh(r).error_code == "upstream_rate_limited" and venue.requested == []


def test_cooldown_warnings_and_logs_hold_no_request_details(caplog):
    venue, clock = Venue(), Monotonic()
    venue.exchange.rate_limit_from_hour, venue.exchange.retry_after = 0, "120"
    r = refresher(venue, MemoryCandleStore(), clock)
    with caplog.at_level(logging.INFO, logger="backend.jobs.refresh"):
        refresh(r)
        paused = refresh(r)
    ours = [rec.getMessage() for rec in caplog.records if rec.name.startswith("backend.")]
    texts = [paused.warning, *ours]
    for detail in ("binance.test", "/api/v3/klines", "symbol=", "startTime", "Retry-After"):
        assert all(detail not in text for text in texts)
    assert paused.warning == (
        "Market data refresh from BINANCE was skipped: the exchange rate-limited earlier "
        f"requests (upstream_rate_limited) and refreshes are paused until "
        f"{utc_z(venue.market.now + timedelta(seconds=120))}; the analysis used candles "
        "already stored in the database as a fallback, so it may not include the latest "
        "market data.")


@pytest.fixture
def request_url_log_levels():
    """Restore the httpx/httpcore logger levels a test changes."""
    loggers = [logging.getLogger(name) for name in REQUEST_URL_LOGGERS]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.NOTSET)
    yield
    for logger, level in zip(loggers, levels, strict=True):
        logger.setLevel(level)


def test_the_worker_entry_point_quiets_request_url_logs(request_url_log_levels, monkeypatch):
    monkeypatch.setattr(worker, "run_worker", lambda *a, **kw: worker.RunResult(
        worker.Outcome.IDLE))
    monkeypatch.setattr(worker, "install_signal_handlers", lambda stop: None)
    worker.main(["--once"], session_factory=object(), settings=enabled())
    assert all(logging.getLogger(name).level == logging.WARNING for name in REQUEST_URL_LOGGERS)


def test_with_info_logging_no_log_record_of_a_refresh_holds_the_query(request_url_log_levels,
                                                                      caplog):
    """At INFO, httpx logs each request URL with its query; quieted, nothing does."""
    quiet_request_url_logs()
    venue, clock = Venue(), Monotonic()
    venue.exchange.rate_limit_from_hour, venue.exchange.retry_after = 0, "120"
    r = refresher(venue, MemoryCandleStore(), clock)
    with caplog.at_level(logging.DEBUG):  # every logger, root included
        refresh(r)
        refresh(r)
    assert caplog.records  # the refresh did log
    for record in caplog.records:
        for detail in ("symbol=", "startTime", "?", "binance.test"):
            assert detail not in record.getMessage(), (record.name, detail)


def test_concurrent_refreshes_cannot_bypass_a_cooldown():
    """Two jobs refreshing one exchange at once: the second sends nothing once the
    first was rate-limited, although both started before the cooldown existed."""
    calls, in_flight, release, second = [], threading.Event(), threading.Event(), threading.Event()

    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            in_flight.set()
            assert release.wait(WAIT)
            return httpx.Response(429, headers={"Retry-After": "120"}, json={})
        second.set()
        return httpx.Response(200, json=[])  # a bypass

    venue, store, clock = Venue(transport=httpx.MockTransport(handle)), MemoryCandleStore(), (
        Monotonic())
    r = refresher(venue, store, clock)
    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(refresh, r)
        assert in_flight.wait(WAIT)
        b = pool.submit(refresh, r)
        assert not second.wait(BLOCKED)
        release.set()
        first, other = a.result(WAIT), b.result(WAIT)
    assert len(calls) == 1 and not second.is_set()
    assert first.warning == fallback_warning("BINANCE", "upstream_rate_limited", 429)
    assert other.warning == cooldown_warning("BINANCE", "upstream_rate_limited",
                                             venue.market.now + timedelta(seconds=120))


def test_the_worker_refresher_starts_with_its_own_empty_cooldowns():
    """Process-local: each worker process (each built refresher) starts empty."""
    settings = Settings(_env_file=None, DATABASE_URL="postgresql://u@h/x_test",
                        WORKER_REFRESH_MARKET_DATA=True)
    one, two = build_market_data_refresher(settings), build_market_data_refresher(settings)
    assert isinstance(one.cooldowns, ExchangeCooldowns) and one.cooldowns is not two.cooldowns
    assert one.cooldowns.active("BINANCE") is None


# --- 1. cooldown: worker jobs -----------------------------------------------------------

LIVE = {"exchange": "BINANCE", "symbol": "BTCUSDT", "interval": "1h", "lookback": LOOKBACK}
LIVE_PAYLOAD = canonical_payload(AnalysisJobRequest.model_validate(LIVE))


class StoreReader:
    """CandleReader over the in-memory store (same contract as PostgresCandleReader)."""

    def __init__(self, store):
        self.store = store

    def recent_candles(self, market, interval, limit, until=None):
        rows = stored(self.store) if (market, interval) == (MARKET, "1h") else []
        if until is not None:
            rows = [c for c in rows if c.open_time + interval_delta(interval) <= until]
        return rows[-limit:]


def memory_analysis(store, venue):
    """The worker's analysis, reading the in-memory store on the simulated clock."""
    def analyze(_postgres_reader, market, interval, **options):
        return analyze_market(StoreReader(store), market, interval, now=venue.market.clock,
                              **options)
    return analyze


def result_of(harness):
    [(name, kw)] = [call for call in harness.calls if call[0] == "complete"]
    return kw["result"]


def test_a_job_during_a_cooldown_analyses_stored_candles_with_the_cooldown_warning(
        monkeypatch):
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    venue, store, clock = Venue(), MemoryCandleStore(), Monotonic()
    store.upsert(MARKET, "1h", [candle(hour) for hour in range(300, 600)])  # stale
    r = refresher(venue, store, clock)
    r.cooldowns.record("BINANCE", rate_limit(retry_after=600))
    outcome = worker.run_once(h.factory, "w", analyze=memory_analysis(store, venue), refresh=r)
    assert outcome.outcome is worker.Outcome.SUCCEEDED and venue.requested == []
    result = result_of(h)
    warning = cooldown_warning("BINANCE", "upstream_rate_limited",
                               venue.market.now + timedelta(seconds=600))
    assert result["warnings"][0] == warning and warning in result["evidence"]["known_gaps"]
    assert result["warnings"][1].startswith("Data may be stale")
    assert (result["as_of"], result["candle_count"]) == (utc_z(T0 + 600 * H), 300)


@pytest.mark.parametrize("status, outcome, code", [
    (429, worker.Outcome.RETRYING, "upstream_rate_limited"),
    (418, worker.Outcome.FAILED, "upstream_banned")])
def test_a_job_without_candles_during_a_cooldown_is_retried_after_it(monkeypatch, status,
                                                                      outcome, code):
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    venue, store, clock = Venue(), MemoryCandleStore(), Monotonic()
    r = refresher(venue, store, clock)
    r.cooldowns.record("BINANCE", rate_limit(status=status, retry_after=600))
    result = worker.run_once(h.factory, "w", analyze=memory_analysis(store, venue), refresh=r,
                             policy=NO_JITTER)
    assert (result.outcome, result.error_code) == (outcome, code)
    assert "complete" not in h.names() and venue.requested == []
    if outcome is worker.Outcome.RETRYING:
        [(_, kw)] = h.calls[1:]
        assert kw["delay"] == timedelta(seconds=600)  # not before the cooldown ends


# --- 2. exchange URL validation ---------------------------------------------------------

DEFAULTS = {name: Settings.model_fields[name].default for name in REFRESH_URL_SETTINGS}


@pytest.mark.parametrize("value, host", [
    *((url, url.split("//")[1]) for url in DEFAULTS.values()),
    ("https://data-api.binance.vision", "data-api.binance.vision"),  # the live-tested host
    ("https://data-api.binance.vision/", "data-api.binance.vision"),
    ("http://localhost:8080", "localhost"),
    ("https://127.0.0.1:8443/proxy/binance", "127.0.0.1"),
    ("https://[::1]:9000/", "::1"),
    ("https://API.Binance.COM", "api.binance.com"),
    ("https://exchange.test:1", "exchange.test"),
    ("https://exchange.test:65535", "exchange.test"),
    ("https://exchange.test.", "exchange.test."),
])
def test_valid_exchange_urls_are_accepted(value, host):
    assert validate_exchange_url("BINANCE_BASE_URL", value) == host


@pytest.mark.parametrize("value, problem", [
    ("https://exch-a.example:abc", "malformed host or port"),  # invalid port
    ("https://exch-a.example:0", "outside 1-65535"),
    ("https://exch-a.example:65536", "malformed host or port"),
    ("https://exch-a.example:", "malformed host or port"),  # empty port
    ("https://exch-a.example:08080", "malformed host or port"),
    ("https://exch-a.example:+80", "malformed host or port"),
    (" https://exch-a.example", "whitespace"),
    ("https://exch-a.example ", "whitespace"),  # trailing space
    ("https://exch-a.example\n", "whitespace"),
    ("https://exch a.example", "whitespace"),
    ("https://exch-a.example/pa th", "whitespace"),
    ("https://exch-a.example\x00", "control characters"),
    ("https://exch-ä.example", "non-ASCII"),
    ("ftp://exch-a.example", "http or https"),  # unsupported scheme
    ("file:///etc/exch-a", "http or https"),
    ("exch-a.example", "http or https"),  # no scheme
    ("//exch-a.example", "http or https"),
    ("https://", "no valid host"),  # missing host name
    ("https:///exch-a", "no valid host"),
    ("https://:443/exch-a", "no valid host"),
    ("https://-exch-a.example", "no valid host"),
    ("https://exch-a-.example", "no valid host"),
    ("https://exch_a.example", "no valid host"),
    ("https://exch-a..example", "no valid host"),
    ("https://1.2.3", "no valid host"),
    ("https://999.1.1.1", "no valid host"),
    ("http://[::1", "not a valid URL"),  # invalid structure
    ("https://user:s3cr3t-pw@exch-a.example", "credentials"),
    ("https://exch-a.example?token=s3cr3t-tok", "query or fragment"),
    ("https://exch-a.example?", "query or fragment"),
    ("https://exch-a.example#s3cr3t-frag", "query or fragment"),
    ("", "is empty"),
    (None, "is empty"),
])
def test_invalid_exchange_urls_are_rejected_without_echoing_them(value, problem):
    with pytest.raises(ServiceNotConfiguredError) as error:
        validate_exchange_url("BINANCE_BASE_URL", value)
    message = str(error.value)
    assert message.startswith("BINANCE_BASE_URL ") and problem in message
    for secret in ("exch", "s3cr3t", "user"):
        assert secret not in message


class RecordingSettings(SimpleNamespace):
    """Settings stand-in recording which attributes a factory reads."""

    def __getattribute__(self, name):
        if not name.startswith("_"):
            object.__getattribute__(self, "_read").add(name)
        return object.__getattribute__(self, name)


@pytest.mark.parametrize("exchange", sorted(ADAPTER_URL_SETTINGS))
def test_every_url_an_adapter_reads_is_validated(exchange):
    settings = RecordingSettings(**DEFAULTS)
    settings._read = set()
    create_adapter(exchange, settings).close()  # builds clients only: nothing is sent
    assert settings._read == set(ADAPTER_URL_SETTINGS[exchange])
    assert set(ADAPTER_URL_SETTINGS[exchange]) <= set(REFRESH_URL_SETTINGS)


def enabled(**overrides):
    values = {"DATABASE_URL": "postgresql://u@h/x_test", "WORKER_REFRESH_MARKET_DATA": True,
              **overrides}
    return Settings(_env_file=None, **values)


@pytest.mark.parametrize("name", REFRESH_URL_SETTINGS)
@pytest.mark.parametrize("value", ["https://exch-a.example:abc", "https://exch-a.example "])
def test_any_invalid_adapter_url_blocks_startup_when_refresh_is_enabled(name, value):
    with pytest.raises(ServiceNotConfiguredError) as error:
        build_market_data_refresher(enabled(**{name: value}))
    assert str(error.value).startswith(f"{name} ")


def test_the_live_tested_configuration_starts():
    r = build_market_data_refresher(enabled(BINANCE_BASE_URL="https://data-api.binance.vision"))
    assert isinstance(r, MarketDataRefresher)


@pytest.fixture
def started(monkeypatch):
    recorded = {}

    def fake_run_worker(session_factory, worker_id, **kw):
        recorded.update(kw, started=True)
        return worker.RunResult(worker.Outcome.IDLE)
    monkeypatch.setattr(worker, "run_worker", fake_run_worker)
    monkeypatch.setattr(worker, "install_signal_handlers", lambda stop: None)
    return recorded


def test_main_refuses_an_invalid_futures_url(started):
    code = worker.main(["--once"], session_factory=object(),
                       settings=enabled(BINANCE_FUTURES_URL="https://fapi.example:abc"))
    assert code == worker.EXIT_CONFIG == 2 and started == {}


def test_invalid_urls_do_not_block_a_worker_without_refresh(started):
    settings = enabled(WORKER_REFRESH_MARKET_DATA=False, BINANCE_BASE_URL="not a url",
                       BINANCE_FUTURES_URL="https://fapi.example:abc")
    assert worker.main(["--once"], session_factory=object(), settings=settings) == 0
    assert started["started"] and "run" not in started


def test_startup_log_shows_host_names_only(caplog):
    with caplog.at_level(logging.INFO, logger="backend.jobs.refresh"):
        build_market_data_refresher(enabled(
            BINANCE_BASE_URL="https://data-api.binance.vision:443/proxy/binance-path"))
    [record] = [r for r in caplog.records if "refresh enabled" in r.getMessage()]
    message = record.getMessage()
    assert "BINANCE_BASE_URL host data-api.binance.vision" in message
    assert "BINANCE_FUTURES_URL host fapi.binance.com" in message
    assert "/proxy" not in message and "binance-path" not in message and ":443" not in message


# --- 3. partial ingestion failure -------------------------------------------------------

def z(hour):
    return utc_z(T0 + hour * H)


def test_partial_refresh_keeps_written_ranges_and_reports_the_stored_data(monkeypatch):
    """Gap range 500..549 succeeds; the tail range 649..700 then fails (HTTP 503)."""
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    venue, store, clock = Venue(), MemoryCandleStore(), Monotonic()
    seeded = [candle(hour) for hour in [*range(400, 500), *range(550, 650)]]
    store.upsert(MARKET, "1h", seeded)
    venue.exchange.fail_from_hour = 649
    outcome = worker.run_once(h.factory, "w", analyze=memory_analysis(store, venue),
                              refresh=refresher(venue, store, clock))
    assert outcome.outcome is worker.Outcome.SUCCEEDED
    assert venue.windows() == [(500, 549, 50)] + [(649, 700, -1)] * 4  # 503, 4 attempts

    rows = stored(store)
    assert hours(rows) == list(range(400, 650))  # the earlier range is kept, nothing newer
    assert rows == sorted([*seeded, *(candle(hour) for hour in range(500, 550))],
                          key=lambda c: c.open_time)  # exact values, seeds unchanged

    result = result_of(h)
    assert result["result_schema_version"] == 1 and result["candle_count"] == 250
    assert result["as_of"] == z(650) and result["evidence"]["as_of"] == z(649)  # TD-57
    warning = fallback_warning("BINANCE", "upstream_unavailable", 503)
    assert result["warnings"][0] == warning
    assert result["warnings"][1].startswith("Data may be stale") and len(result["warnings"]) == 2
    assert all(w in result["evidence"]["known_gaps"] for w in result["warnings"])


def test_partial_refresh_with_recent_candles_has_no_stale_warning(monkeypatch):
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    venue, store, clock = Venue(), MemoryCandleStore(), Monotonic()
    store.upsert(MARKET, "1h", [candle(hour) for hour in [*range(400, 500), *range(550, 699)]])
    venue.exchange.fail_from_hour = 698  # tail 698..700 fails; 698 closed 1.5 h ago
    worker.run_once(h.factory, "w", analyze=memory_analysis(store, venue),
                    refresh=refresher(venue, store, clock))
    result = result_of(h)
    assert result["warnings"] == [fallback_warning("BINANCE", "upstream_unavailable", 503)]
    assert (result["candle_count"], result["as_of"]) == (299, z(699))
    assert hours(stored(store)) == list(range(400, 699))


def test_a_failed_page_writes_nothing_of_its_range_and_no_result_without_candles(monkeypatch):
    """Lookback 1000: the window 999..1999 needs two pages; the second fails, so the
    first page is not written either, and no analysis can succeed."""
    payload = canonical_payload(AnalysisJobRequest.model_validate({**LIVE, "lookback": 1000}))
    h = Harness(monkeypatch, payload=payload)
    venue, store, clock = Venue(), MemoryCandleStore(), Monotonic()
    venue.market.final.update({hour: final_values(hour) for hour in range(1000, 2100)})
    venue.market.now = at(1999)
    venue.exchange.fail_from_hour = 1999
    result = worker.run_once(h.factory, "w", analyze=memory_analysis(store, venue),
                             refresh=refresher(venue, store, clock), policy=NO_JITTER)
    assert venue.windows() == [(999, 1999, 1000)] + [(1999, 1999, -1)] * 4
    assert store.rows == {}  # all-or-nothing per range
    assert (result.outcome, result.error_code) == (worker.Outcome.RETRYING,
                                                   "upstream_unavailable")
    assert h.names() == ["claim", "requeue"]  # no false success


# --- T6.7 follow-up: a cooldown keeps the original classification -----------------------

TRIGGERS = [
    # (configure the simulated exchange, classification kept, cooldown s, HTTP status)
    pytest.param("120", "upstream_rate_limited", 120, 429, id="429-usable"),
    pytest.param("soon", "upstream_retry_after_exceeded", 60, 429, id="429-malformed"),
    pytest.param("100000", "upstream_retry_after_exceeded", 21600, 429, id="429-excessive"),
    pytest.param("ban:300", "upstream_banned", 300, 418, id="418"),
]


def triggering_venue(trigger):
    """A venue whose first kline request is rate-limited as `trigger` says; later
    requests are served normally (a later request means the cooldown was bypassed
    or has ended)."""
    calls = []
    venue = Venue()
    simulated = venue.exchange.transport()

    def handle(request):
        calls.append(request)
        if len(calls) > 1:
            return simulated.handle_request(request)
        if trigger.startswith("ban:"):
            return httpx.Response(418, headers={"Retry-After": trigger[4:]}, json={})
        return httpx.Response(429, headers={"Retry-After": trigger}, json={})
    venue.transport = httpx.MockTransport(handle)
    return venue, calls


def job(monkeypatch, r, venue, store):
    """One live worker job on the fake repository; (harness, RunResult)."""
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    outcome = worker.run_once(h.factory, "w", analyze=memory_analysis(store, venue), refresh=r,
                              policy=NO_JITTER)
    return h, outcome


def recorded(h):
    """(name, kwargs) of the outcome write: requeue, fail or complete."""
    [(name, kw)] = h.calls[1:]
    return name, kw


@pytest.mark.parametrize("trigger, code, seconds, status", TRIGGERS)
def test_a_job_without_candles_during_a_cooldown_fails_like_the_original_response(
        monkeypatch, trigger, code, seconds, status):
    venue, calls = triggering_venue(trigger)
    store, clock = MemoryCandleStore(), Monotonic()
    r = refresher(venue, store, clock)
    retryable = code == "upstream_rate_limited"

    h1, first = job(monkeypatch, r, venue, store)  # receives the rate limit itself
    assert (first.outcome, first.error_code) == (
        worker.Outcome.RETRYING if retryable else worker.Outcome.FAILED, code)
    assert len(calls) == 1 and r.cooldowns.active("BINANCE").error_code == code

    advance(venue, clock, 30)
    h2, second = job(monkeypatch, r, venue, store)  # skipped by the cooldown
    assert (second.outcome, second.error_code) == (first.outcome, code)
    assert len(calls) == 1  # no request during the cooldown
    name, kw = recorded(h2)
    assert kw["error_code"] == code and "ExchangeCooldownError" in kw["error_message"]
    if retryable:
        assert name == "requeue" and kw["delay"] == timedelta(seconds=seconds - 30)
    else:
        assert name == "fail"  # never retried as an ordinary rate limit (TD-58)


@pytest.mark.parametrize("trigger, code, seconds, status", TRIGGERS)
def test_jobs_with_stored_candles_fall_back_with_the_original_classification(
        monkeypatch, trigger, code, seconds, status):
    venue, calls = triggering_venue(trigger)
    store, clock = MemoryCandleStore(), Monotonic()
    store.upsert(MARKET, "1h", [candle(hour) for hour in range(300, 600)])  # stale
    r = refresher(venue, store, clock)

    h1, first = job(monkeypatch, r, venue, store)
    assert first.outcome is worker.Outcome.SUCCEEDED
    assert result_of(h1)["warnings"][0] == fallback_warning("BINANCE", code, status)

    advance(venue, clock, 30)
    h2, second = job(monkeypatch, r, venue, store)
    assert second.outcome is worker.Outcome.SUCCEEDED and len(calls) == 1
    result = result_of(h2)
    warning = cooldown_warning("BINANCE", code,
                               venue.market.now + timedelta(seconds=seconds - 30))
    assert result["warnings"][0] == warning and f"({code})" in warning
    assert "was skipped" in warning and "may not include the latest market data" in warning
    assert result["warnings"][1].startswith("Data may be stale") and len(result["warnings"]) == 2
    assert (result["result_schema_version"], result["candle_count"], result["as_of"]) == (
        1, 300, utc_z(T0 + 600 * H))  # the stored data, as before (TD-57)


def test_after_an_excessive_retry_after_jobs_fail_until_the_capped_cooldown_ends(monkeypatch):
    venue, calls = triggering_venue("100000")
    store, clock = MemoryCandleStore(), Monotonic()
    r = refresher(venue, store, clock)
    job(monkeypatch, r, venue, store)
    advance(venue, clock, MAX_COOLDOWN.total_seconds() - 1)
    assert job(monkeypatch, r, venue, store)[1].error_code == "upstream_retry_after_exceeded"
    advance(venue, clock, 1)
    h, probe = job(monkeypatch, r, venue, store)  # the cap has passed: one probe, served
    assert probe.outcome is worker.Outcome.SUCCEEDED and len(calls) == 2


@pytest.mark.parametrize("error, code", [
    (rate_limit(retry_after=120), "upstream_rate_limited"),
    (rate_limit(), "upstream_rate_limited"),  # no Retry-After: retried with backoff (TD-58)
    (rate_limit(malformed=True), "upstream_retry_after_exceeded"),
    (rate_limit(retry_after=1e9), "upstream_retry_after_exceeded"),
    (rate_limit(retry_after=math.inf), "upstream_retry_after_exceeded"),
    (rate_limit(status=418), "upstream_banned"),
    (rate_limit(status=418, retry_after=math.inf), "upstream_banned"),
])
def test_a_cooldown_records_the_classification_of_its_rate_limit(error, code):
    cooldowns = ExchangeCooldowns(clock=Monotonic())
    cooldowns.record("BINANCE", error)
    status = cooldowns.active("BINANCE")
    assert (status.error_code, status.status_code) == (code, error.status_code)
    assert classify(error).error_code == code  # the same as the original response


@pytest.mark.parametrize("error, code, status", [
    (rate_limit(retry_after=90), "upstream_rate_limited", 429),
    (rate_limit(malformed=True), "upstream_retry_after_exceeded", 429),
    (rate_limit(retry_after=1e9), "upstream_retry_after_exceeded", 429),
    (rate_limit(status=418, retry_after=90), "upstream_banned", 418),
])
def test_the_request_guard_refuses_with_the_original_classification(error, code, status):
    """The guard (the race path: a cooldown that began after the pre-check) carries
    the same classification as the pre-check would."""
    cooldowns = ExchangeCooldowns(clock=Monotonic())
    cooldowns.record("BINANCE", error)
    with pytest.raises(ExchangeCooldownError) as refused:
        with cooldowns.guard("BINANCE"):
            pytest.fail("a request was sent during the cooldown")
    assert (refused.value.original_error_code, refused.value.status_code) == (code, status)
    assert classify(refused.value).error_code == code


def test_severity_covers_every_rate_limit_classification():
    assert set(SEVERITY) == RATE_LIMIT_CODES
    assert SEVERITY[0] == "upstream_banned" and SEVERITY[-1] == "upstream_rate_limited"


def test_a_non_retryable_cooldown_is_never_downgraded_by_a_later_retryable_one():
    clock = Monotonic()
    cooldowns = ExchangeCooldowns(clock=clock)
    cooldowns.record("BINANCE", rate_limit(retry_after=1e9))  # exceeded, capped at 6 h
    assert cooldowns.record("BINANCE", rate_limit(retry_after=120)) == 21600
    clock.now += 120
    status = cooldowns.active("BINANCE")
    assert (status.error_code, status.remaining) == ("upstream_retry_after_exceeded", 21480)
    clock.now += 21480
    assert cooldowns.active("BINANCE") is None


def test_a_later_non_retryable_event_upgrades_a_retryable_cooldown_while_it_lasts():
    """rate_limited for 600 s, then a malformed Retry-After (exceeded, 60 s)."""
    clock = Monotonic()
    cooldowns = ExchangeCooldowns(clock=clock)
    cooldowns.record("BINANCE", rate_limit(retry_after=600))
    assert cooldowns.record("BINANCE", rate_limit(malformed=True)) == 600  # never shortened
    status = cooldowns.active("BINANCE")
    assert (status.error_code, status.remaining) == ("upstream_retry_after_exceeded", 600)
    clock.now += 60  # the exceeded event has ended; the rate limit has not
    status = cooldowns.active("BINANCE")
    assert (status.error_code, status.status_code, status.remaining) == (
        "upstream_rate_limited", 429, 540)


def test_a_ban_takes_precedence_with_its_own_status_while_it_lasts():
    clock = Monotonic()
    cooldowns = ExchangeCooldowns(clock=clock)
    cooldowns.record("BINANCE", rate_limit(retry_after=600))
    cooldowns.record("BINANCE", rate_limit(status=418, retry_after=300))
    cooldowns.record("BINANCE", rate_limit(retry_after=1e9))  # exceeded for 6 h
    status = cooldowns.active("BINANCE")
    assert (status.error_code, status.status_code, status.remaining) == (
        "upstream_banned", 418, 21600)
    clock.now += 300
    assert cooldowns.active("BINANCE").error_code == "upstream_retry_after_exceeded"
    clock.now += 21300
    assert cooldowns.active("BINANCE") is None


def test_overlapping_cooldowns_are_isolated_by_exchange():
    cooldowns = ExchangeCooldowns(clock=Monotonic())
    cooldowns.record("BINANCE", rate_limit(status=418, retry_after=300))
    cooldowns.record("BYBIT", RateLimitedError("x", service="BYBIT", status_code=429,
                                               retry_after=60))
    assert cooldowns.active("BINANCE").error_code == "upstream_banned"
    assert cooldowns.active("BYBIT").error_code == "upstream_rate_limited"
    assert cooldowns.active("OKX") is None


def test_jobs_during_overlapping_cooldowns_follow_the_most_restrictive_active_one(monkeypatch):
    venue, store, clock = Venue(), MemoryCandleStore(), Monotonic()
    r = refresher(venue, store, clock)
    r.cooldowns.record("BINANCE", rate_limit(retry_after=600))
    r.cooldowns.record("BINANCE", rate_limit(status=418, retry_after=60))
    h1, banned = job(monkeypatch, r, venue, store)
    assert (banned.outcome, banned.error_code) == (worker.Outcome.FAILED, "upstream_banned")
    advance(venue, clock, 60)  # the ban is over; the rate limit still runs for 540 s
    h2, limited = job(monkeypatch, r, venue, store)
    assert (limited.outcome, limited.error_code) == (worker.Outcome.RETRYING,
                                                     "upstream_rate_limited")
    assert recorded(h2)[1]["delay"] == timedelta(seconds=540)
    assert venue.requested == []  # nothing was sent during either cooldown
