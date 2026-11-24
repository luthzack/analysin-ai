# ruff: noqa: F811 - pytest fixtures imported from the workflow-run test modules
"""Phase 2B: server-side intelligence collection inside workflow runs (offline).

HTTP tests use the workflow-run harness (tmp storage, fake job gateway, no DB). External
sources are httpx.MockTransport routes from test_intelligence_collectors; with collectors
off, any outbound request fails the test.
"""

import json
import threading
from datetime import timedelta

import httpx
import pytest
from pydantic import SecretStr

from backend.api.v1 import workflow_runs as api
from backend.intelligence.config import IntelligenceConfig
from backend.intelligence.http import HostGate, SafeHttpClient
from backend.intelligence.service import IntelligenceService
from backend.jobs.policy import JobStatus
from backend.main import app
from backend.workflows import intelligence as ops
from backend.workflows import service
from backend.workflows.collection import (
    LEASE_SECONDS,
    MAX_ATTEMPTS,
    CollectionStatus,
    load_record,
)
from backend.workflows.report import SECTION_NAMES, IntelligenceSection, ReportSubmission
from backend.workflows.schema import RunStatus
from backend.workflows.store import WorkflowStateCorruptError

from test_intelligence_collectors import CG_KEY, NOW, Upstreams, coingecko_bitcoin
from test_workflow_runs import RESULT, T0, Jobs
from test_workflow_runs import collecting as service_collecting
from test_workflow_runs import store  # noqa: F401 - pytest fixture
from test_workflow_runs_api import WEB, collecting, confirmed, error_of
from test_workflow_runs_api import harness  # noqa: F401 - pytest fixture

ON = IntelligenceConfig(enabled=True, coingecko_api_key=SecretStr(CG_KEY))


class InlineRunner:
    def __init__(self):
        self.submitted = 0

    def submit(self, fn):
        self.submitted += 1
        fn()


class DeferredRunner:
    """Keeps submitted collections until `run_all()` (simulates a slow background job)."""

    def __init__(self):
        self.queue = []
        self.lock = threading.Lock()

    def submit(self, fn):
        with self.lock:
            self.queue.append(fn)

    def run_all(self):
        while self.queue:
            self.queue.pop(0)()


class FakeCollector:
    def __init__(self, sections=None, error=None):
        self.calls: list[tuple[str, str, str]] = []
        self.sections, self.error = sections, error

    def __call__(self, exchange, market_type, symbol):
        self.calls.append((exchange, market_type, symbol))
        if self.error:
            raise self.error
        return self.sections


def mocked_collector(upstreams, config=ON):
    def collect(exchange, market_type, symbol):
        svc = IntelligenceService(config, transport=httpx.MockTransport(upstreams),
                                  sleep=lambda s: None, now=lambda: NOW, gate=HostGate())
        return svc.collect(exchange, market_type, symbol).sections()
    return collect


def use(runner=None, collector=None):
    if runner is not None:
        app.dependency_overrides[api.get_intelligence_runner] = lambda: runner
    if collector is not None:
        app.dependency_overrides[api.get_intelligence_collector] = lambda: collector


@pytest.fixture
def no_network(monkeypatch):
    def refuse(self, url, **kwargs):
        raise AssertionError(f"outbound request attempted: {url}")
    monkeypatch.setattr(SafeHttpClient, "get", refuse)


def trigger(h, run_id, robot, **kw):
    return h.client.post(f"/api/v1/workflow-runs/{run_id}/intelligence", headers=robot,
                         json=kw.pop("json", {}), **kw)


def poll(h, run_id, robot):
    return h.client.get(f"/api/v1/workflow-runs/{run_id}/intelligence", headers=robot)


def report(h, run_id, robot, body=None):
    return h.client.post(f"/api/v1/workflow-runs/{run_id}/report", headers=robot,
                         json=body or {})


# ------------------------------------------------------------------ full contract, flags OFF

