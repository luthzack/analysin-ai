"""T8.6: Gemini vision adapter and the process-local request guard.

Every HTTP exchange goes through httpx.MockTransport: no real Gemini request
is ever made. The key used here is a dummy value.
"""

import base64
import json
import logging

import httpx
import pytest
from pydantic import SecretStr

from backend.core.errors import ExternalServiceError, RateLimitedError
from backend.vision.config import GeminiConfig, GeminiNotConfiguredError
from backend.vision.gemini import (
    API_BASE,
    MAX_RESPONSE_BYTES,
    GeminiError,
    GeminiVisionProvider,
    VisionOutputBlockedError,
    model_path,
    reply_text,
)
from backend.vision.limits import (
    DEFAULT_QUOTA_COOLDOWN,
    TRANSIENT_COOLDOWN,
    VisionCooldownError,
    VisionQuotaExhaustedError,
    VisionRequestGuard,
    VisionRequestLimitError,
)
from backend.vision.provider import (
    INSTRUCTIONS,
    VisionInputError,
    VisionOutputError,
    classify_failure,
    extract_chart,
)
from backend.vision.schema import extraction_json_schema

KEY = "dummy-gemini-key-0123456789"
MODEL = "gemini-test-model"
IMAGE = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

VALID = {
    "status": "chart_detected",
    "symbol": {"displayed": "BINANCE:BTCUSDT", "normalized": "BTC/USDT", "confidence": 0.9},
    "exchange": {"value": "Binance", "confidence": 0.8},
    "market_type": {"value": None, "confidence": 0.0},
    "timeframe": {"value": "4h", "confidence": 0.9},
    "chart_title": {"value": None, "confidence": 0.0},
    "chart_type": {"value": "candlestick", "confidence": 0.95},
    "indicators": [], "uncertainties": [], "unreadable_fields": [],
}


def answer(text: str, finish="STOP") -> dict:
    return {"candidates": [{"content": {"role": "model", "parts": [{"text": text}]},
                            "finishReason": finish}]}


def config(*, cap=10, timeout=5.0, model=MODEL) -> GeminiConfig:
    return GeminiConfig(model=model, timeout_seconds=timeout, max_requests_per_day=cap,
                        api_key=SecretStr(KEY))


class Recorder:
    """A MockTransport handler that records requests and replays one response."""

    def __init__(self, status=200, body=None, headers=None, raises=None, raw=None):
        self.status, self.headers, self.raises = status, headers or {}, raises
        self.raw = raw if raw is not None else json.dumps(
            answer(json.dumps(VALID)) if body is None else body).encode()
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raises is not None:
            raise self.raises
        return httpx.Response(self.status, content=self.raw, headers=self.headers)


def provider(handler, *, guard=None, **kwargs) -> GeminiVisionProvider:
    return GeminiVisionProvider(config(**kwargs), guard or VisionRequestGuard(),
                                transport=httpx.MockTransport(handler))


def call(p: GeminiVisionProvider) -> str:
    return p.extract_json(IMAGE, "image/png", INSTRUCTIONS, extraction_json_schema())


class Clock:
    def __init__(self, start=1_800_000_000.0):
        self.now = start

    def __call__(self):
        return self.now


# --- success and request shape ------------------------------------------------------------

def test_successful_extraction_through_extract_chart():
    handler = Recorder()
    result = extract_chart(provider(handler), IMAGE, "image/png")
    assert result.provider == "gemini" and result.model == MODEL
    assert result.extraction.symbol.displayed == "BINANCE:BTCUSDT"
    assert len(handler.requests) == 1


def test_request_uses_header_key_and_documented_endpoint():
    handler = Recorder()
    call(provider(handler))
    request = handler.requests[0]
    assert request.method == "POST"
    assert str(request.url) == f"{API_BASE}/models/{MODEL}:generateContent"
    assert request.url.scheme == "https"
    assert request.headers["x-goog-api-key"] == KEY
    assert KEY not in str(request.url) and not request.url.query
    body = json.loads(request.content)
    part = body["contents"][0]["parts"][0]["inlineData"]
    assert part["mimeType"] == "image/png" and base64.b64decode(part["data"]) == IMAGE
    assert body["systemInstruction"]["parts"][0]["text"] == INSTRUCTIONS
    config_ = body["generationConfig"]
    assert config_["responseMimeType"] == "application/json"
    assert config_["responseJsonSchema"] == extraction_json_schema()
    assert config_["temperature"] == 0


