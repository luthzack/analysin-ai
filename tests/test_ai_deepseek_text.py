"""DeepSeek text provider (optional) and provider selection.

Offline only: every exchange goes through httpx.MockTransport and the key is a dummy
value. No test sends a real DeepSeek or Gemini request; fresh guards are injected.
"""

import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from backend.ai import deepseek_text as ds
from backend.ai.deepseek_text import (
    DEFAULT_MODEL,
    MAX_RESPONSE_BYTES,
    OFFICIAL_BASE_URL,
    DeepSeekRequestGuard,
    DeepSeekTextProvider,
    deepseek_config,
    deepseek_text_provider,
)
from backend.ai.gemini_text import (
    GeminiTextProvider,
    InterpretationProviderError,
    InterpretationUnavailableError,
)
from backend.ai.multi_interpreter import (
    SYSTEM_PROMPT,
    MultiInterpretationCache,
    interpret_multi,
    run_multi_interpretation,
)
from backend.ai.multi_evidence import build_multi_pack
from backend.ai.providers import interpretation_provider
from backend.ai.schema_multi import multi_interpretation_json_schema
from backend.core.config import Settings
from test_multi_interpretation import NOW, answer, collected, job_result

KEY = "dummy-deepseek-key-0123456789abcdef"


def settings(**overrides) -> SimpleNamespace:
    values = dict(AI_INTERPRETATION_PROVIDER="deepseek", DEEPSEEK_ENABLED=True,
                  DEEPSEEK_API_KEY=SecretStr(KEY), DEEPSEEK_MODEL=DEFAULT_MODEL,
                  DEEPSEEK_BASE_URL=OFFICIAL_BASE_URL, DEEPSEEK_TIMEOUT_SECONDS=30.0,
                  DEEPSEEK_MAX_OUTPUT_TOKENS=8192, DEEPSEEK_MAX_REQUESTS_PER_DAY=5,
                  GEMINI_ENABLED=False, GEMINI_API_KEY=None, GEMINI_MODEL="",
                  GEMINI_TIMEOUT_SECONDS=30.0, GEMINI_MAX_REQUESTS_PER_DAY=0)
    values.update(overrides)
    return SimpleNamespace(**values)


class Recorder:
    """A MockTransport handler: records requests, answers with a fixed response."""

    def __init__(self, status=200, body=None, headers=None, exc=None):
        self.status, self.body, self.headers, self.exc = status, body, headers or {}, exc
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.exc is not None:
            raise self.exc
        body = self.body if isinstance(self.body, bytes) else json.dumps(self.body or {}).encode()
        return httpx.Response(self.status, content=body, headers=self.headers)


