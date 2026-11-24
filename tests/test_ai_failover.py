"""MA-18: automatic Gemini <-> DeepSeek failover for the multi-source interpretation.

Offline: fake providers, or the real adapters over httpx.MockTransport with dummy keys and
fresh guards. Nothing is sent to Gemini or DeepSeek; the process-wide guards are never
spent (the real factories are only used where building fails or nothing is requested).
"""

import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from backend.ai import deepseek_text as ds
from backend.ai.deepseek_text import DeepSeekRequestGuard, DeepSeekTextProvider, deepseek_config
from backend.ai.gemini_text import (
    GeminiTextProvider,
    InterpretationProviderError,
    InterpretationUnavailableError,
)
from backend.ai.multi_interpreter import (
    PROMPT_VERSION,
    MultiInterpretationCache,
    multi_evidence_sha256,
    run_multi_interpretation,
)
from backend.ai.providers import FAILOVER_CODES, failover_provider, interpretation_provider
from backend.core.config import MAX_GEMINI_TIMEOUT_SECONDS, Settings
from backend.vision.gemini import API_BASE
from backend.vision.limits import VisionRequestGuard
from backend.workflows import ai_interpretation as ai_ops
from backend.workflows.store import WorkflowRunStore
from backend.workflows.ai_record import (
    LEASE_SECONDS,
    InterpretationRecord,
    ProviderRouting,
)

from test_multi_interpretation import NOW, answer, collected, job_result
from test_multi_interpretation import pack  # noqa: F401  (fixture)
from test_vision_gemini import answer as gemini_answer
from test_vision_gemini import config as gemini_config_for_tests
from test_workflow_ai import interpreting, report, trigger, final_report, use
from test_workflow_intelligence import DeferredRunner, InlineRunner
from test_workflow_runs_api import harness  # noqa: F401  (fixture)

DS_KEY = "dummy-deepseek-key-0123456789abcdef"
GM_KEY = "dummy-gemini-key-0123456789"


def settings(**overrides) -> SimpleNamespace:
    values = dict(AI_INTERPRETATION_PROVIDER="gemini", AI_INTERPRETATION_FAILOVER_ENABLED=True,
                  GEMINI_ENABLED=True, GEMINI_API_KEY=SecretStr(GM_KEY),
                  GEMINI_MODEL="gemini-test", GEMINI_TIMEOUT_SECONDS=30.0,
                  GEMINI_MAX_REQUESTS_PER_DAY=2,
                  DEEPSEEK_ENABLED=True, DEEPSEEK_API_KEY=SecretStr(DS_KEY),
                  DEEPSEEK_MODEL="deepseek-flash", DEEPSEEK_BASE_URL=ds.OFFICIAL_BASE_URL,
                  DEEPSEEK_TIMEOUT_SECONDS=60.0, DEEPSEEK_MAX_OUTPUT_TOKENS=8192,
                  DEEPSEEK_MAX_REQUESTS_PER_DAY=2)
    values.update(overrides)
    return SimpleNamespace(**values)


class Fake:
    """A provider replaying one reply (answer dict / raw text / exception)."""

    def __init__(self, name, reply, model=None):
        self.name, self.model = name, model or f"{name}-test"
        self.reply, self.calls = reply, 0
        self.systems: list[str] = []
        self.users: list[str] = []

    def complete_json(self, system, user, schema):
        self.calls += 1
        self.systems.append(system)
        self.users.append(user)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply if isinstance(self.reply, str) else json.dumps(self.reply)


def err(code, **kw):
    return InterpretationProviderError(code, f"{code} (secret AIza-XYZ in provider text)", **kw)


def run(pack, primary, secondary=None, *, s=None, cache=None, secondary_error=None):  # noqa: F811
    built = []

    def failover(settings_, primary_name):
        built.append(primary_name)
        if secondary_error is not None:
            raise secondary_error
        return secondary
    outcome = run_multi_interpretation(
        pack, analysis_job_id="job-1", settings=s or settings(), now=lambda: NOW,
        provider_factory=lambda _: primary, cache=cache or MultiInterpretationCache(),
        failover_factory=failover)
    return outcome, built