def test_models_prefix_is_accepted_and_bad_model_names_are_refused():
    assert model_path("models/gemini-x") == "models/gemini-x"
    for bad in ("../secret", "gemini x", "a/b", "", "gemini?key=1"):
        with pytest.raises(GeminiNotConfiguredError):
            model_path(bad)


def test_key_never_appears_in_logs_or_errors(caplog):
    caplog.set_level(logging.DEBUG)
    for handler in (Recorder(), Recorder(status=403), Recorder(status=500),
                    Recorder(raises=httpx.ConnectError("boom"))):
        try:
            call(provider(handler))
        except Exception as error:  # noqa: BLE001 - the text is what is checked
            assert KEY not in str(error) and KEY not in repr(error)
    assert KEY not in caplog.text
    assert KEY not in repr(config())


def test_tls_verification_and_no_env_proxies(monkeypatch):
    seen = {}
    real = httpx.Client

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", spy)
    call(provider(Recorder()))
    assert seen["verify"] is True and seen["trust_env"] is False
    assert seen["follow_redirects"] is False
    assert seen["timeout"] == httpx.Timeout(5.0)


def test_oversized_image_is_refused_before_any_request():
    handler = Recorder()
    with pytest.raises(VisionInputError):
        provider(handler).extract_json(b"x" * (15 * 1024 * 1024 + 1), "image/png",
                                       INSTRUCTIONS, {})
    assert handler.requests == []


# --- HTTP failures ---------------------------------------------------------------------------

@pytest.mark.parametrize("status,body,code", [
    (400, {"error": {"code": 400, "status": "INVALID_ARGUMENT"}}, "vision_request_rejected"),
    (400, {"error": {"status": "INVALID_ARGUMENT", "details": [
        {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}]}},
     "vision_provider_auth_failed"),
    (401, {}, "vision_provider_auth_failed"),
    (403, {"error": {"status": "PERMISSION_DENIED"}}, "vision_provider_auth_failed"),
    (404, {"error": {"status": "NOT_FOUND"}}, "vision_model_not_found"),
    (500, {}, "vision_upstream_unavailable"),
    (503, {"error": {"status": "UNAVAILABLE"}}, "vision_upstream_unavailable"),
])
def test_http_errors_are_classified(status, body, code):
    secret_text = "UPSTREAM-SECRET-TEXT"
    body = {**body, "echo": secret_text}
    with pytest.raises(GeminiError) as error:
        call(provider(Recorder(status=status, body=body)))
    assert error.value.code == code and error.value.status_code == status
    assert isinstance(error.value, ExternalServiceError)
    assert secret_text not in str(error.value)
    expected = "upstream_rejected" if status < 500 else "upstream_unavailable"
    assert classify_failure(error.value).error_code == expected


def test_429_rate_limit_honours_retry_after_header():
    with pytest.raises(RateLimitedError) as error:
        call(provider(Recorder(status=429, headers={"Retry-After": "17"}, body={})))
    assert not isinstance(error.value, VisionQuotaExhaustedError)
    assert error.value.retry_after == 17.0 and error.value.status_code == 429