def test_full_contract_with_collectors_off_makes_no_request(harness, no_network):
    use(runner=InlineRunner())  # the real collector dependency, built from the API settings
    run_id, robot, job_id = collecting(harness)
    started = trigger(harness, run_id, robot)
    assert started.status_code == 200, started.text  # finished inside the inline runner
    body = started.json()
    assert (body["collection_status"], body["terminal"], body["outcome"]) == (
        "COMPLETED", True, "nothing_collected")
    assert {s["status"] for s in body["sections"].values()} == {"unavailable"}
    assert all(s["queried"] is False and s["facts"] == 0 for s in body["sections"].values())
    posted = report(harness, run_id, robot)
    assert posted.status_code == 201, posted.text
    final = harness.client.get(f"/api/v1/workflow-runs/{run_id}/report", headers=WEB).json()
    assert final["technical_analysis"]["result"] == RESULT
    assert final["technical_analysis"]["analysis_job_id"] == job_id
    assert final["sources"] == [] and final["evidence"]["intelligence_facts"] == []
    assert final["data_availability"] == {
        "technical_analysis": "available", "project_intelligence": "unavailable",
        "x_intelligence": "unavailable", "news_intelligence": "unavailable",
        "geopolitical_intelligence": "unavailable", "ai_interpretation": "unavailable"}
    assert final["x_intelligence"]["limitations"][0].startswith("X API access")
    assert "INTELLIGENCE_ENABLED" in final["project_intelligence"]["limitations"][0]


def test_technical_only_regression_without_trigger(harness, no_network):
    """The published robot package (no intelligence step) still gets a valid report."""
    run_id, robot, _ = collecting(harness)
    posted = report(harness, run_id, robot)
    assert posted.status_code == 201, posted.text
    body = posted.json()
    for name in SECTION_NAMES:
        assert body[name] == {"status": "unavailable", "queried": False, "facts": [],
                              "sources": [], "limitations": ["Not collected in this workflow run."],
                              "collected_at": None}
    assert body["technical_analysis"]["result"] == RESULT


# ------------------------------------------------------------------ mocked external sources

def test_success_with_mocked_external_intelligence(harness):
    upstreams = Upstreams()
    use(runner=InlineRunner(), collector=mocked_collector(upstreams))
    run_id, robot, _ = collecting(harness)
    body = trigger(harness, run_id, robot).json()
    assert body["outcome"] == "partial"  # X stays unavailable (access_not_verified)
    assert body["sections"]["project_intelligence"]["status"] == "available"
    assert body["sections"]["x_intelligence"]["status"] == "unavailable"
    assert "facts" not in json.dumps(body["sections"]["project_intelligence"]).replace(
        '"facts":', "")  # counts only, no fact text returned to the robot
    assert CG_KEY not in json.dumps(body)
    assert all(r.url.host != "api.x.com" for r in upstreams.requests)

    final = report(harness, run_id, robot).json()
    project = final["project_intelligence"]
    assert project["status"] == "available" and project["queried"] is True
    assert any(f["values"].get("market_cap_usd") == 1834567890123.0 for f in project["facts"])
    assert final["news_intelligence"]["status"] == "available"
    assert final["geopolitical_intelligence"]["status"] == "available"
    assert final["technical_analysis"]["result"] == RESULT
    # Evidence/source integrity: every fact cites a source of its own section.
    for name in SECTION_NAMES:
        ids = {s["id"] for s in final[name]["sources"]}
        assert all(set(f["source_ids"]) <= ids for f in final[name]["facts"])
    assert len(final["evidence"]["intelligence_facts"]) == sum(
        len(final[n]["facts"]) for n in SECTION_NAMES)
    assert {s["section"] for s in final["sources"]} == {
        "project_intelligence", "news_intelligence", "geopolitical_intelligence"}
    assert harness.client.get(f"/api/v1/workflow-runs/{run_id}/report",
                              headers=WEB).json() == final