def calls(*providers) -> int:
    return sum(p.calls for p in providers if p is not None)


# --- the triggering matrix --------------------------------------------------------------------

def test_primary_success_never_asks_or_builds_the_secondary(pack):  # noqa: F811
    gemini, deepseek = Fake("gemini", answer(pack)), Fake("deepseek", answer(pack))
    outcome, built = run(pack, gemini, deepseek)
    assert outcome.status == "available" and outcome.provider == "gemini"
    assert (gemini.calls, deepseek.calls, built) == (1, 0, [])
    assert outcome.routing == {
        "primary_provider": "gemini", "final_provider": "gemini", "fallback_reason": None,
        "fallback_skipped": None, "requests_sent": 1,
        "attempts": [{"provider": "gemini", "model": "gemini-test", "outcome": "available",
                      "code": None, "request_sent": True, "cached": False}]}


@pytest.mark.parametrize("primary_name, secondary_name", [("gemini", "deepseek"),
                                                          ("deepseek", "gemini")])
@pytest.mark.parametrize("code", ["interpretation_rate_limited", "interpretation_timeout",
                                  "interpretation_upstream_unavailable",
                                  "interpretation_quota_exhausted",
                                  "interpretation_request_limit_reached"])
def test_availability_failure_fails_over_once(pack, primary_name, secondary_name, code):  # noqa: F811
    primary = Fake(primary_name, err(code))
    secondary = Fake(secondary_name, answer(pack))
    outcome, built = run(pack, primary, secondary,
                         s=settings(AI_INTERPRETATION_PROVIDER=primary_name))
    assert built == [primary_name]
    assert (primary.calls, secondary.calls) == (1, 1)
    assert outcome.status == "available" and outcome.provider == secondary_name
    assert outcome.result["provenance"]["provider"] == secondary_name
    assert outcome.result["provenance"]["prompt_version"] == PROMPT_VERSION
    r = outcome.routing
    assert (r["primary_provider"], r["final_provider"], r["fallback_reason"],
            r["fallback_skipped"], r["requests_sent"]) == (
        primary_name, secondary_name, code, None, 2)
    assert [a["provider"] for a in r["attempts"]] == [primary_name, secondary_name]
    assert "AIza" not in json.dumps(r)


def test_failover_codes_are_exactly_the_availability_codes():
    assert FAILOVER_CODES == {
        "interpretation_rate_limited", "interpretation_quota_exhausted",
        "interpretation_request_limit_reached", "interpretation_timeout",
        "interpretation_upstream_unavailable"}


@pytest.mark.parametrize("code", ["interpretation_provider_auth_failed",
                                  "interpretation_model_not_found",
                                  "interpretation_request_rejected",
                                  "interpretation_output_blocked",
                                  "interpretation_output_invalid"])
def test_non_availability_failures_do_not_fail_over(pack, code):  # noqa: F811
    primary, secondary = Fake("gemini", err(code)), Fake("deepseek", answer(pack))
    outcome, built = run(pack, primary, secondary)
    assert (outcome.status, outcome.code, outcome.provider) == ("failed", code, "gemini")
    assert (secondary.calls, built) == (0, [])
    assert outcome.routing["fallback_skipped"] == "not_eligible"
    assert outcome.routing["requests_sent"] == 1


def test_schema_rejection_does_not_fail_over(pack):  # noqa: F811
    bad = answer(pack)
    bad["project_assessment"]["summary"] = "x" * 701
    primary, secondary = Fake("gemini", bad), Fake("deepseek", answer(pack))
    outcome, built = run(pack, primary, secondary)
    assert (outcome.status, outcome.code) == ("failed", "interpretation_output_rejected")
    assert outcome.diagnostics[0]["schema_error"] == "string_too_long"
    assert (secondary.calls, built) == (0, [])


