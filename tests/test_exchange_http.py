import httpx
import pytest

from backend.core.errors import ExternalServiceError, RateLimitedError
from backend.exchanges.http import ExchangeHttpClient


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
