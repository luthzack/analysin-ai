import math
from datetime import UTC, datetime

import httpx
import pytest

from backend.core.errors import ExternalServiceError, RateLimitedError
from backend.exchanges.http import ExchangeHttpClient, InvalidRetryAfterError, parse_retry_after


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def monotonic(self):
        return self.now


def make_client(responses, clock=None, **kw):
    """responses: list of httpx.Response or Exception, consumed in order."""
    calls = []
    queue = list(responses)

    def handler(request):
        calls.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    clock = clock or Clock()
    client = ExchangeHttpClient(
        "TEST",
        "https://example.invalid",
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        min_request_interval=0,
        **kw,
    )
    return client, calls, clock


def test_success_returns_json():
    client, calls, _ = make_client([httpx.Response(200, json={"ok": True})])
    assert client.get_json("/x", params={"a": 1}) == {"ok": True}
    assert calls[0].url.params["a"] == "1"


def test_retries_server_error_with_exponential_backoff():
    client, calls, clock = make_client(
        [httpx.Response(502), httpx.Response(503), httpx.Response(200, json=[1])]
    )
    assert client.get_json("/x") == [1]
    assert len(calls) == 3
    assert clock.sleeps == [0.5, 1.0]


def test_retries_transport_error():
    client, calls, _ = make_client(
        [httpx.ConnectError("down"), httpx.Response(200, json={"ok": 1})]
    )
    assert client.get_json("/x") == {"ok": 1}
    assert len(calls) == 2


def test_429_honours_retry_after():
    client, _, clock = make_client(
        [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, json={})]
    )
    client.get_json("/x")
    assert clock.sleeps == [7.0]


def test_gives_up_after_max_attempts_and_raises_rate_limited():
    client, calls, _ = make_client([httpx.Response(429)] * 3, max_attempts=3)
    with pytest.raises(RateLimitedError) as info:
        client.get_json("/x")
    assert len(calls) == 3
    assert info.value.status_code == 429


def test_418_ban_is_not_retried():
    client, calls, _ = make_client([httpx.Response(418, headers={"Retry-After": "120"})])
    with pytest.raises(RateLimitedError) as info:
        client.get_json("/x")
    assert len(calls) == 1
    assert info.value.retry_after == 120.0


def test_client_error_not_retried_and_body_not_leaked():
    client, calls, _ = make_client([httpx.Response(400, text="secret-ish upstream detail")])
    with pytest.raises(ExternalServiceError) as info:
        client.get_json("/x", params={"signature": "abc"})
    assert len(calls) == 1
    assert "upstream detail" not in str(info.value)
    assert "abc" not in str(info.value)


def test_invalid_json_raises():
    client, _, _ = make_client([httpx.Response(200, text="<html>")])
    with pytest.raises(ExternalServiceError):
        client.get_json("/x")


def test_min_request_interval_throttles():
    clock = Clock()
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={})

    client = ExchangeHttpClient(
        "TEST", "https://example.invalid", transport=httpx.MockTransport(handler),
        sleep=clock.sleep, monotonic=clock.monotonic, min_request_interval=0.25,
    )
    client.get_json("/a")
    client.get_json("/b")
    assert clock.sleeps == [0.25]


# --- Retry-After parsing (T6.5, J-6b) -----------------------------------------------------