def test_grounding_rejection_does_not_fail_over(pack):  # noqa: F811
    bad = answer(pack)
    bad["technical_assessment"]["summary"] = "The price will certainly rise (F1)."
    primary, secondary = Fake("gemini", bad), Fake("deepseek", answer(pack))
    outcome, built = run(pack, primary, secondary)
    assert (outcome.status, outcome.code) == ("failed", "interpretation_output_rejected")
    assert outcome.issues >= 1 and (secondary.calls, built) == (0, [])
    assert all(d["code"] != "schema_invalid" for d in outcome.diagnostics)  # grounding


def test_unexpected_error_does_not_fail_over(pack):  # noqa: F811
    primary, secondary = Fake("gemini", RuntimeError("bug")), Fake("deepseek", answer(pack))
    outcome, built = run(pack, primary, secondary)
    assert (outcome.code, secondary.calls, built) == ("interpretation_error", 0, [])


def test_unconfigured_primary_does_not_fail_over(pack):  # noqa: F811
    secondary = Fake("deepseek", answer(pack))

    def primary_factory(_):
        raise InterpretationUnavailableError("Gemini is not enabled (GEMINI_ENABLED)")
    outcome = run_multi_interpretation(
        pack, analysis_job_id="job-1", settings=settings(), now=lambda: NOW,
        provider_factory=primary_factory, cache=MultiInterpretationCache(),
        failover_factory=lambda s, n: secondary)
    assert (outcome.status, outcome.code, outcome.routing) == (
        "unavailable", "interpretation_provider_unavailable", None)
    assert secondary.calls == 0


# --- both fail, secondary not usable ----------------------------------------------------------

def test_both_providers_unavailable_is_an_honest_failure(pack):  # noqa: F811
    primary = Fake("gemini", err("interpretation_timeout"))
    secondary = Fake("deepseek", err("interpretation_rate_limited"))
    outcome, _ = run(pack, primary, secondary)
    assert (outcome.status, outcome.code, outcome.provider) == (
        "failed", "interpretation_rate_limited", "deepseek")
    assert outcome.result is None and calls(primary, secondary) == 2
    r = outcome.routing
    assert (r["final_provider"], r["fallback_reason"], r["requests_sent"]) == (
        None, "interpretation_timeout", 2)


def test_secondary_rejection_after_failover_is_reported_from_the_secondary(pack):  # noqa: F811
    bad = answer(pack)
    bad["project_assessment"]["summary"] = "x" * 701
    primary, secondary = Fake("gemini", err("interpretation_timeout")), Fake("deepseek", bad)
    outcome, _ = run(pack, primary, secondary)
    assert (outcome.code, outcome.provider) == ("interpretation_output_rejected", "deepseek")
    assert outcome.diagnostics and calls(primary, secondary) == 2


def test_failover_disabled_never_builds_the_secondary(pack):  # noqa: F811
    primary, secondary = Fake("gemini", err("interpretation_timeout")), Fake("deepseek", "{}")
    outcome, built = run(pack, primary, secondary,
                         s=settings(AI_INTERPRETATION_FAILOVER_ENABLED=False))
    assert (outcome.code, outcome.routing, built, secondary.calls) == (
        "interpretation_timeout", None, [], 0)


def test_failover_flag_must_be_exactly_true(pack):  # noqa: F811
    primary, secondary = Fake("gemini", err("interpretation_timeout")), Fake("deepseek", "{}")
    _, built = run(pack, primary, secondary, s=settings(AI_INTERPRETATION_FAILOVER_ENABLED="yes"))
    assert built == [] and secondary.calls == 0


@pytest.mark.parametrize("override", [{"DEEPSEEK_ENABLED": False}, {"DEEPSEEK_API_KEY": None},
                                      {"DEEPSEEK_API_KEY": SecretStr("  ")},
                                      {"DEEPSEEK_BASE_URL": "https://proxy.example"},
                                      {"DEEPSEEK_MAX_REQUESTS_PER_DAY": 0}])
