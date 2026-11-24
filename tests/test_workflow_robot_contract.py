"""Phase 1C: the UiPath robot's HTTP contract for a workflow run (offline).

`RobotClient` performs exactly the requests `AnalysinRobot/WorkflowRun.xaml` and its
`WorkflowRun/*.xaml` children send, in the same order, with only ROBOT_SERVICE_TOKEN.
The real app and routes run; only the edges are faked:

- Gemini: an httpx.MockTransport (no network, no quota);
- the analysis-job table: the repository functions are replaced by an in-memory dict
  (no PostgreSQL); the "worker" is the test setting a job's status and result;
- storage: per-test tmp_path directories for screenshots and workflow runs.

The report posted here is the technical-only integration report: every intelligence
section is left `unavailable` / `queried: false`. That proves the contract, not a
finished intelligence feature.
"""

import json
import uuid
from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import SecretStr

from backend.api.v1 import screenshot_extraction
from backend.core.config import get_settings
from backend.database.dependencies import get_db
from backend.jobs import service as job_service
from backend.main import app
from backend.screenshots.storage import open_store
from backend.screenshots.validation import validate_image
from backend.vision.limits import VisionRequestGuard
from backend.workflows import jobs as workflow_jobs
from backend.workflows.report import NOT_COLLECTED, SECTION_NAMES

from test_workflow_runs import RESULT

SERVICE = "service-token-not-a-secret"
ROBOT = "robot-token-not-a-secret"
WEB = {"Authorization": f"Bearer {SERVICE}"}
ROBOT_AUTH = {"Authorization": f"Bearer {ROBOT}"}
RUNS = "/api/v1/workflow-runs"
MARKET = {"exchange": "BINANCE", "market_type": "SPOT", "symbol": "BTCUSDT", "interval": "1h",
          "lookback": 300}
GEMINI_REPLY = {
    "status": "chart_detected",
    "symbol": {"displayed": "BINANCE:BTCUSDT", "normalized": "BTC/USDT", "confidence": 0.9},
    "exchange": {"value": "Binance", "confidence": 0.8},
    "market_type": {"value": None, "confidence": 0.0},
    "timeframe": {"value": "4h", "confidence": 0.9},
    "chart_title": {"value": None, "confidence": 0.0},
    "chart_type": {"value": "candlestick", "confidence": 0.95},
    "indicators": [], "uncertainties": [], "unreadable_fields": [],
}


class Gemini:
    def __init__(self):
        self.calls, self.status = 0, 200

    def __call__(self, request):
        self.calls += 1
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"status": "UNAVAILABLE"}})
        return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps(GEMINI_REPLY)}]}}]})


class JobTable:
    """In-memory replacement for the job repository functions (no database)."""

    def __init__(self, monkeypatch):
        self.by_key: dict[str, SimpleNamespace] = {}
        monkeypatch.setattr(job_service, "insert_job_if_absent", self.insert)
        monkeypatch.setattr(job_service, "get_job_by_idempotency_key",
                            lambda session, key: self.by_key.get(key))
        monkeypatch.setattr(job_service, "get_job_by_public_id", self.by_public_id)
        monkeypatch.setattr(workflow_jobs, "get_job_by_public_id", self.by_public_id)

    def insert(self, session, *, idempotency_key, job_type, payload):
        if idempotency_key in self.by_key:
            return None
        row = SimpleNamespace(public_id=uuid.uuid4(), job_type=job_type, payload=payload,
                              status="QUEUED", created_at=datetime.now(UTC), started_at=None,
                              completed_at=None, error_code=None, result=None)
        self.by_key[idempotency_key] = row
        return row

    def by_public_id(self, session, public_id, job_type=None):
        return next((row for row in self.by_key.values() if row.public_id == public_id
                     and (job_type is None or row.job_type == job_type)), None)

    def finish(self, job_id, status="SUCCEEDED", error_code=None):
        row = self.by_public_id(None, uuid.UUID(job_id))
        row.status, row.error_code = status, error_code
        row.started_at = row.completed_at = datetime.now(UTC)
        row.result = RESULT if status == "SUCCEEDED" else None


