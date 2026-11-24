# ruff: noqa: F811 - pytest fixtures imported from the workflow-run test modules
"""Phase 2C: server-side AI interpretation inside workflow runs (offline, fake provider)."""

import json
import threading
from datetime import timedelta

import pytest

from backend.ai.gemini_text import InterpretationProviderError, InterpretationUnavailableError
from backend.ai.multi_interpreter import MultiInterpretationCache, run_multi_interpretation
from backend.api.v1 import workflow_runs as api
from backend.jobs.payload import AnalysisJobRequest, canonical_payload
from backend.jobs.policy import JobStatus
from backend.main import app
from backend.workflows import ai_interpretation as ai_ops
from backend.workflows import service
from backend.workflows.ai_record import (
    LEASE_SECONDS,
    MAX_ATTEMPTS,
    InterpretationStatus,
    load_interpretation,
)
from backend.workflows.report import SECTION_NAMES, ReportSubmission

from test_multi_interpretation import (
    T_NOW,
    FakeProvider,
    answer,
    collected,
    job_result,
)
from test_workflow_runs import Clock, Jobs
from test_workflow_runs import collecting as service_collecting
from test_workflow_runs import store  # noqa: F401 - pytest fixture
from test_workflow_runs_api import WEB, confirmed, error_of
from test_workflow_runs_api import harness  # noqa: F401 - pytest fixture
from test_workflow_intelligence import InlineRunner, DeferredRunner


def interpreter_with(provider, cache=None):
    cache = cache or MultiInterpretationCache()

    def interpret(pack, job_id):
        return run_multi_interpretation(pack, analysis_job_id=job_id, settings=None,
                                        now=lambda: T_NOW, provider_factory=lambda s: provider,
                                        cache=cache)
    return interpret


def use(runner=None, interpreter=None, sections=None, intel_runner=None):
    if runner is not None:
        app.dependency_overrides[api.get_interpretation_runner] = lambda: runner
    if interpreter is not None:
        app.dependency_overrides[api.get_interpreter] = lambda: interpreter
    app.dependency_overrides[api.get_intelligence_runner] = lambda: intel_runner or InlineRunner()
    if sections is not None:
        app.dependency_overrides[api.get_intelligence_collector] = \
            lambda: (lambda exchange, market_type, symbol: sections)


def collecting(h, result=None):
    run_id, robot = confirmed(h)
    body = h.client.get(f"/api/v1/workflow-runs/{run_id}/confirmation",
                        headers=robot).json()["analysis_job_request"]
    job_id = h.jobs.add(canonical_payload(AnalysisJobRequest(**body)), status=JobStatus.SUCCEEDED,
                        result=result or job_result(), completed_at=T_NOW - timedelta(minutes=5))
    assert h.client.post(f"/api/v1/workflow-runs/{run_id}/analysis-job",
                         json={"analysis_job_id": job_id}, headers=robot).status_code == 200
    assert h.client.post(f"/api/v1/workflow-runs/{run_id}/stage",
                         json={"status": "COLLECTING_INTELLIGENCE"},
                         headers=robot).status_code == 200
    return run_id, robot, job_id


def interpreting(h, *, collect=True):
    run_id, robot, job_id = collecting(h)
    if collect:
        r = h.client.post(f"/api/v1/workflow-runs/{run_id}/intelligence", headers=robot, json={})
        assert r.json()["collection_status"] == "COMPLETED", r.text
    r = h.client.post(f"/api/v1/workflow-runs/{run_id}/stage", json={"status": "INTERPRETING"},
                      headers=robot)
    assert r.status_code == 200, r.text
    return run_id, robot, job_id


def trigger(h, run_id, robot, **kw):
    return h.client.post(f"/api/v1/workflow-runs/{run_id}/interpretation", headers=robot,
                         json=kw.pop("json", {}), **kw)


def report(h, run_id, robot, body=None):
    return h.client.post(f"/api/v1/workflow-runs/{run_id}/report", headers=robot,
                         json=body or {})


def final_report(h, run_id):
    return h.client.get(f"/api/v1/workflow-runs/{run_id}/report", headers=WEB).json()