def test_partial_collector_failure_keeps_valid_facts(harness):
    upstreams = Upstreams()
    upstreams.routes[("api.coingecko.com", "/api/v3/coins/bitcoin")] = \
        lambda r: httpx.Response(401, text=f"bad key {CG_KEY}")
    use(runner=InlineRunner(), collector=mocked_collector(upstreams))
    run_id, robot, _ = collecting(harness)
    assert trigger(harness, run_id, robot).json()["outcome"] == "partial"
    final = report(harness, run_id, robot).json()
    project = final["project_intelligence"]
    assert (project["status"], project["queried"], project["facts"]) == ("failed", True, [])
    assert any("auth_failed" in lim for lim in project["limitations"])
    assert CG_KEY not in json.dumps(final)
    assert final["news_intelligence"]["status"] == "available"
    assert final["data_availability"]["project_intelligence"] == "failed"


def test_all_collectors_unavailable_is_not_called_success(harness, no_network):
    config = IntelligenceConfig(enabled=True, gdelt_enabled=False, rss_enabled=False)
    use(runner=InlineRunner(), collector=mocked_collector(Upstreams({}), config))
    run_id, robot, _ = collecting(harness)
    body = trigger(harness, run_id, robot).json()
    assert body["collection_status"] == "COMPLETED" and body["outcome"] == "nothing_collected"
    final = report(harness, run_id, robot).json()
    assert all(final[n]["status"] == "unavailable" and final[n]["facts"] == []
               for n in SECTION_NAMES)
    assert "COINGECKO_API_KEY" in final["project_intelligence"]["limitations"][0]


# ------------------------------------------------------------------ retries and lost responses