def test_disabled_or_misconfigured_secondary_sends_nothing(pack, override):  # noqa: F811
    """The real factory: building the alternate fails before any request exists."""
    primary = Fake("gemini", err("interpretation_rate_limited"))
    outcome = run_multi_interpretation(
        pack, analysis_job_id="job-1", settings=settings(**override), now=lambda: NOW,
        provider_factory=lambda _: primary, cache=MultiInterpretationCache())
    assert (outcome.status, outcome.code, outcome.provider) == (
        "failed", "interpretation_rate_limited", "gemini")
    assert outcome.routing["fallback_skipped"] == "secondary_unavailable"
    assert outcome.routing["requests_sent"] == 1 and len(outcome.routing["attempts"]) == 1


@pytest.mark.parametrize("override", [{"GEMINI_ENABLED": False}, {"GEMINI_API_KEY": None},
                                      {"GEMINI_MODEL": ""}, {"GEMINI_MAX_REQUESTS_PER_DAY": 0}])
def test_disabled_or_misconfigured_gemini_secondary_sends_nothing(pack, override):  # noqa: F811
    primary = Fake("deepseek", err("interpretation_timeout"))
    outcome = run_multi_interpretation(
        pack, analysis_job_id="job-1",
        settings=settings(AI_INTERPRETATION_PROVIDER="deepseek", **override), now=lambda: NOW,
        provider_factory=lambda _: primary, cache=MultiInterpretationCache())
    assert outcome.routing["fallback_skipped"] == "secondary_unavailable"


def test_same_provider_is_never_asked_twice(pack):  # noqa: F811
    primary = Fake("gemini", err("interpretation_timeout"))
    twin = Fake("gemini", answer(pack))
    outcome, _ = run(pack, primary, twin)
    assert (twin.calls, outcome.routing["fallback_skipped"]) == (0, "same_provider")


def test_no_alternate_provider(pack):  # noqa: F811
    outcome, _ = run(pack, Fake("gemini", err("interpretation_timeout")), None)
    assert outcome.routing["fallback_skipped"] == "no_alternate"


def test_paid_secondary_is_refused(pack):  # noqa: F811
    paid = Fake("openai", answer(pack))
    outcome, _ = run(pack, Fake("gemini", err("interpretation_timeout")), paid)
    assert (paid.calls, outcome.routing["fallback_skipped"]) == (0, "secondary_paid_refused")


# --- real adapters over MockTransport: guards are respected, one HTTP request each ------------

class Http:
    def __init__(self, status=200, body=None, exc=None):
        self.status, self.body, self.exc, self.requests = status, body, exc, []

    def __call__(self, request):
        self.requests.append(request)
        if self.exc is not None:
            raise self.exc
        return httpx.Response(self.status, json=self.body if self.body is not None else {})