def good_reply(sections):
    from backend.ai.multi_evidence import build_multi_pack
    return answer(build_multi_pack(job_result(), sections))


# ------------------------------------------------------------------ happy paths

def test_all_sections_interpreted_and_stored_in_the_report(harness):
    sections = collected()
    provider = FakeProvider([good_reply(sections)])
    use(InlineRunner(), interpreter_with(provider), sections)
    run_id, robot, job_id = interpreting(harness)
    body = trigger(harness, run_id, robot)
    assert body.status_code == 200, body.text
    data = body.json()
    assert (data["interpretation_status"], data["outcome"], data["terminal"]) == (
        "COMPLETED", "available", True)
    assert "interpretation" not in data and "summary" not in json.dumps(data)  # no text
    assert report(harness, run_id, robot).status_code == 201
    final = final_report(harness, run_id)
    ai = final["ai_interpretation"]
    assert ai["status"] == "available" and ai["prompt_version"] == "multi-source-interpretation-v4"
    stored = ai["interpretation"]
    assert stored["interpretation_schema"] == "multi_source_v1"
    assert stored["analysis_job_id"] == job_id
    report_ids = {f["id"] for f in final["technical_analysis"]["result"]["evidence"]["facts"]} | {
        f["id"] for n in SECTION_NAMES for f in final[n]["facts"]}
    assert set(stored["evidence_references"]) <= report_ids
    assert final["data_availability"]["ai_interpretation"] == "available"
    assert len(provider.calls) == 1


def test_technical_only_fallback_without_collection(harness):
    from backend.ai.multi_evidence import build_multi_pack
    from test_multi_interpretation import unavailable_sections
    pack = build_multi_pack(job_result(), unavailable_sections())
    reply = answer(pack, cross_source_synthesis=[], confidence="low",
                   confidence_basis="Only technical facts; intelligence is unavailable.")
    provider = FakeProvider([reply])
    use(InlineRunner(), interpreter_with(provider))
    run_id, robot, _ = interpreting(harness, collect=False)  # robot skipped collection
    assert trigger(harness, run_id, robot).json()["outcome"] == "available"
    assert report(harness, run_id, robot).status_code == 201
    final = final_report(harness, run_id)
    assert final["ai_interpretation"]["interpretation"]["interpretation"]["confidence"] == "low"
    assert all(final[n]["status"] == "unavailable" for n in SECTION_NAMES)


def test_gemini_off_by_default_completes_with_unavailable(harness):
    use(InlineRunner(), sections=collected())  # real get_interpreter: settings have no Gemini
    run_id, robot, _ = interpreting(harness)
    data = trigger(harness, run_id, robot).json()
    assert (data["outcome"], data["error_code"]) == ("unavailable",
                                                     "interpretation_provider_unavailable")
    assert "no request was sent" in data["message"]
    assert report(harness, run_id, robot).status_code == 201
    final = final_report(harness, run_id)
    assert final["ai_interpretation"]["status"] == "unavailable"
    assert final["ai_interpretation"]["queried"] is False
    assert final["technical_analysis"]["result"] == job_result()


# ------------------------------------------------------------------ failures and quota

def test_quota_exhausted_is_stored_safely_and_not_retried(harness):
    provider = FakeProvider([InterpretationProviderError("interpretation_quota_exhausted",
                                                         "quota exceeded for key AIza-secret")])
    use(InlineRunner(), interpreter_with(provider), collected())
    run_id, robot, _ = interpreting(harness)
    data = trigger(harness, run_id, robot).json()
    assert (data["outcome"], data["error_code"]) == ("failed", "interpretation_quota_exhausted")
    for _ in range(3):
        assert trigger(harness, run_id, robot).status_code == 200
    assert len(provider.calls) == 1  # robot retries never reach the provider again
    assert report(harness, run_id, robot).status_code == 201
    final = final_report(harness, run_id)
    assert final["ai_interpretation"]["status"] == "failed"
    assert "AIza-secret" not in json.dumps(final)
    assert final["technical_analysis"]["result"] == job_result()