def test_429_retry_info_delay_is_used_without_header():
    body = {"error": {"status": "RESOURCE_EXHAUSTED", "details": [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"}]}}
    with pytest.raises(RateLimitedError) as error:
        call(provider(Recorder(status=429, body=body)))
    assert error.value.retry_after == 37.0


def test_daily_quota_exhaustion_is_distinguished():
    body = {"error": {"status": "RESOURCE_EXHAUSTED", "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
            {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]}}
    with pytest.raises(VisionQuotaExhaustedError) as error:
        call(provider(Recorder(status=429, body=body)))
    assert error.value.code == "vision_quota_exhausted"


def test_malformed_retry_after_is_flagged():
    with pytest.raises(RateLimitedError) as error:
        call(provider(Recorder(status=429, headers={"Retry-After": "soon"}, body={})))
    assert error.value.retry_after is None and error.value.retry_after_malformed


def test_timeout_and_network_failure():
    with pytest.raises(TimeoutError):
        call(provider(Recorder(raises=httpx.ReadTimeout("slow"))))
    with pytest.raises(ConnectionError):
        call(provider(Recorder(raises=httpx.ConnectError("refused"))))
    assert classify_failure(TimeoutError("x")).error_code == "upstream_unavailable"


def test_slow_body_exceeding_the_deadline_is_a_timeout():
    ticks = iter([0.0, 100.0, 200.0])

    class Slow(httpx.SyncByteStream):
        def __iter__(self):
            yield b"{"
            yield b"}"

    def handler(request):
        return httpx.Response(200, stream=Slow())

    p = GeminiVisionProvider(config(), VisionRequestGuard(),
                             transport=httpx.MockTransport(handler),
                             monotonic=lambda: next(ticks))
    with pytest.raises(TimeoutError):
        call(p)


def test_oversized_response_is_rejected():
    with pytest.raises(VisionOutputError):
        call(provider(Recorder(raw=b" " * (MAX_RESPONSE_BYTES + 1))))


# --- response bodies --------------------------------------------------------------------------

def test_prompt_blocked_by_safety():
    body = {"promptFeedback": {"blockReason": "SAFETY"}}
    with pytest.raises(VisionOutputBlockedError) as error:
        call(provider(Recorder(body=body)))
    assert classify_failure(error.value).error_code == "vision_output_blocked"


@pytest.mark.parametrize("reason", ["SAFETY", "PROHIBITED_CONTENT", "IMAGE_SAFETY"])
def test_candidate_blocked(reason):
    with pytest.raises(VisionOutputBlockedError):
        call(provider(Recorder(body=answer("", finish=reason))))


@pytest.mark.parametrize("body", [{}, {"candidates": []}, answer(""), answer("   "),
                                  {"candidates": [{"finishReason": "STOP"}]}])
def test_empty_output(body):
    with pytest.raises(VisionOutputError) as error:
        call(provider(Recorder(body=body)))
    assert error.value.code == "vision_output_invalid"
    assert error.value.issues[0].startswith("empty")


def test_truncated_output():
    with pytest.raises(VisionOutputError) as error:
        call(provider(Recorder(body=answer('{"status": "chart_', finish="MAX_TOKENS"))))
    assert error.value.issues == ["truncated: MAX_TOKENS"]


def test_non_json_http_body():
    with pytest.raises(VisionOutputError):
        call(provider(Recorder(raw=b"<html>gateway</html>")))


def test_malformed_json_answer_and_invalid_schema_fail_validation():
    for text in ('{"status": "chart_detected",', json.dumps({**VALID, "price": 64000})):
        with pytest.raises(VisionOutputError) as error:
            extract_chart(provider(Recorder(body=answer(text))), IMAGE, "image/png")
        assert error.value.code == "vision_output_invalid"


def test_thought_parts_are_ignored():
    body = {"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"text": "thinking...", "thought": True}, {"text": json.dumps(VALID)}]}}]}
    assert json.loads(reply_text(body)) == VALID


# --- request guard -----------------------------------------------------------------------------

def test_cap_zero_sends_nothing():
    handler = Recorder()
    with pytest.raises(VisionRequestLimitError):
        call(provider(handler, cap=0))
    assert handler.requests == []


def test_cap_reached_blocks_further_requests_until_next_utc_day():
    wall = Clock()
    guard = VisionRequestGuard(wall_clock=wall)
    handler = Recorder()
    p = provider(handler, guard=guard, cap=2)
    call(p)
    call(p)
    with pytest.raises(VisionRequestLimitError) as error:
        call(p)
    assert len(handler.requests) == 2 and guard.used_today() == 2
    assert 0 < error.value.retry_after <= 86_400
    wall.now += 86_400
    call(p)
    assert len(handler.requests) == 3


def test_failed_attempts_count_towards_the_cap():
    guard = VisionRequestGuard()
    with pytest.raises(ConnectionError):
        call(provider(Recorder(raises=httpx.ConnectError("x")), guard=guard, cap=1))
    assert guard.used_today() == 1


@pytest.mark.parametrize("limit", [None, -1, True, "10", 1.5])
def test_invalid_limit_fails_closed(limit):
    with pytest.raises(VisionRequestLimitError):
        with VisionRequestGuard().request(limit):
            pytest.fail("request must not be sent")


def test_guard_fails_closed_when_the_clock_fails():
    def broken():
        raise OSError("clock")

    with pytest.raises(VisionRequestLimitError):
        with VisionRequestGuard(wall_clock=broken).request(5):
            pytest.fail("request must not be sent")


def test_rate_limit_starts_a_cooldown_that_blocks_requests():
    mono = Clock(0.0)
    guard = VisionRequestGuard(monotonic=mono)
    limited = Recorder(status=429, headers={"Retry-After": "20"}, body={})
    with pytest.raises(RateLimitedError):
        call(provider(limited, guard=guard))
    ok = Recorder()
    with pytest.raises(VisionCooldownError) as error:
        call(provider(ok, guard=guard))
    assert error.value.code == "vision_rate_limited" and error.value.retry_after == 20
    assert ok.requests == []
    mono.now += 21
    call(provider(ok, guard=guard))
    assert len(ok.requests) == 1


def test_quota_exhaustion_cooldown_defaults_to_one_hour():
    mono = Clock(0.0)
    guard = VisionRequestGuard(monotonic=mono)
    body = {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                   "violations": [{"quotaId": "RequestsPerDay"}]}]}}
    with pytest.raises(VisionQuotaExhaustedError):
        call(provider(Recorder(status=429, body=body), guard=guard))
    with pytest.raises(VisionCooldownError) as error:
        call(provider(Recorder(), guard=guard))
    assert error.value.code == "vision_quota_exhausted"
    assert error.value.retry_after == DEFAULT_QUOTA_COOLDOWN.total_seconds()


def test_cooldown_is_capped_at_six_hours():
    mono = Clock(0.0)
    guard = VisionRequestGuard(monotonic=mono)
    with pytest.raises(RateLimitedError):
        call(provider(Recorder(status=429, headers={"Retry-After": "999999"}, body={}),
                      guard=guard))
    with pytest.raises(VisionCooldownError) as error:
        call(provider(Recorder(), guard=guard))
    assert error.value.retry_after == 6 * 3600


@pytest.mark.parametrize("failure", [Recorder(status=502),
                                     Recorder(raises=httpx.ReadTimeout("t")),
                                     Recorder(raises=httpx.ConnectError("c"))])
def test_transient_failures_start_a_short_cooldown(failure):
    mono = Clock(0.0)
    guard = VisionRequestGuard(monotonic=mono)
    with pytest.raises((ExternalServiceError, TimeoutError, ConnectionError)):
        call(provider(failure, guard=guard))
    with pytest.raises(VisionCooldownError) as error:
        call(provider(Recorder(), guard=guard))
    assert error.value.code == "vision_upstream_unavailable"
    assert error.value.retry_after == TRANSIENT_COOLDOWN.total_seconds()


def test_client_errors_do_not_start_a_cooldown():
    guard = VisionRequestGuard()
    with pytest.raises(GeminiError):
        call(provider(Recorder(status=400, body={}), guard=guard))
    call(provider(Recorder(), guard=guard))


def test_exactly_one_request_per_call_no_retries():
    for handler in (Recorder(status=503), Recorder(status=429, body={}),
                    Recorder(raises=httpx.ConnectError("x"))):
        with pytest.raises(Exception):  # noqa: B017 - any classified failure
            call(provider(handler))
        assert len(handler.requests) == 1


def test_only_the_gemini_host_is_contacted():
    hosts = set()

    def handler(request):
        hosts.add(request.url.host)
        return httpx.Response(200, json=answer(json.dumps(VALID)))

    call(provider(handler))
    assert hosts == {"generativelanguage.googleapis.com"}