def ds_completion(document) -> dict:
    return {"choices": [{"finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(document)}}]}


def real_gemini(handler, guard=None, cap=2):
    return GeminiTextProvider(gemini_config_for_tests(cap=cap), guard or VisionRequestGuard(),
                              transport=httpx.MockTransport(handler), api_base=API_BASE)


def real_deepseek(handler, guard=None, **overrides):
    return DeepSeekTextProvider(deepseek_config(settings(**overrides)),
                                guard or DeepSeekRequestGuard(),
                                transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("gemini_failure", [Http(429), Http(500), Http(503),
                                            Http(exc=httpx.ReadTimeout("slow"))])
def test_real_gemini_failure_falls_over_to_real_deepseek(pack, gemini_failure):  # noqa: F811
    gemini_failure.requests = []
    deepseek_http = Http(200, ds_completion(answer(pack)))
    g_guard, d_guard = VisionRequestGuard(), DeepSeekRequestGuard()
    gemini = real_gemini(gemini_failure, g_guard)
    deepseek = real_deepseek(deepseek_http, d_guard)
    outcome, _ = run(pack, gemini, deepseek)
    assert outcome.status == "available" and outcome.provider == "deepseek"
    assert (len(gemini_failure.requests), len(deepseek_http.requests)) == (1, 1)
    assert (g_guard.used_today(), d_guard.used_today()) == (1, 1)  # independent quotas
    assert outcome.routing["requests_sent"] == 2


@pytest.mark.parametrize("deepseek_failure, code", [
    (Http(429), "interpretation_rate_limited"),
    (Http(402), "interpretation_quota_exhausted"),
    (Http(502), "interpretation_upstream_unavailable"),
    (Http(exc=httpx.ReadTimeout("slow")), "interpretation_timeout")])
def test_real_deepseek_failure_falls_over_to_real_gemini(pack, deepseek_failure, code):  # noqa: F811
    gemini_http = Http(200, gemini_answer(json.dumps(answer(pack))))
    deepseek = real_deepseek(deepseek_failure)
    gemini = real_gemini(gemini_http)
    outcome, _ = run(pack, deepseek, gemini, s=settings(AI_INTERPRETATION_PROVIDER="deepseek"))
    assert outcome.status == "available" and outcome.provider == "gemini"
    assert outcome.routing["fallback_reason"] == code
    assert (len(deepseek_failure.requests), len(gemini_http.requests)) == (1, 1)


def test_exhausted_deepseek_guard_sends_no_secondary_request(pack):  # noqa: F811
    guard = DeepSeekRequestGuard()
    for _ in range(2):
        guard.admit(2)  # today's DEEPSEEK_MAX_REQUESTS_PER_DAY=2 already used
    deepseek_http = Http(200, ds_completion(answer(pack)))
    gemini_http = Http(429)
    outcome, _ = run(pack, real_gemini(gemini_http), real_deepseek(deepseek_http, guard))
    assert deepseek_http.requests == [] and guard.used_today() == 2  # never bypassed
    assert (outcome.status, outcome.code, outcome.provider) == (
        "failed", "interpretation_rate_limited", "gemini")  # the primary's real failure
    r = outcome.routing
    assert r["requests_sent"] == 1
    assert r["attempts"][1] == {"provider": "deepseek", "model": "deepseek-flash",
                                "outcome": "failed",
                                "code": "interpretation_request_limit_reached",
                                "request_sent": False, "cached": False}


def test_exhausted_gemini_guard_sends_no_secondary_request(pack):  # noqa: F811
    g_guard = VisionRequestGuard()
    used = real_gemini(Http(200, gemini_answer(json.dumps(answer(pack)))), g_guard, cap=1)
    run(pack, used, None)  # spends today's only Gemini request
    gemini_http = Http(200, gemini_answer(json.dumps(answer(pack))))
    outcome, _ = run(pack, real_deepseek(Http(503)), real_gemini(gemini_http, g_guard, cap=1),
                     s=settings(AI_INTERPRETATION_PROVIDER="deepseek"),
                     cache=MultiInterpretationCache())
    assert gemini_http.requests == [] and g_guard.used_today() == 1
    assert (outcome.code, outcome.provider) == ("interpretation_upstream_unavailable", "deepseek")
    assert outcome.routing["attempts"][1]["request_sent"] is False


def test_primary_local_cap_falls_over_without_a_primary_request(pack):  # noqa: F811
    g_guard = VisionRequestGuard()
    gemini_http = Http(200, {})
    gemini = real_gemini(gemini_http, g_guard, cap=1)
    with pytest.raises(InterpretationProviderError):
        gemini.complete_json("s", "u", {})  # the one allowed request ({} is no usable answer)
    deepseek_http = Http(200, ds_completion(answer(pack)))
    outcome, _ = run(pack, gemini, real_deepseek(deepseek_http))
    assert len(gemini_http.requests) == 1 and len(deepseek_http.requests) == 1
    assert outcome.provider == "deepseek"
    first = outcome.routing["attempts"][0]
    assert (first["code"], first["request_sent"]) == ("interpretation_request_limit_reached",
                                                      False)
    assert outcome.routing["requests_sent"] == 1


# --- invariants: request bound, prompt, fingerprint, cache ------------------------------------

@pytest.mark.parametrize("first", ["interpretation_timeout", "interpretation_rate_limited"])
@pytest.mark.parametrize("second", [None, "interpretation_timeout",
                                    "interpretation_upstream_unavailable"])
def test_never_more_than_two_requests(pack, first, second):  # noqa: F811
    primary = Fake("gemini", err(first))
    secondary = Fake("deepseek", err(second) if second else answer(pack))
    outcome, built = run(pack, primary, secondary)
    assert calls(primary, secondary) <= 2 and len(built) <= 1
    assert outcome.routing["requests_sent"] <= 2


def test_both_providers_get_the_same_v3_prompt_and_evidence(pack):  # noqa: F811
    before = multi_evidence_sha256(pack)
    primary = Fake("gemini", err("interpretation_timeout"))
    secondary = Fake("deepseek", answer(pack))
    outcome, _ = run(pack, primary, secondary)
    assert PROMPT_VERSION == "multi-source-interpretation-v4"
    assert primary.systems == secondary.systems and primary.users == secondary.users
    assert "Your previous answer was rejected" not in secondary.users[0]  # no re-ask
    assert multi_evidence_sha256(pack) == before
    assert outcome.result["provenance"]["evidence_sha256"] == before


def test_cache_keeps_answers_per_provider(pack):  # noqa: F811
    cache = MultiInterpretationCache()
    primary = Fake("gemini", err("interpretation_timeout"))
    secondary = Fake("deepseek", answer(pack))
    run(pack, primary, secondary, cache=cache)
    # same evidence again: the primary is asked again (its failure is not cached), the
    # alternate's validated answer is reused without a second DeepSeek request
    again, _ = run(pack, primary, secondary, cache=cache)
    assert (primary.calls, secondary.calls) == (2, 1)
    assert again.status == "available" and again.provider == "deepseek"
    assert again.routing["attempts"][1]["cached"] is True
    assert again.routing["requests_sent"] == 1
    ProviderRouting.model_validate(again.routing)


def test_primary_cache_hit_sends_nothing(pack):  # noqa: F811
    cache = MultiInterpretationCache()
    primary = Fake("gemini", answer(pack))
    run(pack, primary, None, cache=cache)
    again, _ = run(pack, primary, None, cache=cache)
    assert primary.calls == 1 and again.routing["requests_sent"] == 0


def test_single_provider_behaviour_is_unchanged(pack):  # noqa: F811
    """Failover off (the default): exactly the previous outcome shape, no routing."""
    assert Settings.model_fields["AI_INTERPRETATION_FAILOVER_ENABLED"].default is False
    primary = Fake("gemini", answer(pack))
    outcome = run_multi_interpretation(pack, analysis_job_id="job-1", settings=None,
                                       now=lambda: NOW, provider_factory=lambda _: primary,
                                       cache=MultiInterpretationCache())
    assert outcome.status == "available" and outcome.routing is None


def test_real_factories_choose_the_alternate():
    assert failover_provider(settings(), "gemini").name == "deepseek"
    assert failover_provider(settings(AI_INTERPRETATION_PROVIDER="deepseek"),
                             "deepseek").name == "gemini"
    assert failover_provider(settings(AI_INTERPRETATION_FAILOVER_ENABLED=False), "gemini") is None
    assert failover_provider(settings(), "other") is None
    with pytest.raises(InterpretationUnavailableError):
        failover_provider(settings(DEEPSEEK_ENABLED=False), "gemini")
    assert interpretation_provider(settings()).name == "gemini"  # primary unchanged


def test_lease_covers_two_provider_timeouts():
    assert LEASE_SECONDS > MAX_GEMINI_TIMEOUT_SECONDS + ds.MAX_TIMEOUT_SECONDS
    assert LEASE_SECONDS < 600  # the robot's interpretation poll timeout


# --- stored record and report -----------------------------------------------------------------

def _record(outcome, **extra):
    return InterpretationRecord.model_validate(dict(
        run_id="r1", analysis_job_id="job-1", evidence_sha256=(
            outcome.result["provenance"]["evidence_sha256"] if outcome.result else "a" * 64),
        prompt_version=PROMPT_VERSION, status="COMPLETED", attempt=1, started_at=NOW,
        lease_expires_at=NOW, finished_at=NOW, outcome=outcome.status, error_code=outcome.code,
        provider=outcome.provider, model=outcome.model, result=outcome.result,
        rejected_issues=outcome.issues,
        rejection_diagnostics=[dict(d) for d in outcome.diagnostics],
        provider_routing=outcome.routing, **extra))


def test_record_round_trips_routing_and_reports_it_safely(pack):  # noqa: F811
    outcome, _ = run(pack, Fake("gemini", err("interpretation_timeout")),
                     Fake("deepseek", answer(pack)))
    record = _record(outcome)
    assert InterpretationRecord.model_validate_json(record.model_dump_json()) == record
    section = record.section()
    assert section.status == "available" and section.provider == "deepseek"
    assert section.limitations == [
        "The primary AI provider (gemini) did not answer in time; this interpretation is "
        "from the fallback provider (deepseek)."]


def test_record_both_failed_states_both_providers(pack):  # noqa: F811
    outcome, _ = run(pack, Fake("gemini", err("interpretation_timeout")),
                     Fake("deepseek", err("interpretation_quota_exhausted")))
    section = _record(outcome).section()
    assert section.status == "failed" and section.interpretation is None
    assert section.limitations[1] == (
        "The primary AI provider (gemini) did not answer in time; the fallback provider "
        "(deepseek) had no quota or balance left.")


def test_record_without_failover_keeps_its_exact_shape(pack):  # noqa: F811
    primary = Fake("gemini", answer(pack))
    outcome = run_multi_interpretation(pack, analysis_job_id="job-1", settings=None,
                                       now=lambda: NOW, provider_factory=lambda _: primary,
                                       cache=MultiInterpretationCache())
    record = _record(outcome)
    assert "provider_routing" not in record.model_dump(mode="json")
    assert record.section().limitations == []


@pytest.mark.parametrize("routing", [
    {"primary_provider": "gemini", "requests_sent": 3, "attempts": [  # count lies
        {"provider": "gemini", "outcome": "failed", "code": "interpretation_timeout",
         "request_sent": True}]},
    {"primary_provider": "gemini", "requests_sent": 2, "fallback_reason": "interpretation_timeout",
     "attempts": [  # same provider twice
         {"provider": "gemini", "outcome": "failed", "code": "interpretation_timeout",
          "request_sent": True},
         {"provider": "gemini", "outcome": "failed", "code": "interpretation_timeout",
          "request_sent": True}]},
    {"primary_provider": "gemini", "requests_sent": 2,
     "fallback_reason": "interpretation_output_rejected", "attempts": [  # not a failover code
         {"provider": "gemini", "outcome": "failed", "code": "interpretation_output_rejected",
          "request_sent": True},
         {"provider": "deepseek", "outcome": "failed", "code": "interpretation_timeout",
          "request_sent": True}]},
    {"primary_provider": "gemini", "requests_sent": 1, "attempts": [  # free text code
        {"provider": "gemini", "outcome": "failed", "code": "AIza-secret",
         "request_sent": True}]},
    {"primary_provider": "gemini", "requests_sent": 1, "api_key": "x", "attempts": [
        {"provider": "gemini", "outcome": "failed", "code": "interpretation_timeout",
         "request_sent": True}]},
])
def test_stored_routing_is_validated(routing):
    with pytest.raises(ValueError):
        ProviderRouting.model_validate(routing)


# --- workflow: robot triggers, report completes, no duplicate requests ------------------------

def failover_interpreter(primary, secondary, cache=None):
    cache = cache or MultiInterpretationCache()

    def interpret(pack, job_id):  # noqa: F811
        return run_multi_interpretation(
            pack, analysis_job_id=job_id, settings=settings(), now=lambda: NOW,
            provider_factory=lambda _: primary, cache=cache,
            failover_factory=lambda s, n: secondary)
    return interpret


def good(sections):
    from backend.ai.multi_evidence import build_multi_pack
    return answer(build_multi_pack(job_result(), sections))


def test_workflow_failover_completes_the_report_from_the_secondary(harness):  # noqa: F811
    sections = collected()
    primary = Fake("gemini", err("interpretation_rate_limited"))
    secondary = Fake("deepseek", good(sections))
    use(InlineRunner(), failover_interpreter(primary, secondary), sections)
    run_id, robot, _ = interpreting(harness)
    data = trigger(harness, run_id, robot).json()
    assert (data["outcome"], data["provider"]) == ("available", "deepseek")
    assert "provider_routing" not in data  # the API contract is unchanged
    for _ in range(3):
        assert trigger(harness, run_id, robot).status_code == 200  # robot polls
    assert (primary.calls, secondary.calls) == (1, 1)
    stored = WorkflowRunStore(harness.runs).load_interpretation(run_id)
    assert stored["provider_routing"]["final_provider"] == "deepseek"
    assert stored["provider_routing"]["requests_sent"] == 2
    assert "AIza" not in json.dumps(stored)
    assert report(harness, run_id, robot).status_code == 201
    ai = final_report(harness, run_id)["ai_interpretation"]
    assert ai["status"] == "available" and ai["provider"] == "deepseek"
    assert "fallback provider (deepseek)" in ai["limitations"][0]


def test_workflow_both_failed_still_completes_the_report(harness):  # noqa: F811
    primary = Fake("gemini", err("interpretation_timeout"))
    secondary = Fake("deepseek", err("interpretation_upstream_unavailable"))
    use(InlineRunner(), failover_interpreter(primary, secondary), collected())
    run_id, robot, _ = interpreting(harness)
    data = trigger(harness, run_id, robot).json()
    assert (data["outcome"], data["error_code"]) == ("failed",
                                                     "interpretation_upstream_unavailable")
    assert report(harness, run_id, robot).status_code == 201
    final = final_report(harness, run_id)
    assert final["ai_interpretation"]["status"] == "failed"
    assert final["ai_interpretation"]["interpretation"] is None
    assert final["technical_analysis"]["result"] == job_result()
    assert calls(primary, secondary) == 2


def test_concurrent_triggers_ask_each_provider_at_most_once(harness):  # noqa: F811
    sections = collected()
    primary = Fake("gemini", err("interpretation_timeout"))
    secondary = Fake("deepseek", good(sections))
    runner = DeferredRunner()
    use(runner, failover_interpreter(primary, secondary), sections)
    run_id, robot, _ = interpreting(harness)
    threads = [threading.Thread(target=lambda: trigger(harness, run_id, robot))
               for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(runner.queue) == 1  # one interpretation per run
    runner.run_all()
    for _ in range(3):
        trigger(harness, run_id, robot)
    assert (primary.calls, secondary.calls) == (1, 1)
    assert runner.queue == []


def test_start_interpretation_is_single_flight_per_run(harness):  # noqa: F811
    use(InlineRunner(), failover_interpreter(Fake("gemini", "{}"), None), collected())
    run_id, robot, _ = interpreting(harness)
    claim = robot.get("X-Workflow-Claim-Token")
    store = WorkflowRunStore(harness.runs)
    first, pack_ = ai_ops.start_interpretation(store, run_id, claim, harness.jobs)
    second, again = ai_ops.start_interpretation(store, run_id, claim, harness.jobs)
    assert pack_ is not None and again is None and second.attempt == first.attempt