def test_rejected_model_answer_is_failed_and_not_shown(harness):
    sections = collected()
    bad = good_reply(sections)
    bad["news_assessment"] = {**bad["news_assessment"],
                              "summary": "Bitcoin fell because of the headlines."}
    use(InlineRunner(), interpreter_with(FakeProvider([bad])), sections)
    run_id, robot, _ = interpreting(harness)
    data = trigger(harness, run_id, robot).json()
    assert (data["outcome"], data["error_code"]) == ("failed", "interpretation_output_rejected")
    report(harness, run_id, robot)
    assert "because of the headlines" not in json.dumps(final_report(harness, run_id))


# ---------------------------------------------------- retries, lost responses, restart

def test_duplicate_triggers_start_one_interpretation(harness):
    sections = collected()
    provider, runner = FakeProvider([good_reply(sections)]), DeferredRunner()
    use(runner, interpreter_with(provider), sections)
    run_id, robot, _ = interpreting(harness)
    codes = []

    def call():
        codes.append(trigger(harness, run_id, robot).status_code)

    threads = [threading.Thread(target=call) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert codes == [202] * 6 and len(runner.queue) == 1
    error_of(report(harness, run_id, robot), 409, "interpretation_running")
    runner.run_all()
    assert trigger(harness, run_id, robot).status_code == 200
    assert runner.queue == [] and len(provider.calls) == 1


def test_lost_trigger_response_reuses_the_record(harness):
    sections = collected()
    provider = FakeProvider([good_reply(sections)])
    use(InlineRunner(), interpreter_with(provider), sections)
    run_id, robot, _ = interpreting(harness)
    first = trigger(harness, run_id, robot).json()  # the robot "loses" this one
    again = trigger(harness, run_id, robot).json()
    assert again == {**first, "run_status": again["run_status"]}
    assert len(provider.calls) == 1


def test_api_restart_recovery_is_bounded(store):
    clock, jobs = Clock(), Jobs()
    run, token = service_collecting(store, clock, jobs)
    jobs.set(run.analysis_job_id, result=job_result())
    run = service.advance(store, run.run_id, token, service.RunStatus.INTERPRETING, jobs,
                          now=clock)
    record, pack = ai_ops.start_interpretation(store, run.run_id, token, jobs, now=clock)
    assert record.attempt == 1 and pack is not None
    assert ai_ops.start_interpretation(store, run.run_id, token, jobs, now=clock)[1] is None
    first_attempt = record.attempt
    for expected in range(2, MAX_ATTEMPTS + 1):
        clock.now += timedelta(seconds=LEASE_SECONDS + 1)  # the API process died
        record, pack = ai_ops.start_interpretation(store, run.run_id, token, jobs, now=clock)
        assert record.attempt == expected and pack is not None
    late = FakeProvider([{"not": "used"}])
    assert ai_ops.run_interpretation(store, run.run_id, first_attempt, pack,
                                     interpreter_with(late), now=clock).status \
        is InterpretationStatus.RUNNING  # a stale attempt is ignored
    assert late.calls == []
    clock.now += timedelta(seconds=LEASE_SECONDS + 1)
    record, pack = ai_ops.start_interpretation(store, run.run_id, token, jobs, now=clock)
    assert (record.status, record.outcome, record.error_code, pack) == (
        InterpretationStatus.COMPLETED, "failed", "interpretation_abandoned", None)
    done, rep = service.complete(store, run.run_id, token, ReportSubmission(), jobs, now=clock)
    assert done.status is service.RunStatus.COMPLETED
    assert rep.ai_interpretation.status == "failed"
    assert rep.technical_analysis.result == job_result()


# ------------------------------------------------------------------ states and cancellation

def test_cancelled_run_abandons_the_interpretation(harness):
    sections = collected()
    provider, runner = FakeProvider([good_reply(sections)]), DeferredRunner()
    use(runner, interpreter_with(provider), sections)
    run_id, robot, _ = interpreting(harness)
    assert trigger(harness, run_id, robot).status_code == 202
    harness.client.post(f"/api/v1/workflow-runs/{run_id}/cancel", headers=WEB)
    runner.run_all()
    assert provider.calls == []  # no provider request for a cancelled run
    data = trigger(harness, run_id, robot).json()
    assert (data["interpretation_status"], data["error_code"]) == ("ABANDONED", "run_cancelled")
    error_of(report(harness, run_id, robot), 409, "invalid_workflow_transition")


def test_trigger_needs_interpreting_and_finished_collection(harness):
    use(InlineRunner(), interpreter_with(FakeProvider([{}])), collected(),
        intel_runner=DeferredRunner())
    run_id, robot, _ = collecting(harness)
    error_of(trigger(harness, run_id, robot), 409, "interpretation_not_allowed")
    harness.client.post(f"/api/v1/workflow-runs/{run_id}/intelligence", headers=robot, json={})
    harness.client.post(f"/api/v1/workflow-runs/{run_id}/stage",
                        json={"status": "INTERPRETING"}, headers=robot)
    error_of(trigger(harness, run_id, robot), 409, "intelligence_collection_running")
    error_of(harness.client.get(f"/api/v1/workflow-runs/{run_id}/interpretation",
                                headers=robot), 404, "interpretation_not_started")


def test_robot_cannot_supply_an_interpretation_when_the_backend_has_one(harness):
    sections = collected()
    use(InlineRunner(), interpreter_with(FakeProvider([good_reply(sections)])), sections)
    run_id, robot, job_id = interpreting(harness)
    trigger(harness, run_id, robot)
    robot_ai = {"status": "unavailable", "queried": False, "limitations": ["robot text"]}
    error_of(report(harness, run_id, robot, {"ai_interpretation": robot_ai}), 422,
             "robot_interpretation_not_accepted")
    for body in ({"evidence": []}, {"prompt": "x"}):
        error_of(trigger(harness, run_id, robot, json=body), 422, "invalid_request")


def test_auth_rules_for_interpretation_endpoints(harness):
    use(InlineRunner(), interpreter_with(FakeProvider([{}])), collected())
    run_id, robot, _ = interpreting(harness)
    claim = {"X-Workflow-Claim-Token": robot["X-Workflow-Claim-Token"]}
    error_of(trigger(harness, run_id, {**WEB, **claim}), 401, "unauthorized")
    error_of(trigger(harness, run_id, {**robot, "X-Workflow-Claim-Token": "nope"}), 403,
             "workflow_run_claim_invalid")


def test_legacy_robot_interpretation_still_accepted_without_record(harness):
    """Package 1.0.1 never triggers interpretation; its report path is unchanged."""
    use(InlineRunner())
    run_id, robot, _ = collecting(harness)
    assert report(harness, run_id, robot).status_code == 201
    assert final_report(harness, run_id)["ai_interpretation"]["status"] == "unavailable"


def test_stored_record_is_checked(harness):
    sections = collected()
    use(InlineRunner(), interpreter_with(FakeProvider([good_reply(sections)])), sections)
    run_id, robot, _ = interpreting(harness)
    trigger(harness, run_id, robot)
    store_ = api.get_workflow_store(harness.settings)
    record = load_interpretation(store_, run_id)
    assert record.result["provenance"]["evidence_sha256"] == record.evidence_sha256
    data = json.loads(store_.interpretation_path(run_id).read_bytes())
    data["result"]["analysis_job_id"] = "another-job"
    store_.interpretation_path(run_id).write_text(json.dumps(data))
    error_of(report(harness, run_id, robot), 500, "internal_error")


@pytest.mark.parametrize("factory_error", [InterpretationUnavailableError("off")])
def test_unavailable_provider_makes_no_request(harness, factory_error):
    def interpret(pack, job_id):
        def factory(settings):
            raise factory_error
        return run_multi_interpretation(pack, analysis_job_id=job_id, settings=None,
                                        now=lambda: T_NOW, provider_factory=factory,
                                        cache=MultiInterpretationCache())
    use(InlineRunner(), interpret, collected())
    run_id, robot, _ = interpreting(harness)
    assert trigger(harness, run_id, robot).json()["outcome"] == "unavailable"