NOW = datetime(2026, 11, 16, 12, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize("value, seconds", [
    ("0", 0.0), ("7", 7.0), (" 120 ", 120.0), ("21600", 21600.0), ("0007", 7.0),
    ("Mon, 16 Nov 2026 12:02:00 GMT", 120.0),  # IMF-fixdate, 2 minutes ahead
    ("Monday, 16-Nov-26 12:00:30 GMT", 30.0),  # obsolete RFC 850 form
    ("Mon Nov 16 12:01:00 2026", 60.0),  # asctime-date: implicitly GMT
    ("Mon Nov  6 12:00:00 2026", 0.0),  # asctime with a space-padded day (in the past)
])
def test_retry_after_accepts_delay_seconds_and_http_dates(value, seconds):
    if seconds is None:
        with pytest.raises(InvalidRetryAfterError):
            parse_retry_after(value, now=NOW)
    else:
        assert parse_retry_after(value, now=NOW) == seconds


def test_missing_retry_after_is_none():
    assert parse_retry_after(None, now=NOW) is None


def test_past_http_date_means_no_delay():
    assert parse_retry_after("Sun, 15 Nov 2026 12:00:00 GMT", now=NOW) == 0.0


def test_absurd_but_well_formed_delay_is_infinite_not_an_overflow():
    assert parse_retry_after("9" * 400, now=NOW) == math.inf


@pytest.mark.parametrize("value", [
    "", " ", "1.5", "-1", "+5", "1e3", "NaN", "nan", "inf", "Infinity", "-0", "0x10",
    "٣",  # Arabic-Indic digit: not ASCII delay-seconds
    "soon", "Mon, 16 Nov 2026 25:00:00 GMT", "Mon, 16 Nov 2026 12:00:00 -0000",
    "Mon, 32 Nov 2026 12:00:00 GMT", "Mon, 16 Nov 2026 12:00:00 +0700",
    "Mon, 16 Nov 2026 12:00:00 UTC", "Mon, 16 Nov 2026 12:00:00", "GMT",
])
def test_malformed_retry_after_is_rejected_not_treated_as_missing(value):
    with pytest.raises(InvalidRetryAfterError):
        parse_retry_after(value, now=NOW)


def test_429_with_malformed_retry_after_fails_closed_without_retrying():
    client, calls, clock = make_client(
        [httpx.Response(429, headers={"Retry-After": "1.5"}), httpx.Response(200, json={})])
    with pytest.raises(RateLimitedError) as info:
        client.get_json("/x")
    assert len(calls) == 1 and clock.sleeps == []
    assert info.value.retry_after_malformed is True and info.value.retry_after is None


def test_429_without_retry_after_is_retried_with_backoff():
    client, calls, clock = make_client([httpx.Response(429), httpx.Response(200, json={})])
    client.get_json("/x")
    assert len(calls) == 2 and clock.sleeps == [0.5]


@pytest.mark.parametrize("seconds", ["61", "3600", "21601", "9" * 400])
def test_429_with_a_retry_after_above_the_wait_limit_is_raised_instead_of_sleeping(seconds):
    client, calls, clock = make_client(
        [httpx.Response(429, headers={"Retry-After": seconds}), httpx.Response(200, json={})])
    with pytest.raises(RateLimitedError) as info:
        client.get_json("/x")
    assert len(calls) == 1 and clock.sleeps == []  # never retried earlier, never blocked
    assert info.value.retry_after == float(seconds) and info.value.retry_after_malformed is False


@pytest.mark.parametrize("seconds", ["30", "31", "60"])
def test_429_retry_after_up_to_the_wait_limit_is_waited_for(seconds):
    client, calls, clock = make_client(
        [httpx.Response(429, headers={"Retry-After": seconds}), httpx.Response(200, json={})])
    client.get_json("/x")
    assert len(calls) == 2 and clock.sleeps == [float(seconds)]


def test_wait_limit_is_independent_of_the_backoff_cap():
    # backoff_max caps only the exponential backoff; it does not decide when to raise.
    client, calls, clock = make_client(
        [httpx.Response(429, headers={"Retry-After": "45"}), httpx.Response(502),
         httpx.Response(200, json={})], backoff_max=1.0)
    client.get_json("/x")
    assert clock.sleeps == [45.0, 1.0]  # Retry-After waited in full; backoff capped at 1 s
    client, calls, clock = make_client(
        [httpx.Response(429, headers={"Retry-After": "11"})], max_retry_after_wait=10.0)
    with pytest.raises(RateLimitedError):
        client.get_json("/x")
    assert clock.sleeps == []


@pytest.mark.parametrize("bad", [-1.0, math.nan, math.inf])
def test_wait_limit_must_be_finite_and_non_negative(bad):
    with pytest.raises(ValueError):
        ExchangeHttpClient("TEST", "https://example.invalid", max_retry_after_wait=bad)


def test_418_with_malformed_retry_after_is_still_a_ban():
    client, calls, _ = make_client([httpx.Response(418, headers={"Retry-After": "x"})])
    with pytest.raises(RateLimitedError) as info:
        client.get_json("/x")
    assert len(calls) == 1 and info.value.status_code == 418
