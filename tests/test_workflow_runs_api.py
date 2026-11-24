"""/api/v1/workflow-runs over HTTP (offline: tmp_path storage, fake job gateway, no DB)."""

import json
import uuid
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import SecretStr

from backend.api.v1 import workflow_runs as api
from backend.core.config import get_settings
from backend.jobs.payload import AnalysisJobRequest, canonical_payload
from backend.jobs.policy import JobStatus
from backend.main import app
from backend.screenshots.storage import open_store
from backend.screenshots.validation import validate_image

from test_workflow_runs import RESULT, T0, Jobs

SERVICE = "service-token-not-a-secret"
ROBOT = "robot-token-not-a-secret"
WEB = {"Authorization": f"Bearer {SERVICE}"}
BOT = {"Authorization": f"Bearer {ROBOT}"}
MARKET = {"exchange": "BINANCE", "market_type": "SPOT", "symbol": "BTCUSDT", "interval": "1h"}
CANDIDATE = {"exchange": "BINANCE", "market_type": "SPOT", "symbol": "BTCUSDT", "base": "BTC",
             "quote": "USDT", "interval": "1h", "confidence": {"symbol": 1.0}, "issues": []}


def png(color=(10, 20, 30)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (32, 24), color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def harness(tmp_path):
    shots, runs = tmp_path / "screenshots", tmp_path / "workflow-runs"
    shots.mkdir()
    runs.mkdir()
    data = png()
    stored = open_store(str(shots)).save(data, validate_image(data, max_pixels=10_000))
    state = SimpleNamespace(jobs=Jobs(), screenshot_id=stored.screenshot_id, runs=runs)
    state.settings = SimpleNamespace(
        SERVICE_TOKEN=SERVICE, ROBOT_SERVICE_TOKEN=SecretStr(ROBOT), GEMINI_API_KEY=None,
        SCREENSHOT_STORAGE_DIR=str(shots), WORKFLOW_RUN_STORAGE_DIR=str(runs))
    app.dependency_overrides[get_settings] = lambda: state.settings
    app.dependency_overrides[api.get_job_gateway] = lambda: state.jobs
    state.client = TestClient(app)
    yield state
    app.dependency_overrides.clear()


def error_of(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()["error"]
    assert set(body) == {"code", "message", "request_id", "details"}
    assert body["code"] == code
    return body


def create(h, **headers):
    return h.client.post("/api/v1/workflow-runs", json={"screenshot_id": h.screenshot_id},
                         headers={**WEB, **headers})


def claimed(h):
    run_id = create(h).json()["run_id"]
    claim = h.client.post(f"/api/v1/workflow-runs/{run_id}/claim", json={"robot_id": "pc-1"},
                          headers=BOT)
    assert claim.status_code == 200, claim.text
    return run_id, {**BOT, "X-Workflow-Claim-Token": claim.json()["claim_token"]}


def confirmed(h):
    run_id, robot = claimed(h)
    r = h.client.post(f"/api/v1/workflow-runs/{run_id}/extraction",
                      json={"status": "SUCCEEDED", "candidate": CANDIDATE, "provider": "gemini",
                            "model": "gemini-test", "prompt_version": "chart-extraction-v1"},
                      headers=robot)
    assert r.status_code == 200, r.text
    r = h.client.post(f"/api/v1/workflow-runs/{run_id}/confirm", json=MARKET, headers=WEB)
    assert r.status_code == 200, r.text
    return run_id, robot


def collecting(h):
    run_id, robot = confirmed(h)
    body = h.client.get(f"/api/v1/workflow-runs/{run_id}/confirmation",
                        headers=robot).json()["analysis_job_request"]
    job_id = h.jobs.add(canonical_payload(AnalysisJobRequest(**body)), status=JobStatus.SUCCEEDED,
                        result=RESULT, completed_at=T0)
    r = h.client.post(f"/api/v1/workflow-runs/{run_id}/analysis-job",
                      json={"analysis_job_id": job_id}, headers=robot)
    assert r.status_code == 200, r.text
    r = h.client.post(f"/api/v1/workflow-runs/{run_id}/stage",
                      json={"status": "COLLECTING_INTELLIGENCE"}, headers=robot)
    assert r.status_code == 200, r.text
    return run_id, robot, job_id


def interpretation(job_id):
    return {"job_id": job_id,
            "market": {"exchange": "BINANCE", "market_type": "SPOT", "symbol": "BTCUSDT",
                       "interval": "1h", "as_of": "2026-11-21T12:00:00Z", "candle_count": 300},
            "evidence": {"source": "analysis_job_result", "facts": [], "known_gaps": [],
                         "parameters": {}},
            "interpretation": {"source": "language_model", "summary": "Thin evidence.",
                               "interpretations": [{"statement": "s", "supporting_fact_ids": ["F1"],
                                                    "confidence": "low"}], "scenarios": []},
            "uncertainties": ["u"], "missing_evidence": [],
            "metadata": {"provider": "gemini", "model": "gemini-test",
                         "prompt_version": "interpretation-v1", "schema_sha256": "0" * 64,
                         "evidence_sha256": "1" * 64, "response_version": 1,
                         "generated_at": "2026-11-21T12:05:00Z", "cached": False}}


# --- happy path ----------------------------------------------------------------------------

def test_full_workflow_over_http(harness):
    h = harness
    created = create(h)
    assert created.status_code == 201
    run = created.json()
    assert run["status"] == "PENDING" and run["claimed"] is False
    assert created.headers["Location"] == f"/api/v1/workflow-runs/{run['run_id']}"
    run_id, robot = run["run_id"], None

    claim = h.client.post(f"/api/v1/workflow-runs/{run_id}/claim", json={"robot_id": "pc-1"},
                          headers=BOT).json()
    assert claim["claim_header"] == "X-Workflow-Claim-Token" and claim["run"]["claimed"]
    robot = {**BOT, "X-Workflow-Claim-Token": claim["claim_token"]}
    assert h.client.post(f"/api/v1/workflow-runs/{run_id}/stage", json={"status": "EXTRACTING"},
                         headers=robot).json()["status"] == "EXTRACTING"
    h.client.post(f"/api/v1/workflow-runs/{run_id}/extraction",
                  json={"status": "SUCCEEDED", "candidate": CANDIDATE}, headers=robot)

    pending = h.client.get(f"/api/v1/workflow-runs/{run_id}/confirmation", headers=robot).json()
    assert pending["confirmation_status"] == "PENDING" and pending["analysis_job_request"] is None
    web_view = h.client.get(f"/api/v1/workflow-runs/{run_id}", headers=WEB).json()
    assert web_view["status"] == "AWAITING_CONFIRMATION"
    assert web_view["extraction"]["candidate"]["symbol"] == "BTCUSDT"

    h.client.post(f"/api/v1/workflow-runs/{run_id}/confirm", json={**MARKET, "lookback": 200},
                  headers=WEB)
    ready = h.client.get(f"/api/v1/workflow-runs/{run_id}/confirmation", headers=robot).json()
    assert ready["confirmation_status"] == "CONFIRMED"
    assert ready["idempotency_key"] == f"workflow-run:{run_id}"
    job_body = ready["analysis_job_request"]
    assert job_body["screenshot_id"] == h.screenshot_id and job_body["lookback"] == 200
    job_id = h.jobs.add(canonical_payload(AnalysisJobRequest(**job_body)))

    assert h.client.post(f"/api/v1/workflow-runs/{run_id}/analysis-job",
                         json={"analysis_job_id": job_id},
                         headers=robot).json()["analysis_status"] == "QUEUED"
    h.jobs.set(job_id, status=JobStatus.RUNNING)
    h.client.post(f"/api/v1/workflow-runs/{run_id}/stage", json={"status": "ANALYSIS_RUNNING"},
                  headers=robot)
    h.jobs.set(job_id, status=JobStatus.SUCCEEDED, result=RESULT, completed_at=T0)
    h.client.post(f"/api/v1/workflow-runs/{run_id}/stage",
                  json={"status": "COLLECTING_INTELLIGENCE"}, headers=robot)
    h.client.post(f"/api/v1/workflow-runs/{run_id}/stage", json={"status": "INTERPRETING"},
                  headers=robot)
    news = {"status": "available", "queried": True, "collected_at": "2026-11-21T12:03:00Z",
            "sources": [{"id": "S1", "title": "Example", "url": "https://example.org/n",
                         "retrieved_at": "2026-11-21T12:03:00Z"}],
            "facts": [{"id": "N1", "statement": "An article was published.",
                       "source_ids": ["S1"]}]}
    # Phase 2B: the robot cannot supply intelligence; the backend collects it itself.
    refused = h.client.post(f"/api/v1/workflow-runs/{run_id}/report", headers=robot,
                            json={"news_intelligence": news})
    error_of(refused, 422, "robot_intelligence_not_accepted")
    posted = h.client.post(f"/api/v1/workflow-runs/{run_id}/report", headers=robot, json={
        "ai_interpretation": {"status": "available", "queried": True, "provider": "gemini",
                              "model": "gemini-test", "prompt_version": "interpretation-v1",
                              "generated_at": "2026-11-21T12:05:00Z",
                              "interpretation": interpretation(job_id)}})
    assert posted.status_code == 201, posted.text

    final = h.client.get(f"/api/v1/workflow-runs/{run_id}", headers=WEB).json()
    assert final["status"] == "COMPLETED" and final["report_status"] == "AVAILABLE"
    report = h.client.get(f"/api/v1/workflow-runs/{run_id}/report", headers=WEB)
    assert report.status_code == 200
    body = report.json()
    assert body["report_schema_version"] == 1 and body == posted.json()
    assert body["technical_analysis"]["result"] == RESULT
    assert body["data_availability"] == {
        "technical_analysis": "available", "project_intelligence": "unavailable",
        "x_intelligence": "unavailable", "news_intelligence": "unavailable",
        "geopolitical_intelligence": "unavailable", "ai_interpretation": "available"}
    assert body["sources"] == []  # no collection was triggered: technical-only, not collected
    assert body["news_intelligence"]["limitations"] == ["Not collected in this workflow run."]
    assert body["x_intelligence"]["queried"] is False


def test_idempotent_creation_over_http(harness):
    first = create(harness, **{"Idempotency-Key": "web-123"})
    again = create(harness, **{"Idempotency-Key": "web-123"})
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.headers["Idempotent-Replayed"] == "true"
    assert first.json()["run_id"] == again.json()["run_id"]
    error_of(create(harness, **{"Idempotency-Key": "bad key!"}), 422, "invalid_idempotency_key")


# --- roles and authentication --------------------------------------------------------------

def test_website_token_cannot_act_as_the_robot(harness):
    run_id = create(harness).json()["run_id"]
    c = harness.client
    for method, path, body in (
            ("post", f"/api/v1/workflow-runs/{run_id}/claim", {"robot_id": "x"}),
            ("post", "/api/v1/workflow-runs/claim-next", {"robot_id": "x"}),
            ("post", f"/api/v1/workflow-runs/{run_id}/report", {}),
            ("post", f"/api/v1/workflow-runs/{run_id}/stage", {"status": "EXTRACTING"}),
            ("post", f"/api/v1/workflow-runs/{run_id}/fail", {"error_code": "x"})):
        error_of(getattr(c, method)(path, json=body, headers=WEB), 401, "unauthorized")
    assert c.get(f"/api/v1/workflow-runs/{run_id}", headers=WEB).json()["status"] == "PENDING"


def test_robot_token_cannot_act_as_the_website(harness):
    run_id, _ = claimed(harness)
    c = harness.client
    error_of(c.post("/api/v1/workflow-runs", json={"screenshot_id": harness.screenshot_id},
                    headers=BOT), 401, "unauthorized")
    error_of(c.post(f"/api/v1/workflow-runs/{run_id}/confirm", json=MARKET, headers=BOT),
             401, "unauthorized")
    error_of(c.post(f"/api/v1/workflow-runs/{run_id}/cancel", headers=BOT), 401, "unauthorized")
    assert c.get(f"/api/v1/workflow-runs/{run_id}", headers=BOT).status_code == 200
    error_of(c.get(f"/api/v1/workflow-runs/{run_id}"), 401, "unauthorized")


@pytest.mark.parametrize("robot_token", [None, SecretStr(""), SecretStr(SERVICE)])
def test_robot_endpoints_fail_closed_when_robot_auth_is_unusable(harness, robot_token):
    harness.settings.ROBOT_SERVICE_TOKEN = robot_token
    run_id = create(harness).json()["run_id"]
    error_of(harness.client.post(f"/api/v1/workflow-runs/{run_id}/claim",
                                 json={"robot_id": "x"}, headers=WEB),
             503, "robot_auth_not_configured")
    assert harness.client.get(f"/api/v1/workflow-runs/{run_id}", headers=WEB).status_code == 200


def test_robot_writes_need_the_claim_header(harness):
    run_id, robot = claimed(harness)
    for headers in (BOT, {**BOT, "X-Workflow-Claim-Token": "wrong"}):
        error_of(harness.client.post(f"/api/v1/workflow-runs/{run_id}/extraction", headers=headers,
                                     json={"status": "FAILED", "failure_code": "vision_timeout"}),
                 403, "workflow_run_claim_invalid")
        error_of(harness.client.get(f"/api/v1/workflow-runs/{run_id}/confirmation",
                                    headers=headers), 403, "workflow_run_claim_invalid")


def test_claim_token_hash_is_never_returned(harness):
    run_id, robot = claimed(harness)
    text = harness.client.get(f"/api/v1/workflow-runs/{run_id}", headers=WEB).text
    assert "claim_token" not in text and robot["X-Workflow-Claim-Token"] not in text


# --- validation and errors -----------------------------------------------------------------

def test_creation_requires_a_stored_screenshot(harness):
    c = harness.client
    error_of(c.post("/api/v1/workflow-runs", json={"screenshot_id": "c" * 64}, headers=WEB),
             404, "screenshot_not_found")
    error_of(c.post("/api/v1/workflow-runs", json={"screenshot_id": "C" * 64}, headers=WEB),
             422, "invalid_request")
    error_of(c.post("/api/v1/workflow-runs", json={"screenshot_id": "c" * 64, "x": 1},
                    headers=WEB), 422, "invalid_request")


def test_unknown_and_malformed_run_ids(harness):
    c = harness.client
    error_of(c.get(f"/api/v1/workflow-runs/{uuid.uuid4()}", headers=WEB),
             404, "workflow_run_not_found")
    error_of(c.get("/api/v1/workflow-runs/not-a-uuid", headers=WEB),
             422, "invalid_workflow_run_id")
    error_of(c.post(f"/api/v1/workflow-runs/{uuid.uuid4()}/claim", json={"robot_id": "x"},
                    headers=BOT), 404, "workflow_run_not_found")


def test_confirmation_cannot_be_overwritten(harness):
    run_id, robot = confirmed(harness)
    c = harness.client
    error_of(c.post(f"/api/v1/workflow-runs/{run_id}/confirm",
                    json={**MARKET, "symbol": "ETHUSDT"}, headers=WEB),
             409, "workflow_run_already_confirmed")
    error_of(c.post(f"/api/v1/workflow-runs/{run_id}/extraction",
                    json={"status": "SUCCEEDED", "candidate": {**CANDIDATE, "symbol": "ETHUSDT"}},
                    headers=robot), 409, "workflow_extraction_already_recorded")
    confirmation = c.get(f"/api/v1/workflow-runs/{run_id}/confirmation", headers=robot).json()
    assert confirmation["confirmed_metadata"]["symbol"] == "BTCUSDT"


def test_confirmation_is_validated(harness):
    run_id, robot = claimed(harness)
    c = harness.client
    error_of(c.post(f"/api/v1/workflow-runs/{run_id}/confirm", json=MARKET, headers=WEB),
             409, "invalid_workflow_transition")  # nothing extracted yet
    c.post(f"/api/v1/workflow-runs/{run_id}/extraction",
           json={"status": "FAILED", "failure_code": "vision_timeout"}, headers=robot)
    for bad in ({**MARKET, "exchange": "BITSTAMP"}, {**MARKET, "symbol": "btcusdt"},
                {**MARKET, "interval": "7m"}, {**MARKET, "market_type": "FUTURES"},
                {**MARKET, "lookback": 5}):
        error_of(c.post(f"/api/v1/workflow-runs/{run_id}/confirm", json=bad, headers=WEB),
                 422, "invalid_request")
    assert c.post(f"/api/v1/workflow-runs/{run_id}/confirm", json=MARKET,
                  headers=WEB).status_code == 200


def test_extraction_body_is_consistent(harness):
    run_id, robot = claimed(harness)
    for bad in ({"status": "SUCCEEDED"}, {"status": "FAILED"},
                {"status": "FAILED", "failure_code": "x", "candidate": CANDIDATE},
                {"status": "SUCCEEDED", "candidate": {**CANDIDATE, "confidence": {"symbol": 2}}}):
        error_of(harness.client.post(f"/api/v1/workflow-runs/{run_id}/extraction", json=bad,
                                     headers=robot), 422, "invalid_request")


def test_invalid_stage_transition_is_rejected_with_details(harness):
    run_id, robot = claimed(harness)
    body = error_of(harness.client.post(f"/api/v1/workflow-runs/{run_id}/stage",
                                        json={"status": "INTERPRETING"}, headers=robot),
                    409, "invalid_workflow_transition")
    assert body["details"] == [{"from": "CLAIMED", "to": "INTERPRETING"}]
    error_of(harness.client.post(f"/api/v1/workflow-runs/{run_id}/stage",
                                 json={"status": "COMPLETED"}, headers=robot),
             422, "invalid_request")


def test_linking_a_mismatching_job_is_refused(harness):
    run_id, robot = confirmed(harness)
    job_id = harness.jobs.add(canonical_payload(AnalysisJobRequest(**MARKET)))
    error_of(harness.client.post(f"/api/v1/workflow-runs/{run_id}/analysis-job",
                                 json={"analysis_job_id": job_id}, headers=robot),
             409, "analysis_job_mismatch")  # no screenshot_id in that job
    error_of(harness.client.post(f"/api/v1/workflow-runs/{run_id}/analysis-job",
                                 json={"analysis_job_id": str(uuid.uuid4())}, headers=robot),
             404, "job_not_found")


def test_report_not_ready_and_wrong_interpretation(harness):
    run_id, robot, job_id = collecting(harness)
    c = harness.client
    error_of(c.get(f"/api/v1/workflow-runs/{run_id}/report", headers=WEB),
             409, "workflow_report_not_ready")
    other = interpretation(str(uuid.uuid4()))
    section = {"status": "available", "queried": True, "provider": "gemini", "model": "m",
               "prompt_version": "interpretation-v1", "generated_at": "2026-11-21T12:05:00Z"}
    error_of(c.post(f"/api/v1/workflow-runs/{run_id}/report", headers=robot,
                    json={"ai_interpretation": {**section, "interpretation": other}}),
             422, "validation_error")
    error_of(c.post(f"/api/v1/workflow-runs/{run_id}/report", headers=robot,
                    json={"ai_interpretation": {**section, "interpretation": {"x": 1}}}),
             422, "validation_error")
    error_of(c.post(f"/api/v1/workflow-runs/{run_id}/report", headers=robot,
                    json={"news_intelligence": {"status": "available"}}), 422, "invalid_request")
    assert c.post(f"/api/v1/workflow-runs/{run_id}/report", headers=robot,
                  json={}).status_code == 201
    error_of(c.post(f"/api/v1/workflow-runs/{run_id}/report", headers=robot, json={}),
             409, "invalid_workflow_transition")


def test_fail_redacts_secrets_and_cancel_after_failure_is_rejected(harness):
    run_id, robot = claimed(harness)
    r = harness.client.post(f"/api/v1/workflow-runs/{run_id}/fail", headers=robot,
                            json={"error_code": "robot_error",
                                  "error_message": f"token {SERVICE} and {ROBOT}\nleaked"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "FAILED" and body["error_code"] == "robot_error"
    assert SERVICE not in r.text and ROBOT not in r.text and "\n" not in body["error_message"]
    error_of(harness.client.post(f"/api/v1/workflow-runs/{run_id}/cancel", headers=WEB),
             409, "invalid_workflow_transition")
    error_of(harness.client.post(f"/api/v1/workflow-runs/{run_id}/fail", headers=robot,
                                 json={"error_code": "Bad Code"}), 422, "invalid_request")


def test_claim_next(harness):
    c = harness.client
    assert c.post("/api/v1/workflow-runs/claim-next", json={"robot_id": "pc-1"},
                  headers=BOT).status_code == 204
    run_id = create(harness).json()["run_id"]
    r = c.post("/api/v1/workflow-runs/claim-next", json={"robot_id": "pc-1"}, headers=BOT)
    assert r.status_code == 200 and r.json()["run"]["run_id"] == run_id
    assert r.json()["run"]["robot_id"] == "pc-1"


def test_storage_unavailable(harness, tmp_path):
    harness.settings.WORKFLOW_RUN_STORAGE_DIR = str(tmp_path / "missing")
    body = error_of(create(harness), 503, "workflow_storage_unavailable")
    assert str(tmp_path) not in json.dumps(body)


def test_corrupt_state_is_a_generic_500(harness):
    run_id = create(harness).json()["run_id"]
    (harness.runs / f"{run_id}.run.json").write_text("{not json")
    body = error_of(harness.client.get(f"/api/v1/workflow-runs/{run_id}", headers=WEB),
                    500, "internal_error")
    assert body["message"] == "Internal server error" and str(harness.runs) not in body["message"]


def test_openapi_documents_the_workflow_routes(harness):
    paths = harness.client.get("/openapi.json").json()["paths"]
    for path in ("/api/v1/workflow-runs", "/api/v1/workflow-runs/{run_id}",
                 "/api/v1/workflow-runs/{run_id}/report", "/api/v1/workflow-runs/claim-next"):
        assert path in paths
