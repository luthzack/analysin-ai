"""Gemini text provider for AI interpretation (LLMProvider).

Offline: every exchange goes through httpx.MockTransport; the key is a dummy value.
Unit tests inject a fresh VisionRequestGuard; the process-wide guard is only checked
by identity and never spent.
"""

import inspect
import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

import backend.vision.gemini as gemini_module
from backend.ai.gemini_text import (
    GeminiTextProvider,
    InterpretationProviderError,
    InterpretationUnavailableError,
    gemini_text_provider,
)
from backend.ai.interpreter import (
    SYSTEM_PROMPT,
    InterpretationError,
    build_user_message,
    interpret,
)
from backend.ai.schema import interpretation_json_schema
from backend.vision.gemini import API_BASE, MAX_RESPONSE_BYTES
from backend.vision.limits import (
    TRANSIENT_COOLDOWN,
    VisionCooldownError,
    VisionRequestGuard,
    shared_gemini_guard,
)
from tests.test_ai_interpretation import DOWN
from tests.test_vision_gemini import KEY, MODEL, Clock, Recorder, answer, call, config, provider

GROUNDED = {
    "summary": "The market is in a downtrend (F2).",
    "interpretations": [{"statement": "Last close is 61643.1.", "supporting_fact_ids": ["F1"],
                         "confidence": "low"}],
    "uncertainties": ["A single exchange and timeframe were analysed."],
}


def reply(document) -> Recorder:
    """A Gemini answer whose text is `document` (a JSON-able object or a raw string)."""
    text = document if isinstance(document, str) else json.dumps(document)
    return Recorder(body=answer(text))


def text_provider(handler, *, guard=None, **kwargs) -> GeminiTextProvider:
    return GeminiTextProvider(config(**kwargs), guard or VisionRequestGuard(),
                              transport=httpx.MockTransport(handler))


def complete(p: GeminiTextProvider) -> str:
    return p.complete_json(SYSTEM_PROMPT, build_user_message(DOWN), interpretation_json_schema())


def failure(call_it) -> InterpretationProviderError:
    with pytest.raises(InterpretationProviderError) as info:
        call_it()
    return info.value


# --- protocol and success ---------------------------------------------------------------

def test_satisfies_the_llm_provider_protocol():
    p = text_provider(reply(GROUNDED))
    assert p.name == "gemini" and p.model == MODEL
    params = list(inspect.signature(GeminiTextProvider.complete_json).parameters)
    assert params == ["self", "system", "user", "json_schema"]


def test_successful_answer_is_returned_unchanged_and_interpreted():
    raw = json.dumps(GROUNDED, indent=1)
    p = text_provider(reply(raw))
    assert complete(p) == raw  # no parsing, repair or re-serialisation here
    result = interpret(DOWN, text_provider(reply(GROUNDED)), max_attempts=1)
    assert result.provider == "gemini" and result.model == MODEL and result.attempts == 1
    assert result.interpretation.summary == GROUNDED["summary"]


def test_request_shape_and_key_placement():
    handler = reply(GROUNDED)
    complete(text_provider(handler))
    (request,) = handler.requests
    assert request.method == "POST" and request.url.scheme == "https"
    assert str(request.url) == f"{API_BASE}/models/{MODEL}:generateContent"
    assert request.headers["x-goog-api-key"] == KEY
    assert KEY not in str(request.url) and KEY.encode() not in request.content
    assert request.headers["content-type"] == "application/json"
    body = json.loads(request.content)
    assert body["systemInstruction"] == {"parts": [{"text": SYSTEM_PROMPT}]}
    assert body["contents"] == [{"role": "user", "parts": [{"text": build_user_message(DOWN)}]}]
    assert "inlineData" not in request.content.decode()
    generation = body["generationConfig"]
    assert generation["responseMimeType"] == "application/json"
    assert generation["responseJsonSchema"] == interpretation_json_schema()
    assert generation["temperature"] == 0 and generation["candidateCount"] == 1