def completion(content, finish_reason="stop") -> dict:
    return {"id": "x", "object": "chat.completion", "model": DEFAULT_MODEL,
            "choices": [{"index": 0, "finish_reason": finish_reason,
                         "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


def provider(handler, *, guard=None, **overrides) -> DeepSeekTextProvider:
    return deepseek_text_provider(settings(**overrides), guard=guard or DeepSeekRequestGuard(),
                                  transport=httpx.MockTransport(handler))


@pytest.fixture
def pack():
    return build_multi_pack(job_result(), collected())


def run(pack, p):
    return run_multi_interpretation(pack, analysis_job_id="job-1", settings=None,
                                    now=lambda: NOW, provider_factory=lambda s: p,
                                    cache=MultiInterpretationCache())


# ------------------------------------------------------------------ success and request shape

def test_structured_response_passes_schema_and_grounding(pack):
    rec = Recorder(body=completion(json.dumps(answer(pack))))
    outcome = run(pack, provider(rec))
    assert outcome.status == "available" and outcome.code is None
    assert (outcome.provider, outcome.model) == ("deepseek", DEFAULT_MODEL)
    assert outcome.result["provenance"]["provider"] == "deepseek"
    assert len(rec.requests) == 1


def test_request_is_one_bounded_json_mode_call_to_the_official_endpoint(pack):
    rec = Recorder(body=completion(json.dumps(answer(pack))))
    interpret_multi(pack, provider(rec, DEEPSEEK_MAX_OUTPUT_TOKENS=2048))
    (request,) = rec.requests
    assert str(request.url) == "https://api.deepseek.com/chat/completions"
    assert request.method == "POST"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(request.content)
    assert body["model"] == "deepseek-flash"
    assert body["response_format"] == {"type": "json_object"}
    assert body["thinking"] == {"type": "disabled"}
    assert body["temperature"] == 0 and body["max_tokens"] == 2048 and body["stream"] is False
    system, user = body["messages"]
    assert system["role"] == "system" and system["content"].startswith(SYSTEM_PROMPT)
    assert "json" in system["content"].lower()
    schema = json.dumps(multi_interpretation_json_schema(), sort_keys=True, separators=(",", ":"))
    assert schema in system["content"]
    assert user["role"] == "user" and "<evidence_pack>" in user["content"]
    assert KEY not in request.content.decode()


def test_client_never_follows_redirects_or_uses_env_proxies(monkeypatch):
    seen = {}
    real = httpx.Client

    def spy(**kwargs):
        seen.update(kwargs)
        return real(**kwargs)
    monkeypatch.setattr(ds.httpx, "Client", spy)
    p = provider(Recorder(body=completion('{"a": 1}')))
    p.complete_json("sys json", "user", {})
    assert seen["follow_redirects"] is False and seen["trust_env"] is False
    assert seen["verify"] is True


def test_redirect_is_not_followed():
    rec = Recorder(status=307, headers={"location": "https://evil.example/steal"})
    with pytest.raises(InterpretationProviderError) as err:
        provider(rec).complete_json("s", "u", {})
    assert err.value.code == "interpretation_upstream_unavailable"
    assert len(rec.requests) == 1


# ------------------------------------------------------------------ output problems

@pytest.mark.parametrize("content,finish,code,issue", [
    ("", "stop", "interpretation_output_invalid", "content: empty"),
    ("    \n ", "stop", "interpretation_output_invalid", "content: empty"),  # JSON-mode blank
    (None, "stop", "interpretation_output_invalid", "content: empty"),
    ("{not json", "stop", "interpretation_output_invalid", "content: not JSON"),
    ("[1, 2]", "stop", "interpretation_output_invalid", "content: not an object"),
    ('{"summary": "cut', "length", "interpretation_output_invalid", "finish_reason: length"),
    ('{"a": 1}', "content_filter", "interpretation_output_blocked",
     "finish_reason: content_filter"),
    ('{"a": 1}', "tool_calls", "interpretation_output_invalid", "finish_reason: unexpected"),
])
def test_unusable_answers_are_invalid(content, finish, code, issue):
    with pytest.raises(InterpretationProviderError) as err:
        provider(Recorder(body=completion(content, finish))).complete_json("s", "u", {})
    assert err.value.code == code and issue in err.value.issues


@pytest.mark.parametrize("body", [b"not json", b"[]", json.dumps({"choices": []}).encode()])
def test_malformed_envelope_is_invalid(body):
    with pytest.raises(InterpretationProviderError) as err:
        provider(Recorder(body=body)).complete_json("s", "u", {})
    assert err.value.code == "interpretation_output_invalid"


def test_oversized_response_is_refused():
    big = b'{"x":"' + b"a" * (MAX_RESPONSE_BYTES + 10) + b'"}'
    with pytest.raises(InterpretationProviderError) as err:
        provider(Recorder(body=big)).complete_json("s", "u", {})
    assert err.value.code == "interpretation_output_invalid"


@pytest.mark.parametrize("reason", ["insufficient_system_resource", "aborted"])
def test_interrupted_answer_is_upstream_unavailable(reason):
    with pytest.raises(InterpretationProviderError) as err:
        provider(Recorder(body=completion('{"a": 1}', reason))).complete_json("s", "u", {})
    assert err.value.code == "interpretation_upstream_unavailable"


def test_malformed_json_becomes_a_safe_failed_outcome(pack):
    outcome = run(pack, provider(Recorder(body=completion("{broken"))))
    assert (outcome.status, outcome.code, outcome.result) == (
        "failed", "interpretation_output_invalid", None)


def test_grounding_rejection_is_not_weakened(pack):
    bad = answer(pack, confidence="high")  # above the pack's allowed confidence
    outcome = run(pack, provider(Recorder(body=completion(json.dumps(bad)))))
    assert (outcome.status, outcome.code, outcome.result) == (
        "failed", "interpretation_output_rejected", None)
    assert outcome.issues >= 1 and outcome.diagnostics


def test_schema_violation_is_rejected(pack):
    outcome = run(pack, provider(Recorder(body=completion('{"summary": "only this"}'))))
    assert (outcome.status, outcome.code) == ("failed", "interpretation_output_rejected")


# ------------------------------------------------------------------ HTTP and transport errors

@pytest.mark.parametrize("status,code", [
    (401, "interpretation_provider_auth_failed"),
    (403, "interpretation_provider_auth_failed"),
    (402, "interpretation_quota_exhausted"),
    (429, "interpretation_rate_limited"),
    (404, "interpretation_model_not_found"),
    (400, "interpretation_request_rejected"),
    (422, "interpretation_request_rejected"),
    (500, "interpretation_upstream_unavailable"),
    (502, "interpretation_upstream_unavailable"),
    (503, "interpretation_upstream_unavailable"),
])
def test_status_codes_map_to_safe_codes(status, code, pack):
    echo = {"error": {"message": f"bad key {KEY}", "type": "x"}}
    rec = Recorder(status=status, body=echo)
    with pytest.raises(InterpretationProviderError) as err:
        provider(rec).complete_json("s", "u", {})
    assert err.value.code == code and f"HTTP {status}" in str(err.value)
    assert KEY not in str(err.value) and len(rec.requests) == 1
    outcome = run(pack, provider(Recorder(status=status, body=echo)))
    assert (outcome.status, outcome.code) == ("failed", code)
    assert KEY not in (outcome.message or "")


def test_rate_limit_keeps_retry_after():
    rec = Recorder(status=429, headers={"retry-after": "12"})
    with pytest.raises(InterpretationProviderError) as err:
        provider(rec).complete_json("s", "u", {})
    assert err.value.retry_after == 12.0


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow")])
def test_timeout(exc):
    with pytest.raises(InterpretationProviderError) as err:
        provider(Recorder(exc=exc)).complete_json("s", "u", {})
    assert err.value.code == "interpretation_timeout"


def test_deadline_over_the_whole_response():
    ticks = iter([0.0] + [999.0] * 10)
    p = DeepSeekTextProvider(deepseek_config(settings()), DeepSeekRequestGuard(),
                             transport=httpx.MockTransport(Recorder(body=completion('{"a":1}'))),
                             monotonic=lambda: next(ticks))
    with pytest.raises(InterpretationProviderError) as err:
        p.complete_json("s", "u", {})
    assert err.value.code == "interpretation_timeout"


def test_network_failure_is_upstream_unavailable():
    with pytest.raises(InterpretationProviderError) as err:
        provider(Recorder(exc=httpx.ConnectError(f"refused {KEY}"))).complete_json("s", "u", {})
    assert err.value.code == "interpretation_upstream_unavailable"
    assert KEY not in str(err.value) and err.value.__cause__ is None


def test_no_retry_on_any_failure():
    for status in (429, 500, 503):
        rec = Recorder(status=status)
        with pytest.raises(InterpretationProviderError):
            provider(rec).complete_json("s", "u", {})
        assert len(rec.requests) == 1


# ------------------------------------------------------------------ configuration

@pytest.mark.parametrize("overrides,setting", [
    ({"DEEPSEEK_ENABLED": False}, "DEEPSEEK_ENABLED"),
    ({"DEEPSEEK_ENABLED": "true"}, "DEEPSEEK_ENABLED"),
    ({"DEEPSEEK_API_KEY": None}, "DEEPSEEK_API_KEY"),
    ({"DEEPSEEK_API_KEY": SecretStr("  ")}, "DEEPSEEK_API_KEY"),
    ({"DEEPSEEK_MODEL": ""}, "DEEPSEEK_MODEL"),
    ({"DEEPSEEK_MODEL": "a/../b"}, "DEEPSEEK_MODEL"),
    ({"DEEPSEEK_BASE_URL": "https://evil.example"}, "DEEPSEEK_BASE_URL"),
    ({"DEEPSEEK_BASE_URL": "http://api.deepseek.com"}, "DEEPSEEK_BASE_URL"),
    ({"DEEPSEEK_BASE_URL": "https://api.deepseek.com/anthropic"}, "DEEPSEEK_BASE_URL"),
    ({"DEEPSEEK_TIMEOUT_SECONDS": 0}, "DEEPSEEK_TIMEOUT_SECONDS"),
    ({"DEEPSEEK_MAX_OUTPUT_TOKENS": 100_000}, "DEEPSEEK_MAX_OUTPUT_TOKENS"),
    ({"DEEPSEEK_MAX_REQUESTS_PER_DAY": 0}, "DEEPSEEK_MAX_REQUESTS_PER_DAY"),
])
def test_unconfigured_is_unavailable_and_sends_nothing(overrides, setting, pack):
    with pytest.raises(InterpretationUnavailableError) as err:
        deepseek_text_provider(settings(**overrides))
    assert setting in str(err.value) and KEY not in str(err.value)
    outcome = run_multi_interpretation(pack, analysis_job_id="j", settings=settings(**overrides),
                                       now=lambda: NOW, cache=MultiInterpretationCache())
    assert (outcome.status, outcome.code) == ("unavailable", "interpretation_provider_unavailable")


def test_base_url_whitespace_and_trailing_slash_are_tolerated():
    for base in ("https://api.deepseek.com   ", "https://api.deepseek.com/"):
        assert deepseek_config(settings(DEEPSEEK_BASE_URL=base)).model == DEFAULT_MODEL


def test_settings_defaults_are_safe(monkeypatch):
    for name in ("AI_INTERPRETATION_PROVIDER", "DEEPSEEK_ENABLED", "DEEPSEEK_API_KEY",
                 "DEEPSEEK_MODEL", "DEEPSEEK_BASE_URL", "DEEPSEEK_TIMEOUT_SECONDS",
                 "DEEPSEEK_MAX_OUTPUT_TOKENS", "DEEPSEEK_MAX_REQUESTS_PER_DAY"):
        monkeypatch.delenv(name, raising=False)
    s = Settings(_env_file=None)
    assert s.AI_INTERPRETATION_PROVIDER == "gemini" and s.DEEPSEEK_ENABLED is False
    assert s.DEEPSEEK_API_KEY is None and s.DEEPSEEK_MODEL == "deepseek-flash"
    assert s.DEEPSEEK_BASE_URL == "https://api.deepseek.com"
    assert 0 < s.DEEPSEEK_TIMEOUT_SECONDS <= 120 and s.DEEPSEEK_MAX_OUTPUT_TOKENS <= 8192
    assert s.DEEPSEEK_MAX_REQUESTS_PER_DAY == 2


def test_daily_cap_is_counted_before_sending_and_includes_failures():
    guard = DeepSeekRequestGuard(wall_clock=lambda: NOW.timestamp())
    rec = Recorder(status=500)
    p = provider(rec, guard=guard, DEEPSEEK_MAX_REQUESTS_PER_DAY=2)
    for _ in range(2):
        with pytest.raises(InterpretationProviderError):
            p.complete_json("s", "u", {})
    with pytest.raises(InterpretationProviderError) as err:
        p.complete_json("s", "u", {})
    assert err.value.code == "interpretation_request_limit_reached" and err.value.retry_after
    assert len(rec.requests) == 2 and guard.used_today() == 2


def test_daily_cap_resets_on_a_new_utc_day():
    now = [NOW.timestamp()]
    guard = DeepSeekRequestGuard(wall_clock=lambda: now[0])
    guard.admit(1)
    with pytest.raises(InterpretationProviderError):
        guard.admit(1)
    now[0] += 86_400
    guard.admit(1)


# ------------------------------------------------------------------ secrecy

def test_key_never_in_repr_logs_errors_or_outcomes(caplog, pack):
    caplog.set_level(logging.DEBUG)
    config = deepseek_config(settings())
    assert KEY not in repr(config) and KEY not in str(config)
    for rec in (Recorder(status=401, body={"error": {"message": KEY}}),
                Recorder(exc=httpx.ConnectError(KEY)), Recorder(exc=httpx.ReadTimeout(KEY)),
                Recorder(body=completion(KEY))):
        outcome = run(pack, provider(rec))
        assert outcome.status == "failed"
        assert KEY not in repr(outcome) and KEY not in (outcome.message or "")
    assert KEY not in caplog.text
    assert "Bearer" not in caplog.text and "authorization" not in caplog.text.lower()


def test_error_response_body_is_never_read_into_messages():
    rec = Recorder(status=400, body={"error": {"message": "secret-body-text"}})
    with pytest.raises(InterpretationProviderError) as err:
        provider(rec).complete_json("s", "u", {})
    assert "secret-body-text" not in str(err.value) and not err.value.issues


# ------------------------------------------------------------------ selection, no fallback

def test_default_provider_is_gemini(monkeypatch):
    built = []
    monkeypatch.setattr("backend.ai.providers.gemini_text_provider",
                        lambda s: built.append("gemini") or "G")
    monkeypatch.setattr("backend.ai.providers.deepseek_text_provider",
                        lambda s: built.append("deepseek") or "D")
    assert interpretation_provider(SimpleNamespace()) == "G"
    assert interpretation_provider(settings(AI_INTERPRETATION_PROVIDER="gemini")) == "G"
    assert built == ["gemini", "gemini"]


def test_gemini_selection_ignores_deepseek_settings():
    s = settings(AI_INTERPRETATION_PROVIDER="gemini", GEMINI_ENABLED=True,
                 GEMINI_API_KEY=SecretStr("dummy-gemini"), GEMINI_MODEL="gemini-test",
                 GEMINI_MAX_REQUESTS_PER_DAY=1)
    assert isinstance(interpretation_provider(s), GeminiTextProvider)


def test_deepseek_selection_builds_deepseek():
    assert isinstance(interpretation_provider(settings()), DeepSeekTextProvider)


def test_no_fallback_to_gemini_when_deepseek_is_disabled(monkeypatch, pack):
    def gemini(_):
        raise AssertionError("Gemini must not be tried")
    monkeypatch.setattr("backend.ai.providers.gemini_text_provider", gemini)
    s = settings(DEEPSEEK_ENABLED=False, GEMINI_ENABLED=True)
    with pytest.raises(InterpretationUnavailableError):
        interpretation_provider(s)
    outcome = run_multi_interpretation(pack, analysis_job_id="j", settings=s, now=lambda: NOW,
                                       cache=MultiInterpretationCache())
    assert outcome.status == "unavailable"


def test_no_fallback_to_gemini_when_deepseek_fails(monkeypatch, pack):
    gemini_calls = []
    monkeypatch.setattr("backend.ai.providers.gemini_text_provider",
                        lambda s: gemini_calls.append(1))
    rec = Recorder(status=503)
    monkeypatch.setattr("backend.ai.providers.deepseek_text_provider",
                        lambda s: provider(rec))
    outcome = run_multi_interpretation(pack, analysis_job_id="j", settings=settings(),
                                       now=lambda: NOW, cache=MultiInterpretationCache())
    assert (outcome.status, outcome.code) == ("failed", "interpretation_upstream_unavailable")
    assert gemini_calls == [] and len(rec.requests) == 1


def test_no_fallback_to_deepseek_when_gemini_is_unavailable(monkeypatch, pack):
    monkeypatch.setattr("backend.ai.providers.deepseek_text_provider",
                        lambda s: (_ for _ in ()).throw(AssertionError("DeepSeek tried")))
    s = settings(AI_INTERPRETATION_PROVIDER="gemini")  # Gemini disabled in these settings
    outcome = run_multi_interpretation(pack, analysis_job_id="j", settings=s, now=lambda: NOW,
                                       cache=MultiInterpretationCache())
    assert (outcome.status, outcome.code) == ("unavailable", "interpretation_provider_unavailable")


def test_unknown_provider_is_unavailable():
    with pytest.raises(InterpretationUnavailableError):
        interpretation_provider(settings(AI_INTERPRETATION_PROVIDER="openai"))


def test_deepseek_is_not_on_the_paid_denylist_but_others_still_are():
    from backend.vision.provider import PAID_PROVIDER_NAMES
    assert "deepseek" not in PAID_PROVIDER_NAMES and "openai" in PAID_PROVIDER_NAMES


def test_cache_keys_providers_apart(pack):
    """A DeepSeek answer is never served for Gemini (provider is part of the cache key)."""
    cache = MultiInterpretationCache()
    rec = Recorder(body=completion(json.dumps(answer(pack))))
    p = provider(rec)
    first = run_multi_interpretation(pack, analysis_job_id="j", settings=None, now=lambda: NOW,
                                     provider_factory=lambda s: p, cache=cache)

    class OtherGemini:
        name, model = "gemini", "gemini-test"
        calls = 0

        def complete_json(self, *a):
            OtherGemini.calls += 1
            return json.dumps(answer(pack))
    second = run_multi_interpretation(pack, analysis_job_id="j", settings=None, now=lambda: NOW,
                                      provider_factory=lambda s: OtherGemini(), cache=cache)
    assert first.provider == "deepseek" and second.provider == "gemini"
    assert OtherGemini.calls == 1 and len(rec.requests) == 1