class FakeSession:
    def commit(self):
        pass

    def rollback(self):
        pass


class RobotClient:
    """What the XAML does. Records every request so tests can check what was sent."""

    def __init__(self, client):
        self.client, self.sent = client, []
        self.run_id = self.screenshot_id = self.claim = None

    def request(self, method, path, *, claim=True, headers=None, **kwargs):
        merged = {**ROBOT_AUTH, **(headers or {})}
        if claim and self.claim:
            merged["X-Workflow-Claim-Token"] = self.claim
        response = self.client.request(method, path, headers=merged, **kwargs)
        self.sent.append(SimpleNamespace(method=method, path=path, headers=merged,
                                         body=kwargs.get("json", kwargs.get("content"))))
        return response

    # ClaimRun.xaml
    def claim_run(self, run_id=None):
        path = f"{RUNS}/{run_id}/claim" if run_id else f"{RUNS}/claim-next"
        response = self.request("POST", path, claim=False, json={"robot_id": "robot-pc-1"})
        if response.status_code == 200:
            body = response.json()
            self.run_id, self.claim = body["run"]["run_id"], body["claim_token"]
            self.screenshot_id = body["run"]["screenshot_id"]
        return response

    # ExtractForRun.xaml
    def extract(self):
        self.request("POST", f"{RUNS}/{self.run_id}/stage", json={"status": "EXTRACTING"})
        vision = self.request("POST", f"/api/v1/screenshots/{self.screenshot_id}/extraction",
                              claim=False)
        if vision.status_code == 200:
            body = vision.json()
            record = {"status": "SUCCEEDED", "candidate": body["candidate"],
                      "provider": body["provider"], "model": body["model"],
                      "prompt_version": body["prompt_version"]}
        else:
            record = {"status": "FAILED", "failure_code": vision.json()["error"]["code"]}
        return vision, self.request("POST", f"{RUNS}/{self.run_id}/extraction", json=record)

    # WaitForConfirmation.xaml (one poll)
    def confirmation(self):
        return self.request("GET", f"{RUNS}/{self.run_id}/confirmation")

    # SubmitConfirmedJob.xaml
    def submit(self, confirmation):
        # The body text and the key are forwarded exactly as received.
        body = json.dumps(confirmation["analysis_job_request"])
        return self.request("POST", "/api/v1/analysis-jobs", claim=False, content=body,
                            headers={"Idempotency-Key": confirmation["idempotency_key"],
                                     "Content-Type": "application/json"})

    def link(self, job_id):
        return self.request("POST", f"{RUNS}/{self.run_id}/analysis-job",
                            json={"analysis_job_id": job_id})

    # MonitorJobForRun.xaml (one poll)
    def job_status(self, job_id):
        return self.request("GET", f"/api/v1/analysis-jobs/{job_id}", claim=False)

    def stage(self, status):
        return self.request("POST", f"{RUNS}/{self.run_id}/stage", json={"status": status})

    # CompleteRun.xaml (technical-only integration report)
    def report(self):
        return self.request("POST", f"{RUNS}/{self.run_id}/report", json={})

    # WorkflowRun.xaml catch
    def fail(self, code, message):
        return self.request("POST", f"{RUNS}/{self.run_id}/fail",
                            json={"error_code": code, "error_message": message})