def test_client_uses_the_secure_transport_settings(monkeypatch):
    seen = {}
    real = httpx.Client

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(gemini_module.httpx, "Client", spy)
    complete(text_provider(reply(GROUNDED), timeout=7.0))
    assert seen["verify"] is True and seen["follow_redirects"] is False
    assert seen["trust_env"] is False and seen["timeout"] == httpx.Timeout(7.0)


def test_redirect_is_not_followed():
    handler = Recorder(status=302, headers={"Location": "https://example.invalid/"}, body={})
    error = failure(lambda: complete(text_provider(handler)))
    assert error.code == "interpretation_upstream_unavailable" and len(handler.requests) == 1


def test_key_never_appears_in_logs_or_errors(caplog):
    caplog.set_level(logging.DEBUG)
    for handler in (Recorder(status=401, body={"error": {"message": KEY}}),
                    Recorder(status=500, raw=KEY.encode()),
                    Recorder(raises=httpx.ConnectError(KEY)),
                    reply(GROUNDED)):
        try:
            complete(text_provider(handler))
        except InterpretationProviderError as error:
            assert KEY not in str(error) and KEY not in repr(error.issues)
    assert KEY not in caplog.text


# --- shared guard -----------------------------------------------------------------------

def test_each_request_consumes_one_unit_of_the_injected_guard():
    guard = VisionRequestGuard()
    p = text_provider(reply(GROUNDED), guard=guard, cap=5)
    complete(p)
    complete(p)
    assert guard.used_today() == 2


def test_local_cap_stops_the_request_before_it_is_sent():
    guard = VisionRequestGuard()
    handler = reply(GROUNDED)
    p = text_provider(handler, guard=guard, cap=1)
    complete(p)
    error = failure(lambda: complete(p))
    assert error.code == "interpretation_request_limit_reached"
    assert 0 < error.retry_after <= 86_400
    assert len(handler.requests) == 1 and guard.used_today() == 1


def test_vision_and_text_share_the_daily_count():
    guard = VisionRequestGuard()
    call(provider(Recorder(), guard=guard, cap=2))
    complete(text_provider(reply(GROUNDED), guard=guard, cap=2))
    handler = reply(GROUNDED)
    assert failure(lambda: complete(text_provider(handler, guard=guard, cap=2))).code == (
        "interpretation_request_limit_reached")
    assert handler.requests == []


def test_vision_rate_limit_cooldown_blocks_text():
    mono = Clock(0.0)
    guard = VisionRequestGuard(monotonic=mono)
    with pytest.raises(Exception):  # noqa: B017 - vision's own 429 error
        call(provider(Recorder(status=429, headers={"Retry-After": "40"}, body={}), guard=guard))
    handler = reply(GROUNDED)
    error = failure(lambda: complete(text_provider(handler, guard=guard)))
    assert error.code == "interpretation_rate_limited" and error.retry_after == 40
    assert handler.requests == []


def test_text_failures_start_the_same_cooldowns_as_vision():
    mono = Clock(0.0)
    guard = VisionRequestGuard(monotonic=mono)
    assert failure(lambda: complete(text_provider(Recorder(status=503), guard=guard))).code == (
        "interpretation_upstream_unavailable")
    vision_http = Recorder()
    with pytest.raises(VisionCooldownError) as paused:  # vision sees its own error, unchanged
        call(provider(vision_http, guard=guard))
    assert paused.value.code == "vision_upstream_unavailable"
    assert paused.value.retry_after == TRANSIENT_COOLDOWN.total_seconds()
    assert vision_http.requests == []
    text_http = reply(GROUNDED)
    error = failure(lambda: complete(text_provider(text_http, guard=guard)))
    assert error.code == "interpretation_upstream_unavailable" and text_http.requests == []
    mono.now += TRANSIENT_COOLDOWN.total_seconds() + 1
    complete(text_provider(text_http, guard=guard))
    assert len(text_http.requests) == 1