def test_retry_and_concurrent_triggers_start_one_collection(harness):
    runner, collector = DeferredRunner(), FakeCollector(
        sections={n: IntelligenceSection(status="unavailable", limitations=["x"])
                  for n in SECTION_NAMES})
    use(runner=runner, collector=collector)
    run_id, robot, _ = collecting(harness)
    responses = []

    def call():
        responses.append(trigger(harness, run_id, robot))

    threads = [threading.Thread(target=call) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [r.status_code for r in responses] == [202] * 8
    assert {r.json()["attempt"] for r in responses} == {1}
    assert len(runner.queue) == 1  # exactly one collection started
    assert poll(harness, run_id, robot).json()["collection_status"] == "RUNNING"
    error_of(report(harness, run_id, robot), 409, "intelligence_collection_running")
    runner.run_all()
    again = trigger(harness, run_id, robot)
    assert again.status_code == 200 and again.json()["collection_status"] == "COMPLETED"
    assert runner.queue == [] and len(collector.calls) == 1


def test_lost_trigger_response_reuses_the_stored_result(harness):
    collector = FakeCollector(sections={n: IntelligenceSection(status="unavailable",
                                                                limitations=["x"])
                                        for n in SECTION_NAMES})
    use(runner=InlineRunner(), collector=collector)
    run_id, robot, _ = collecting(harness)
    trigger(harness, run_id, robot)  # the robot never sees this response
    stored = load_record(api.get_workflow_store(harness.settings), run_id)
    replay = trigger(harness, run_id, robot)
    assert replay.status_code == 200
    assert replay.json()["finished_at"] == stored.finished_at.isoformat().replace("+00:00", "Z") \
        or replay.json()["finished_at"].startswith(stored.finished_at.isoformat()[:19])
    assert len(collector.calls) == 1
    assert report(harness, run_id, robot).status_code == 201
    # a lost report response: the second POST is 409 and the stored report is unchanged
    first = harness.client.get(f"/api/v1/workflow-runs/{run_id}/report", headers=WEB).json()
    error_of(report(harness, run_id, robot), 409, "invalid_workflow_transition")
    assert harness.client.get(f"/api/v1/workflow-runs/{run_id}/report",
                              headers=WEB).json() == first
    assert trigger(harness, run_id, robot).status_code == 200  # still observable, no recollection
    assert len(collector.calls) == 1


def test_expired_lease_is_restarted_then_bounded(store):  # noqa: F811
    from test_workflow_runs import Clock
    clock, jobs = Clock(), Jobs()
    run, token = service_collecting(store, clock, jobs)
    record, start = ops.start_collection(store, run.run_id, token, jobs, now=clock)
    assert (record.attempt, start) == (1, True)
    assert ops.start_collection(store, run.run_id, token, jobs, now=clock)[1] is False
    attempt1 = record.attempt
    for expected in range(2, MAX_ATTEMPTS + 1):
        clock.now += timedelta(seconds=LEASE_SECONDS + 1)  # the process died mid-collection
        record, start = ops.start_collection(store, run.run_id, token, jobs, now=clock)
        assert (record.attempt, start) == (expected, True)
    # the first (stale) attempt finishing late is ignored
    stale = FakeCollector(sections={n: IntelligenceSection(status="unavailable",
                                                            limitations=["stale"])
                                    for n in SECTION_NAMES})
    assert ops.run_collection(store, run.run_id, attempt1, stale, now=clock).status \
        is CollectionStatus.RUNNING
    clock.now += timedelta(seconds=LEASE_SECONDS + 1)
    record, start = ops.start_collection(store, run.run_id, token, jobs, now=clock)
    assert start is False and record.status is CollectionStatus.COMPLETED
    assert {s.status for s in record.sections.values()} == {"failed"}
    run_done, rep = service.complete(store, run.run_id, token, ReportSubmission(), jobs,
                                     now=clock)
    assert run_done.status is RunStatus.COMPLETED
    assert rep.technical_analysis.result == RESULT  # technical analysis survives
    assert rep.data_availability["news_intelligence"] == "failed"


# ------------------------------------------------------------------ cancellation and states

def test_cancelled_run_abandons_the_collection(harness):
    runner = DeferredRunner()
    collector = FakeCollector(sections={n: IntelligenceSection(status="unavailable",
                                                                limitations=["x"])
                                        for n in SECTION_NAMES})
    use(runner=runner, collector=collector)
    run_id, robot, _ = collecting(harness)
    assert trigger(harness, run_id, robot).status_code == 202
    assert harness.client.post(f"/api/v1/workflow-runs/{run_id}/cancel",
                               headers=WEB).status_code == 200
    runner.run_all()
    assert collector.calls == []  # cancelled before it ran: no collection at all
    body = trigger(harness, run_id, robot).json()
    assert (body["collection_status"], body["error_code"], body["run_status"]) == (
        "ABANDONED", "run_cancelled", "CANCELLED")
    error_of(report(harness, run_id, robot), 409, "invalid_workflow_transition")


def test_cancel_during_collection_is_recorded(harness):
    holder = {}

    def collector(exchange, market_type, symbol):
        harness.client.post(f"/api/v1/workflow-runs/{holder['run']}/cancel", headers=WEB)
        return {n: IntelligenceSection(status="unavailable", limitations=["x"])
                for n in SECTION_NAMES}

    use(runner=InlineRunner(), collector=collector)
    run_id, robot, _ = collecting(harness)
    holder["run"] = run_id
    body = trigger(harness, run_id, robot).json()
    assert body["collection_status"] == "ABANDONED" and body["outcome"] is None


def test_trigger_needs_collecting_stage_and_succeeded_job(harness):
    use(runner=InlineRunner(), collector=FakeCollector())
    run_id, robot = confirmed(harness)
    error_of(trigger(harness, run_id, robot), 409, "intelligence_collection_not_allowed")
    run_id, robot, job_id = collecting(harness)
    harness.jobs.set(job_id, status=JobStatus.RUNNING)
    error_of(trigger(harness, run_id, robot), 409, "analysis_job_state_mismatch")
    harness.client.post(f"/api/v1/workflow-runs/{run_id}/cancel", headers=WEB)
    error_of(trigger(harness, run_id, robot), 409, "intelligence_collection_not_allowed")


def test_poll_before_start_is_404(harness):
    run_id, robot, _ = collecting(harness)
    error_of(poll(harness, run_id, robot), 404, "intelligence_collection_not_started")


# ------------------------------------------------------------------ authentication

def test_invalid_claim_token_is_refused(harness):
    use(runner=InlineRunner(), collector=FakeCollector())
    run_id, robot, _ = collecting(harness)
    other = {**robot, "X-Workflow-Claim-Token": "not-the-claim"}
    missing = {"Authorization": robot["Authorization"]}
    for headers in (other, missing):
        error_of(trigger(harness, run_id, headers), 403, "workflow_run_claim_invalid")
        error_of(poll(harness, run_id, headers), 403, "workflow_run_claim_invalid")


def test_website_token_cannot_use_robot_endpoints(harness):
    use(runner=InlineRunner(), collector=FakeCollector())
    run_id, robot, _ = collecting(harness)
    claim = {"X-Workflow-Claim-Token": robot["X-Workflow-Claim-Token"]}
    error_of(trigger(harness, run_id, {**WEB, **claim}), 401, "unauthorized")
    error_of(poll(harness, run_id, {**WEB, **claim}), 401, "unauthorized")


# ------------------------------------------------------------------ inputs and integrity

def test_confirmed_market_is_used_and_robot_cannot_choose(harness):
    collector = FakeCollector(sections={n: IntelligenceSection(status="unavailable",
                                                                limitations=["x"])
                                        for n in SECTION_NAMES})
    use(runner=InlineRunner(), collector=collector)
    run_id, robot, _ = collecting(harness)
    for body in ({"symbol": "ETHUSDT"}, {"exchange": "OKX"}, {"sections": {}}):
        error_of(trigger(harness, run_id, robot, json=body), 422, "invalid_request")
    assert collector.calls == []
    assert trigger(harness, run_id, robot).status_code == 200
    assert collector.calls == [("BINANCE", "SPOT", "BTCUSDT")]
    record = load_record(api.get_workflow_store(harness.settings), run_id)
    assert record.market.symbol == "BTCUSDT"


@pytest.mark.parametrize("collector", [
    FakeCollector(error=RuntimeError(f"boom {CG_KEY}")),
    FakeCollector(sections={"news_intelligence": IntelligenceSection(
        status="unavailable", limitations=["x"])}),                 # missing sections
    FakeCollector(sections={n: {"status": "available"} for n in SECTION_NAMES}),  # not models
])
def test_broken_collector_output_becomes_failed_sections(harness, collector):
    use(runner=InlineRunner(), collector=collector)
    run_id, robot, _ = collecting(harness)
    body = trigger(harness, run_id, robot).json()
    assert body["collection_status"] == "COMPLETED"
    assert {s["status"] for s in body["sections"].values()} == {"failed"}
    final = report(harness, run_id, robot).json()
    assert CG_KEY not in json.dumps(final)
    assert final["technical_analysis"]["result"] == RESULT


def test_robot_cannot_supply_or_overwrite_intelligence(harness):
    upstreams = Upstreams()
    use(runner=InlineRunner(), collector=mocked_collector(upstreams))
    run_id, robot, _ = collecting(harness)
    trigger(harness, run_id, robot)
    fake = {"status": "available", "queried": True, "collected_at": "2026-11-21T12:03:00Z",
            "sources": [{"id": "S1", "title": "Fake", "url": "https://evil.example/x",
                         "retrieved_at": "2026-11-21T12:03:00Z"}],
            "facts": [{"id": "P1", "statement": "Invented.", "source_ids": ["S1"]}]}
    for name in SECTION_NAMES:
        error_of(report(harness, run_id, robot, {name: fake}), 422,
                 "robot_intelligence_not_accepted")
    unavailable = {"status": "unavailable", "queried": False,
                   "limitations": ["Robot says nothing."]}
    error_of(report(harness, run_id, robot, {"news_intelligence": unavailable}), 422,
             "robot_intelligence_not_accepted")
    final = report(harness, run_id, robot).json()
    assert "evil.example" not in json.dumps(final)
    assert final["project_intelligence"]["facts"][0]["statement"].startswith("CoinGecko")
    store_ = api.get_workflow_store(harness.settings)
    before = store_.intelligence_path(run_id).read_bytes()
    assert trigger(harness, run_id, robot).status_code == 200
    assert store_.intelligence_path(run_id).read_bytes() == before  # never rewritten


def test_stored_record_is_bounded_and_checked(harness):
    use(runner=InlineRunner(), collector=FakeCollector(
        sections={n: IntelligenceSection(status="unavailable", limitations=["x"])
                  for n in SECTION_NAMES}))
    run_id, robot, _ = collecting(harness)
    trigger(harness, run_id, robot)
    store_ = api.get_workflow_store(harness.settings)
    path = store_.intelligence_path(run_id)
    data = json.loads(path.read_bytes())
    assert data["market"] == {"exchange": "BINANCE", "market_type": "SPOT", "symbol": "BTCUSDT"}
    assert data["record_version"] == 1 and set(data["sections"]) == set(SECTION_NAMES)
    # a hand-edited record that claims data without sources is refused, not served
    data["sections"]["news_intelligence"] = {"status": "available", "queried": True,
                                             "facts": [], "sources": [], "limitations": []}
    path.write_text(json.dumps(data))
    with pytest.raises(WorkflowStateCorruptError):
        load_record(store_, run_id)
    error_of(report(harness, run_id, robot), 500, "internal_error")  # generic 500
    from backend.core.errors import ValidationError
    with pytest.raises(ValidationError):
        store_.save_intelligence(run_id, {"x": "y" * (2 * 1024 * 1024)})


def test_record_for_another_market_is_refused(store):  # noqa: F811
    from test_workflow_runs import Clock
    clock, jobs = Clock(), Jobs()
    run, token = service_collecting(store, clock, jobs)
    ops.start_collection(store, run.run_id, token, jobs, now=clock)
    ops.run_collection(store, run.run_id, 1, FakeCollector(sections={
        n: IntelligenceSection(status="unavailable", limitations=["x"])
        for n in SECTION_NAMES}), now=clock)
    data = store.load_intelligence(run.run_id)
    data["market"]["symbol"] = "ETHUSDT"
    with store.locked(run.run_id):
        store.save_intelligence(run.run_id, data)
    with pytest.raises(WorkflowStateCorruptError):
        service.complete(store, run.run_id, token, ReportSubmission(), jobs, now=clock)


def test_response_never_carries_secrets_or_facts(harness):
    use(runner=InlineRunner(), collector=mocked_collector(Upstreams()))
    run_id, robot, _ = collecting(harness)
    body = trigger(harness, run_id, robot).json()
    text = json.dumps(body)
    assert robot["X-Workflow-Claim-Token"] not in text and CG_KEY not in text
    assert set(body) == {"run_id", "run_status", "collection_status", "terminal", "attempt",
                         "started_at", "finished_at", "outcome", "error_code", "sections"}
    assert set(body["sections"]["project_intelligence"]) == {
        "status", "queried", "facts", "sources", "collected_at"}
    assert isinstance(body["sections"]["project_intelligence"]["facts"], int)
    assert poll(harness, run_id, robot).json() == {**body}


def test_coingecko_data_matches_upstream(harness):
    use(runner=InlineRunner(), collector=mocked_collector(Upstreams()))
    run_id, robot, _ = collecting(harness)
    trigger(harness, run_id, robot)
    final = report(harness, run_id, robot).json()
    values = {k: v for f in final["project_intelligence"]["facts"]
              for k, v in f["values"].items()}
    upstream = coingecko_bitcoin()["market_data"]
    assert values["market_cap_usd"] == upstream["market_cap"]["usd"]
    assert values["circulating_supply_btc"] == upstream["circulating_supply"]
    assert T0 < NOW  # fixture sanity: job completed before collection
