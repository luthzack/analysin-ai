"""Phase 2A: the collectors' hardened HTTP client. Every exchange is an httpx.MockTransport."""

import logging
import threading
import time

import httpx
import pytest

from backend.intelligence.http import FetchError, FetchPolicy, SafeHttpClient, check_url

HOSTS = frozenset({"api.example.org"})
URL = "https://api.example.org/v1/thing"
SECRET = "sk-test-SECRET-0123456789"


class Recorder:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item


def client(handler, *, sleeps=None, **policy) -> SafeHttpClient:
    sleeps = sleeps if sleeps is not None else []
    return SafeHttpClient(allowed_hosts=HOSTS, policy=FetchPolicy(**policy),
                          transport=httpx.MockTransport(handler), sleep=sleeps.append)


@pytest.mark.parametrize("url", [
    "http://api.example.org/v1",                # not https
    "https://evil.example.com/v1",              # not on the allow-list
    "https://127.0.0.1/v1",                     # IP literal
    "https://[::1]/v1",
    "https://user:pw@api.example.org/v1",       # credentials
    "https://api.example.org:8443/v1",          # other port
    "https://api.example.org.evil.com/v1",      # suffix trick
    "https://api.example.org/v1 x",             # whitespace
    "file:///etc/passwd",
    "https://api.example.org:99999/",           # bad port
])
def test_unsafe_urls_are_refused_without_a_request(url):
    rec = Recorder(httpx.Response(200, content=b"{}"))
    with pytest.raises(FetchError) as err:
        client(rec).get(url)
    assert err.value.code == "url_not_allowed"
    assert rec.requests == []


def test_check_url_accepts_allow_listed_https():
    check_url("https://API.example.org/x?y=1", HOSTS)


def test_redirect_is_not_followed():
    rec = Recorder(httpx.Response(302, headers={"location": "https://169.254.169.254/"}))
    with pytest.raises(FetchError) as err:
        client(rec).get(URL)
    assert err.value.code == "redirect_refused"
    assert len(rec.requests) == 1


def test_timeout_is_retried_with_bounded_backoff():
    sleeps: list[float] = []
    rec = Recorder(httpx.ReadTimeout("slow"))
    with pytest.raises(FetchError) as err:
        client(rec, sleeps=sleeps, max_attempts=3).get(URL)
    assert err.value.code == "timeout"
    assert len(rec.requests) == 3
    assert sleeps == [0.5, 1.0]


def test_server_errors_are_retried_then_reported():
    sleeps: list[float] = []
    rec = Recorder(httpx.Response(500), httpx.Response(503), httpx.Response(502))
    with pytest.raises(FetchError) as err:
        client(rec, sleeps=sleeps).get(URL)
    assert (err.value.code, err.value.status_code) == ("upstream_unavailable", 502)
    assert len(rec.requests) == 3 and sleeps == [0.5, 1.0]


def test_backoff_is_capped():
    sleeps: list[float] = []
    rec = Recorder(httpx.Response(500))
    with pytest.raises(FetchError):
        client(rec, sleeps=sleeps, max_attempts=5, backoff_base=4, backoff_max=6).get(URL)
    assert sleeps == [4, 6, 6, 6]


def test_retry_after_is_honoured_then_succeeds():
    sleeps: list[float] = []
    rec = Recorder(httpx.Response(429, headers={"retry-after": "2"}),
                   httpx.Response(200, content=b"ok"))
    response = client(rec, sleeps=sleeps).get(URL)
    assert response.body == b"ok" and sleeps == [2.0]


def test_long_retry_after_is_raised_at_once():
    rec = Recorder(httpx.Response(429, headers={"retry-after": "3600"}))
    with pytest.raises(FetchError) as err:
        client(rec).get(URL)
    assert err.value.code == "rate_limited" and err.value.retry_after == 3600
    assert len(rec.requests) == 1


def test_malformed_retry_after_is_not_retried():
    rec = Recorder(httpx.Response(429, headers={"retry-after": "soon"}))
    with pytest.raises(FetchError) as err:
        client(rec).get(URL)
    assert err.value.code == "rate_limited" and len(rec.requests) == 1