def test_production_factory_uses_the_shared_guard():
    settings = SimpleNamespace(GEMINI_ENABLED=True, GEMINI_API_KEY=SecretStr(KEY),
                               GEMINI_MODEL=MODEL, GEMINI_TIMEOUT_SECONDS=5.0,
                               GEMINI_MAX_REQUESTS_PER_DAY=5)
    p = gemini_text_provider(settings)
    assert p._guard is shared_gemini_guard()  # the vision route's guard, not a new one
    own = VisionRequestGuard()
    assert gemini_text_provider(settings, guard=own)._guard is own


# --- configuration ----------------------------------------------------------------------

@pytest.mark.parametrize("override, setting", [
    ({"GEMINI_ENABLED": False}, "GEMINI_ENABLED"),
    ({"GEMINI_API_KEY": None}, "GEMINI_API_KEY"),
    ({"GEMINI_API_KEY": SecretStr("  ")}, "GEMINI_API_KEY"),
    ({"GEMINI_MODEL": ""}, "GEMINI_MODEL"),
    ({"GEMINI_MAX_REQUESTS_PER_DAY": 0}, "GEMINI_MAX_REQUESTS_PER_DAY"),
])
def test_disabled_or_missing_configuration(override, setting):
    values = dict(GEMINI_ENABLED=True, GEMINI_API_KEY=SecretStr(KEY), GEMINI_MODEL=MODEL,
                  GEMINI_TIMEOUT_SECONDS=5.0, GEMINI_MAX_REQUESTS_PER_DAY=5)
    values.update(override)
    with pytest.raises(InterpretationUnavailableError) as info:
        gemini_text_provider(SimpleNamespace(**values))
    assert info.value.code == "interpretation_provider_unavailable"
    assert setting in str(info.value) and "vision" not in str(info.value).lower()
    assert KEY not in str(info.value)


def test_invalid_model_name_is_unavailable():
    with pytest.raises(InterpretationUnavailableError):
        text_provider(reply(GROUNDED), model="bad model/../x")


def test_cap_zero_in_the_guard_sends_nothing():
    handler = reply(GROUNDED)
    assert failure(lambda: complete(text_provider(handler, cap=0))).code == (
        "interpretation_request_limit_reached")
    assert handler.requests == []


# --- upstream failures ------------------------------------------------------------------

DAILY_QUOTA = {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                      "violations": [{"quotaId": "RequestsPerDay"}]}]}}


@pytest.mark.parametrize("handler, code, retry_after", [
    (Recorder(status=400, body={}), "interpretation_request_rejected", None),
    (Recorder(status=400, body={"error": {"details": [
        {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}]}}),
     "interpretation_provider_auth_failed", None),
    (Recorder(status=401, body={}), "interpretation_provider_auth_failed", None),
    (Recorder(status=403, body={}), "interpretation_provider_auth_failed", None),
    (Recorder(status=404, body={}), "interpretation_model_not_found", None),
    (Recorder(status=429, headers={"Retry-After": "12"}, body={}), "interpretation_rate_limited",
     12),
    (Recorder(status=429, body=DAILY_QUOTA), "interpretation_quota_exhausted", None),
    (Recorder(status=500, body={}), "interpretation_upstream_unavailable", None),
    (Recorder(status=503, body={}), "interpretation_upstream_unavailable", None),
    (Recorder(raises=httpx.ReadTimeout("t")), "interpretation_timeout", None),
    (Recorder(raises=httpx.ConnectError("c")), "interpretation_upstream_unavailable", None),
])
def test_upstream_failures_are_mapped(handler, code, retry_after):
    guard = VisionRequestGuard()
    error = failure(lambda: complete(text_provider(handler, guard=guard)))
    assert error.code == code and error.retry_after == retry_after
    assert len(handler.requests) == 1 and guard.used_today() == 1  # one attempt, counted


def test_daily_quota_cooldown_keeps_its_code():
    guard = VisionRequestGuard(monotonic=Clock(0.0))
    failure(lambda: complete(text_provider(Recorder(status=429, body=DAILY_QUOTA), guard=guard)))
    error = failure(lambda: complete(text_provider(reply(GROUNDED), guard=guard)))
    assert error.code == "interpretation_quota_exhausted" and error.retry_after == 3600