def png() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (32, 24), (10, 20, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def world(tmp_path, monkeypatch):
    shots, runs = tmp_path / "screenshots", tmp_path / "workflow-runs"
    shots.mkdir()
    runs.mkdir()
    data = png()
    stored = open_store(str(shots)).save(data, validate_image(data, max_pixels=10_000))
    state = SimpleNamespace(screenshot_id=stored.screenshot_id, gemini=Gemini(),
                            jobs=JobTable(monkeypatch))
    state.settings = SimpleNamespace(
        SERVICE_TOKEN=SERVICE, ROBOT_SERVICE_TOKEN=SecretStr(ROBOT),
        SCREENSHOT_STORAGE_DIR=str(shots), WORKFLOW_RUN_STORAGE_DIR=str(runs),
        SCREENSHOT_MAX_BYTES=1024 * 1024, SCREENSHOT_MAX_PIXELS=1_000_000,
        GEMINI_ENABLED=True, GEMINI_API_KEY=SecretStr("dummy-gemini-key-0123456789"),
        GEMINI_MODEL="gemini-test-model", GEMINI_TIMEOUT_SECONDS=5.0,
        GEMINI_MAX_REQUESTS_PER_DAY=10)
    guard = VisionRequestGuard()
    app.dependency_overrides[get_settings] = lambda: state.settings
    app.dependency_overrides[get_db] = FakeSession
    app.dependency_overrides[screenshot_extraction.get_vision_guard] = lambda: guard
    app.dependency_overrides[screenshot_extraction.get_gemini_transport] = (
        lambda: httpx.MockTransport(state.gemini))
    state.client = TestClient(app)
    state.robot = RobotClient(state.client)
    yield state
    app.dependency_overrides.clear()


def website_creates_run(w):
    response = w.client.post(RUNS, json={"screenshot_id": w.screenshot_id},
                             headers={**WEB, "Idempotency-Key": f"web-{uuid.uuid4()}"})
    assert response.status_code == 201, response.text
    return response.json()["run_id"]


def website_confirms(w, run_id, market=MARKET):
    return w.client.post(f"{RUNS}/{run_id}/confirm", json=market, headers=WEB)


def run_status(w, run_id):
    return w.client.get(f"{RUNS}/{run_id}", headers=WEB).json()


def error_code(response):
    return response.json()["error"]["code"]


def to_confirmed(w, run_id=None):
    """Steps 1-6: claim, extract, website confirms, robot reads the confirmation."""
    run_id = run_id or website_creates_run(w)
    assert w.robot.claim_run(run_id).status_code == 200
    vision, stored = w.robot.extract()
    assert vision.status_code == 200 and stored.status_code == 200, stored.text
    assert website_confirms(w, run_id).status_code == 200
    confirmation = w.robot.confirmation()
    assert confirmation.status_code == 200
    return run_id, confirmation.json()


# --- the happy path, step by step -------------------------------------------------------------

def test_robot_contract_end_to_end(world):
    w, robot = world, world.robot
    run_id = website_creates_run(w)

    # 1-2. claim-next (empty in_RunId) returns the run, its screenshot_id and a claim token
    claimed = robot.claim_run()
    assert claimed.status_code == 200
    assert robot.run_id == run_id and robot.screenshot_id == w.screenshot_id
    assert claimed.json()["claim_header"] == "X-Workflow-Claim-Token"

    # 3-4. extraction with the robot token, candidate forwarded unchanged
    vision, stored = robot.extract()
    assert vision.status_code == 200 and w.gemini.calls == 1
    candidate = vision.json()["candidate"]
    assert {"is_complete", "confirmed"} <= set(candidate) and candidate["confirmed"] is False
    assert stored.status_code == 200, stored.text
    run = stored.json()
    assert run["status"] == "AWAITING_CONFIRMATION"
    assert run["extraction"]["candidate"]["interval"] == "4h"
    assert run["extraction"]["provider"] == "gemini"

    # the robot cannot read a confirmation that does not exist yet
    pending = robot.confirmation().json()
    assert pending["confirmation_status"] == "PENDING" and pending["analysis_job_request"] is None

    # 5. the website corrects the interval (4h -> 1h) and confirms with the service role
    assert website_confirms(w, run_id).status_code == 200

    # 6. the robot reads the exact body and key
    confirmation = robot.confirmation().json()
    assert confirmation["confirmation_status"] == "CONFIRMED"
    request = confirmation["analysis_job_request"]
    assert request["screenshot_id"] == w.screenshot_id
    assert {k: request[k] for k in MARKET} == MARKET
    assert confirmation["analysis_job_request"]["interval"] == "1h"
    assert confirmation["idempotency_key"] == f"workflow-run:{run_id}"

    # 7. submit with that body and key, unchanged
    submitted = robot.submit(confirmation)
    assert submitted.status_code == 202, submitted.text
    job_id = submitted.json()["job_id"]
    row = w.jobs.by_key[f"workflow-run:{run_id}"]
    assert row.payload["interval"] == "1h" and row.payload["screenshot_id"] == w.screenshot_id

    # 8. link
    linked = robot.link(job_id)
    assert linked.status_code == 200, linked.text
    assert linked.json()["status"] == "ANALYSIS_SUBMITTED"

    # 9. monitor: QUEUED, then the "worker" finishes it
    assert robot.job_status(job_id).json()["status"] == "QUEUED"
    assert robot.stage("ANALYSIS_RUNNING").status_code == 200
    w.jobs.finish(job_id)
    assert robot.job_status(job_id).json()["status"] == "SUCCEEDED"
    assert robot.stage("COLLECTING_INTELLIGENCE").status_code == 200

    # 10. technical-only report through the workflow-run contract
    reported = robot.report()
    assert reported.status_code == 201, reported.text
    report = reported.json()
    assert report["technical_analysis"]["result"] == RESULT
    for name in SECTION_NAMES:
        section = report[name]
        assert section["status"] == "unavailable" and section["queried"] is False
        assert section["facts"] == [] and section["sources"] == []
        assert section["limitations"] == [NOT_COLLECTED]
    assert run_status(w, run_id)["status"] == "COMPLETED"
    assert w.client.get(f"{RUNS}/{run_id}/report", headers=WEB).json() == report

    # the robot used only its own token, never uploaded, and created exactly one job
    assert all(SERVICE not in json.dumps(r.headers) for r in robot.sent)
    assert not any(r.path == "/api/v1/screenshots" for r in robot.sent)
    assert len(w.jobs.by_key) == 1
    assert not any(r.body and robot.claim in json.dumps(r.body) for r in robot.sent)


def test_extraction_failure_is_recorded_without_inventing_a_candidate(world):
    w = world
    w.gemini.status = 503
    run_id = website_creates_run(w)
    w.robot.claim_run(run_id)
    vision, stored = w.robot.extract()
    assert vision.status_code >= 500
    assert stored.status_code == 200, stored.text
    run = stored.json()
    assert run["status"] == "AWAITING_CONFIRMATION"
    assert run["extraction_status"] == "FAILED" and run["extraction"]["candidate"] is None
    # the website can still enter the market manually and the flow continues
    assert website_confirms(w, run_id).status_code == 200


def test_forwarded_candidate_cannot_claim_to_be_confirmed(world):
    w = world
    run_id = website_creates_run(w)
    w.robot.claim_run(run_id)
    vision = w.robot.request("POST", f"/api/v1/screenshots/{w.screenshot_id}/extraction",
                             claim=False).json()
    forged = {"status": "SUCCEEDED", "candidate": {**vision["candidate"], "confirmed": True}}
    response = w.robot.request("POST", f"{RUNS}/{run_id}/extraction", json=forged)
    assert response.status_code == 422
    assert run_status(w, run_id)["status"] == "CLAIMED"


# --- cancellation, timeout, duplicate claim, invalid transitions -----------------------------

def test_cancellation_while_waiting_stops_the_robot_without_a_job(world):
    w = world
    run_id = website_creates_run(w)
    w.robot.claim_run(run_id)
    w.robot.extract()
    assert w.client.post(f"{RUNS}/{run_id}/cancel", headers=WEB).status_code == 200
    confirmation = w.robot.confirmation()
    assert confirmation.status_code == 200
    body = confirmation.json()
    assert body["status"] == "CANCELLED" and body["analysis_job_request"] is None
    # nothing the robot may still try changes the run, and no job exists
    assert w.robot.stage("ANALYSIS_RUNNING").status_code == 409
    assert error_code(w.robot.fail("robot_stopped", "x")) == "invalid_workflow_transition"
    assert run_status(w, run_id)["status"] == "CANCELLED"
    assert w.jobs.by_key == {}


def test_cancellation_after_submission_is_reported_to_the_robot(world):
    w = world
    run_id, confirmation = to_confirmed(w)
    job_id = w.robot.submit(confirmation).json()["job_id"]
    assert w.robot.link(job_id).status_code == 200
    assert w.client.post(f"{RUNS}/{run_id}/cancel", headers=WEB).status_code == 200
    w.jobs.finish(job_id)
    assert error_code(w.robot.stage("COLLECTING_INTELLIGENCE")) == "invalid_workflow_transition"
    assert error_code(w.robot.report()) == "invalid_workflow_transition"
    assert run_status(w, run_id)["status"] == "CANCELLED"


def test_confirmation_timeout_fails_the_run_and_blocks_a_late_confirmation(world):
    w = world
    run_id = website_creates_run(w)
    w.robot.claim_run(run_id)
    w.robot.extract()
    for _ in range(3):  # bounded polling, never confirmed
        assert w.robot.confirmation().json()["confirmation_status"] == "PENDING"
    failed = w.robot.fail("confirmation_timeout", "No confirmation within 900 seconds")
    assert failed.status_code == 200 and failed.json()["status"] == "FAILED"
    assert failed.json()["error_code"] == "confirmation_timeout"
    assert error_code(website_confirms(w, run_id)) == "invalid_workflow_transition"
    assert w.jobs.by_key == {}


def test_job_monitor_timeout_fails_the_run_without_a_second_job(world):
    w = world
    run_id, confirmation = to_confirmed(w)
    job_id = w.robot.submit(confirmation).json()["job_id"]
    w.robot.link(job_id)
    for _ in range(3):
        assert w.robot.job_status(job_id).json()["status"] == "QUEUED"
    assert w.robot.fail("analysis_timeout", "Job still QUEUED after 600 seconds").status_code \
        == 200
    assert run_status(w, run_id)["status"] == "FAILED"
    assert len(w.jobs.by_key) == 1


def test_failed_job_is_reported_as_a_failed_run(world):
    w = world
    run_id, confirmation = to_confirmed(w)
    job_id = w.robot.submit(confirmation).json()["job_id"]
    w.robot.link(job_id)
    w.jobs.finish(job_id, status="FAILED", error_code="insufficient_candles")
    assert w.robot.job_status(job_id).json()["error_code"] == "insufficient_candles"
    assert error_code(w.robot.stage("COLLECTING_INTELLIGENCE")) == "analysis_job_state_mismatch"
    assert w.robot.fail("analysis_failed", "insufficient_candles").json()["status"] == "FAILED"


def test_duplicate_claims(world):
    w = world
    run_id = website_creates_run(w)
    first = w.robot.claim_run(run_id)
    assert first.status_code == 200
    second_robot = RobotClient(w.client)
    again = second_robot.claim_run(run_id)
    assert again.status_code == 409 and error_code(again) == "invalid_workflow_transition"
    assert "claim_token" not in again.text and second_robot.claim is None
    assert second_robot.claim_run().status_code == 204  # nothing else pending
    # the first robot's token still works
    assert w.robot.confirmation().status_code == 200


@pytest.mark.parametrize("step", ["link", "stage", "report"])
def test_out_of_order_robot_calls_are_rejected(world, step):
    w = world
    run_id = website_creates_run(w)
    w.robot.claim_run(run_id)
    w.robot.extract()  # AWAITING_CONFIRMATION
    response = {"link": lambda: w.robot.link(str(uuid.uuid4())),
                "stage": lambda: w.robot.stage("COLLECTING_INTELLIGENCE"),
                "report": w.robot.report}[step]()
    assert response.status_code in (404, 409), response.text
    assert run_status(w, run_id)["status"] == "AWAITING_CONFIRMATION"


def test_submitting_before_confirmation_is_impossible_for_the_robot(world):
    w = world
    run_id = website_creates_run(w)
    w.robot.claim_run(run_id)
    w.robot.extract()
    body = w.robot.confirmation().json()
    assert body["analysis_job_request"] is None  # nothing to submit
    # and the robot cannot confirm on the website's behalf
    response = w.client.post(f"{RUNS}/{run_id}/confirm", json=MARKET, headers=ROBOT_AUTH)
    assert response.status_code == 401


# --- failure recovery: never a second job ------------------------------------------------------

def test_resubmission_after_a_lost_response_replays_the_same_job(world):
    w = world
    run_id, confirmation = to_confirmed(w)
    first = w.robot.submit(confirmation)
    replay = w.robot.submit(confirmation)  # e.g. the first response never arrived
    assert first.status_code == 202 and replay.status_code == 200
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json()["job_id"] == first.json()["job_id"]
    assert len(w.jobs.by_key) == 1
    assert w.robot.link(replay.json()["job_id"]).status_code == 200


def test_relinking_after_a_lost_link_response_is_rejected_harmlessly(world):
    w = world
    run_id, confirmation = to_confirmed(w)
    job_id = w.robot.submit(confirmation).json()["job_id"]
    assert w.robot.link(job_id).status_code == 200
    again = w.robot.link(job_id)
    assert again.status_code == 409 and error_code(again) == "invalid_workflow_transition"
    # the robot recovers by reading the run: the job is already linked
    assert w.robot.request("GET", f"{RUNS}/{run_id}", claim=False).json()["analysis_job_id"] \
        == job_id
    assert len(w.jobs.by_key) == 1


def test_a_modified_body_is_never_linked(world):
    """A robot that edits the body cannot attach that job, and cannot reuse the key."""
    w = world
    run_id, confirmation = to_confirmed(w)
    tampered = {**confirmation,
                "analysis_job_request": {**confirmation["analysis_job_request"],
                                         "interval": "4h"}}
    job_id = w.robot.submit(tampered).json()["job_id"]
    mismatch = w.robot.link(job_id)
    assert mismatch.status_code == 409 and error_code(mismatch) == "analysis_job_mismatch"
    assert run_status(w, run_id)["status"] == "CONFIRMED"
    # the run's key is now bound to the wrong body: the correct body conflicts (409),
    # so the XAML must stop and fail the run instead of inventing a new key
    conflict = w.robot.submit(confirmation)
    assert conflict.status_code == 409 and error_code(conflict) == "idempotency_conflict"
    assert len(w.jobs.by_key) == 1


def test_transient_monitor_errors_do_not_create_jobs(world, monkeypatch):
    w = world
    run_id, confirmation = to_confirmed(w)
    job_id = w.robot.submit(confirmation).json()["job_id"]
    w.robot.link(job_id)
    original = job_service.get_job_by_public_id

    def unavailable(*args, **kwargs):
        raise job_service.AnalysinError("database unavailable")
    monkeypatch.setattr(job_service, "get_job_by_public_id", unavailable)
    assert w.robot.job_status(job_id).status_code == 500
    monkeypatch.setattr(job_service, "get_job_by_public_id", original)
    w.jobs.finish(job_id)
    assert w.robot.job_status(job_id).json()["status"] == "SUCCEEDED"
    assert w.robot.stage("COLLECTING_INTELLIGENCE").status_code == 200
    assert w.robot.report().status_code == 201
    assert len(w.jobs.by_key) == 1


def test_report_cannot_be_posted_twice(world):
    w = world
    run_id, confirmation = to_confirmed(w)
    job_id = w.robot.submit(confirmation).json()["job_id"]
    w.robot.link(job_id)
    w.jobs.finish(job_id)
    w.robot.stage("COLLECTING_INTELLIGENCE")
    assert w.robot.report().status_code == 201
    again = w.robot.report()
    assert again.status_code == 409
    assert run_status(w, run_id)["status"] == "COMPLETED"


# --- authentication failures the XAML handles explicitly --------------------------------------

def test_status_codes_the_robot_must_handle(world):
    w = world
    run_id = website_creates_run(w)
    w.robot.claim_run(run_id)
    # 401: wrong robot token
    bad = w.client.get(f"{RUNS}/{run_id}/confirmation",
                       headers={"Authorization": "Bearer wrong",
                                "X-Workflow-Claim-Token": w.robot.claim})
    assert bad.status_code == 401 and error_code(bad) == "unauthorized"
    # 403: missing or wrong claim token
    forbidden = w.client.get(f"{RUNS}/{run_id}/confirmation", headers=ROBOT_AUTH)
    assert forbidden.status_code == 403 and error_code(forbidden) == "workflow_run_claim_invalid"
    # 503: robot auth not configured
    w.settings.ROBOT_SERVICE_TOKEN = None
    unconfigured = w.robot.confirmation()
    assert unconfigured.status_code == 503 and error_code(unconfigured) == \
        "robot_auth_not_configured"
