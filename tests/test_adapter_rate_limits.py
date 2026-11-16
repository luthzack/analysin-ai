"""HTTP 429 handling through the real Binance, Bybit and OKX adapters (T6.5 Step 1).

Each adapter runs on a real ExchangeHttpClient over httpx.MockTransport. The
first response is an HTTP 429 with the Retry-After under test; later responses
are the adapter's normal synthetic success (the fakes of the adapter test
modules). Sleeps are recorded, never performed.

Policy under test (backend/exchanges/http.py):
- Retry-After absent: client backoff (0.5 s), then retry;
- Retry-After <= max_retry_after_wait (60 s): wait exactly that long, then retry;
- Retry-After > 60 s: raise RateLimitedError at once (no sleep, no retry);
- malformed Retry-After: raise at once with retry_after_malformed=True.
"""

from datetime import timedelta

import httpx
import pytest

from backend.core.errors import RateLimitedError
from backend.exchanges.base import MarketType
from backend.exchanges.binance import BinanceAdapter
from backend.exchanges.bybit import BybitAdapter
from backend.exchanges.http import ExchangeHttpClient
from backend.exchanges.okx import OkxAdapter
from backend.jobs.policy import classify
from backend.market.intervals import to_millis

import test_binance_adapter as binance_t
import test_bybit_adapter as bybit_t
import test_okx_adapter as okx_t

T0 = bybit_t.T0
HOUR_MS = 3_600_000


class RateLimitedOnce:
    """429 with `headers` for the first request, then delegates to `success`."""

    def __init__(self, success, headers):
        self.success, self.headers, self.requests = success, headers, []

    def __call__(self, request):
        self.requests.append(request)
        if len(self.requests) == 1:
            return httpx.Response(429, headers=self.headers)
        return self.success(request)


def _client(service, base_url, handler, sleeps):
    return ExchangeHttpClient(service, base_url, transport=httpx.MockTransport(handler),
                              min_request_interval=0, sleep=sleeps.append)


def binance(headers, sleeps):
    start = to_millis(T0)
    success = lambda request: httpx.Response(  # noqa: E731
        200, json=[binance_t.kline(start), binance_t.kline(start + binance_t.MIN_MS)])
    handler = RateLimitedOnce(success, headers)
    adapter = BinanceAdapter(_client("BINANCE", "https://spot.test", handler, sleeps),
                             _client("BINANCE", "https://fapi.test", handler, sleeps),
                             now=lambda: T0 + timedelta(days=1))
    fetch = lambda: adapter.fetch_candles(MarketType.SPOT, "BTCUSDT", "1m", T0,  # noqa: E731
                                          end=T0 + timedelta(minutes=1), limit=2)
    return fetch, handler


def bybit(headers, sleeps):
    success = bybit_t.FakeBybit(available_ms=[to_millis(T0) + i * HOUR_MS for i in range(3)])
    handler = RateLimitedOnce(success, headers)
    adapter = BybitAdapter(_client("BYBIT", "https://bybit.test", handler, sleeps),
                           now=lambda: T0 + timedelta(days=30))
    fetch = lambda: adapter.fetch_candles(MarketType.SPOT, "BTCUSDT", "1h", T0,  # noqa: E731
                                          end=T0 + timedelta(hours=2), limit=3)
    return fetch, handler


def okx(headers, sleeps):
    success = okx_t.FakeOkx(available=[to_millis(T0) + i * HOUR_MS for i in range(3)])
    handler = RateLimitedOnce(success, headers)
    adapter = OkxAdapter(_client("OKX", "https://okx.test", handler, sleeps))
    fetch = lambda: adapter.fetch_candles(MarketType.SPOT, "BTC-USDT", "1h", T0,  # noqa: E731
                                          end=T0 + timedelta(hours=2), limit=3)
    return fetch, handler


ADAPTERS = {"BINANCE": binance, "BYBIT": bybit, "OKX": okx}


@pytest.mark.parametrize("exchange", ADAPTERS)
@pytest.mark.parametrize("headers, expected_sleep", [
    ({}, 0.5),  # absent: the client's own exponential backoff (first step)
    ({"Retry-After": "0"}, 0.0),
    ({"Retry-After": "30"}, 30.0),
    ({"Retry-After": "31"}, 31.0),
    ({"Retry-After": "60"}, 60.0),  # the wait limit itself is still waited for
])
def test_short_or_absent_retry_after_is_waited_for_then_retried(exchange, headers,
                                                                 expected_sleep):
    sleeps = []
    fetch, handler = ADAPTERS[exchange](headers, sleeps)
    candles = fetch()
    assert candles, "the retried request must return the adapter's candles"
    assert len(handler.requests) == 2  # exactly one retry, no duplicate requests
    assert sleeps == [expected_sleep]


@pytest.mark.parametrize("exchange", ADAPTERS)
def test_retry_after_above_60_seconds_propagates_at_once(exchange):
    sleeps = []
    fetch, handler = ADAPTERS[exchange]({"Retry-After": "61"}, sleeps)
    with pytest.raises(RateLimitedError) as info:
        fetch()
    error = info.value
    assert (error.service, error.status_code, error.retry_after) == (exchange, 429, 61.0)
    assert error.retry_after_malformed is False
    assert len(handler.requests) == 1 and sleeps == []  # no wait, no retry
    failure = classify(error)  # the job layer can defer it, no earlier than requested
    assert (failure.error_code, failure.retryable) == ("upstream_rate_limited", True)
    assert failure.min_delay == timedelta(seconds=61)


@pytest.mark.parametrize("exchange", ADAPTERS)
@pytest.mark.parametrize("value", ["1.5", "soon", "-5", "Mon, 16 Nov 2026 12:00:00 +0700"])
def test_malformed_retry_after_fails_closed(exchange, value):
    sleeps = []
    fetch, handler = ADAPTERS[exchange]({"Retry-After": value}, sleeps)
    with pytest.raises(RateLimitedError) as info:
        fetch()
    error = info.value
    assert (error.service, error.status_code, error.retry_after) == (exchange, 429, None)
    assert error.retry_after_malformed is True
    assert len(handler.requests) == 1 and sleeps == []
    assert classify(error).error_code == "upstream_retry_after_exceeded"