def test_client_errors_do_not_pause_later_requests():
    guard = VisionRequestGuard()
    failure(lambda: complete(text_provider(Recorder(status=400, body={}), guard=guard)))
    complete(text_provider(reply(GROUNDED), guard=guard))


def test_vision_errors_keep_their_own_codes():
    # The vision path still raises the vision classes/codes (not the interpretation ones).
    from backend.vision.gemini import GeminiError

    with pytest.raises(GeminiError) as info:
        call(provider(Recorder(status=404, body={})))
    assert info.value.code == "vision_model_not_found"


# --- unusable answers -------------------------------------------------------------------

@pytest.mark.parametrize("handler, code", [
    (Recorder(body={"candidates": []}), "interpretation_output_invalid"),
    (Recorder(body={}), "interpretation_output_invalid"),
    (Recorder(body={"candidates": [{"finishReason": "STOP", "content": {"parts": []}}]}),
     "interpretation_output_invalid"),
    (Recorder(body=answer("   ")), "interpretation_output_invalid"),
    (Recorder(body={"promptFeedback": {"blockReason": "SAFETY"}}), "interpretation_output_blocked"),
    (Recorder(body=answer(json.dumps(GROUNDED), finish="SAFETY")), "interpretation_output_blocked"),
    (Recorder(body=answer(json.dumps(GROUNDED), finish="MAX_TOKENS")),
     "interpretation_output_invalid"),
    (Recorder(raw=b"not json at all"), "interpretation_output_invalid"),
    (Recorder(raw=b"[1, 2]"), "interpretation_output_invalid"),
    (Recorder(raw=b"x" * (MAX_RESPONSE_BYTES + 1)), "interpretation_output_invalid"),
])
def test_unusable_answers_are_rejected(handler, code):
    guard = VisionRequestGuard()
    error = failure(lambda: complete(text_provider(handler, guard=guard)))
    assert error.code == code and error.issues
    assert len(handler.requests) == 1 and guard.used_today() == 1


def test_thought_parts_are_not_part_of_the_answer():
    body = {"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"text": "let me think", "thought": True}, {"text": json.dumps(GROUNDED)}]}}]}
    assert json.loads(complete(text_provider(Recorder(body=body)))) == GROUNDED


@pytest.mark.parametrize("document, expected", [
    ("this is not JSON", "Schema error"),
    ({"summary": "Only a summary."}, "Schema error"),
    ({**GROUNDED, "price_target": 75000}, "Schema error"),
    ({**GROUNDED, "summary": "Resistance near 61900 caps the downtrend (F2)."}, "61900"),
    ({**GROUNDED, "summary": "The market is in an uptrend (F2)."}, "uptrend"),
])
def test_invalid_structured_answers_fail_validation_in_interpret(document, expected):
    # The provider returns the text; interpret() validates the schema and grounding.
    with pytest.raises(InterpretationError) as info:
        interpret(DOWN, text_provider(reply(document)), max_attempts=1)
    assert any(expected in issue for issue in info.value.issues), info.value.issues


# --- no retries -------------------------------------------------------------------------

@pytest.mark.parametrize("handler", [
    Recorder(status=503), Recorder(status=429, body={}), Recorder(status=500, body={}),
    Recorder(raises=httpx.ConnectError("c")), Recorder(raises=httpx.ReadTimeout("t")),
    Recorder(body={"candidates": []}),
])
def test_exactly_one_request_per_call(handler):
    with pytest.raises(InterpretationProviderError):
        complete(text_provider(handler))
    assert len(handler.requests) == 1


def test_one_request_per_interpret_attempt():
    handler = reply(GROUNDED)
    guard = VisionRequestGuard()
    interpret(DOWN, text_provider(handler, guard=guard), max_attempts=1)
    assert len(handler.requests) == 1 and guard.used_today() == 1