def test_429_without_retry_after_uses_backoff():
    sleeps: list[float] = []
    rec = Recorder(httpx.Response(429))
    with pytest.raises(FetchError):
        client(rec, sleeps=sleeps).get(URL)
    assert len(rec.requests) == 3 and sleeps == [0.5, 1.0]


@pytest.mark.parametrize("status,code", [(401, "auth_failed"), (403, "auth_failed"),
                                         (404, "not_found"), (400, "request_rejected"),
                                         (422, "request_rejected")])
def test_client_errors_are_not_retried(status, code):
    rec = Recorder(httpx.Response(status))
    with pytest.raises(FetchError) as err:
        client(rec).get(URL)
    assert err.value.code == code and len(rec.requests) == 1


def test_declared_oversize_body_is_refused():
    rec = Recorder(httpx.Response(200, headers={"content-length": "999999"}, content=b"x"))
    with pytest.raises(FetchError) as err:
        client(rec, max_bytes=1000).get(URL)
    assert err.value.code == "response_too_large"


def test_streamed_oversize_body_is_refused():
    def stream():
        for _ in range(100):
            yield b"x" * 100

    rec = Recorder(httpx.Response(200, content=stream()))
    with pytest.raises(FetchError) as err:
        client(rec, max_bytes=1000).get(URL)
    assert err.value.code == "response_too_large"


def test_network_failure_is_reported_by_type_only():
    rec = Recorder(httpx.ConnectError(f"cannot connect with {SECRET}"))
    with pytest.raises(FetchError) as err:
        client(rec, max_attempts=1).get(URL)
    assert err.value.code == "network_error"
    assert SECRET not in str(err.value)


def test_secrets_never_reach_messages_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    rec = Recorder(httpx.Response(401, content=f"bad key {SECRET}".encode()))
    with pytest.raises(FetchError) as err:
        client(rec).get(URL, params={"api_key": SECRET}, headers={"x-api-key": SECRET})
    assert rec.requests[0].headers["x-api-key"] == SECRET  # sent in the header
    assert SECRET not in str(err.value)
    # httpx itself logs request URLs at INFO; backend.core.logging raises it to WARNING
    # (REQUEST_URL_LOGGERS), and collectors send secrets in headers only (never in a query).
    ours = [r.getMessage() + str(r.__dict__) for r in caplog.records
            if r.name.startswith("backend.")]
    assert ours and all(SECRET not in text for text in ours)
    assert "api.example.org/v1/thing" in str(err.value)


def test_header_secret_appears_nowhere_in_logs(caplog):
    caplog.set_level(logging.DEBUG)
    rec = Recorder(httpx.Response(403, content=f"bad key {SECRET}".encode()))
    with pytest.raises(FetchError):
        client(rec).get(URL, headers={"authorization": f"Bearer {SECRET}"})
    assert SECRET not in caplog.text


def test_proxies_from_environment_are_ignored(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    rec = Recorder(httpx.Response(200, content=b"ok"))
    assert client(rec).get(URL).body == b"ok"


def test_minimum_interval_per_host():
    sleeps: list[float] = []
    clock = [100.0]
    c = SafeHttpClient(allowed_hosts=HOSTS, min_interval_by_host={"api.example.org": 5.0},
                       transport=httpx.MockTransport(Recorder(httpx.Response(200))),
                       sleep=sleeps.append, monotonic=lambda: clock[0])
    c.get(URL)
    clock[0] += 1.0
    c.get(URL)
    assert sleeps == [4.0]


def test_concurrency_is_limited():
    lock = threading.Lock()
    state = {"now": 0, "max": 0}

    def handler(request):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.02)
        with lock:
            state["now"] -= 1
        return httpx.Response(200)

    c = client(handler, max_concurrency=2)
    threads = [threading.Thread(target=c.get, args=(URL,)) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert state["max"] <= 2


@pytest.mark.parametrize("field,value", [("timeout_seconds", 0), ("timeout_seconds", 120),
                                         ("max_attempts", 0), ("max_attempts", 10),
                                         ("max_bytes", 0), ("max_concurrency", 0),
                                         ("backoff_max", float("inf"))])
def test_policy_bounds(field, value):
    with pytest.raises(ValueError):
        FetchPolicy(**{field: value})
