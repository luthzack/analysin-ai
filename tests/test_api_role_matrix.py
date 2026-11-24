"""Who may call which /api/v1 endpoint: website (SERVICE_TOKEN) vs robot (ROBOT_SERVICE_TOKEN).

Offline: settings are a SimpleNamespace, and the first non-auth dependency of every
route (database session, workflow store, vision guard) is overridden to answer 418,
so a 418 proves the request got past authentication without touching anything real.
"""

import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr

from backend.api.v1 import screenshot_extraction, workflow_runs
from backend.core.config import get_settings
from backend.database.dependencies import get_db
from backend.main import app

from test_workflow_runs_api import BOT, MARKET, SERVICE, WEB, claimed, create, error_of
from test_workflow_runs_api import harness  # noqa: F401 - pytest fixture

ROBOT = BOT["Authorization"].removeprefix("Bearer ")
RUN = str(uuid.uuid4())
JOB = str(uuid.uuid4())
SHOT = "a" * 64

WEBSITE_ONLY = {
    ("POST", "/api/v1/screenshots"),
    ("GET", f"/api/v1/screenshots/{SHOT}"),
    ("POST", "/api/v1/workflow-runs"),
    ("GET", "/api/v1/workflow-runs"),
    ("POST", f"/api/v1/workflow-runs/{RUN}/confirm"),
    ("POST", f"/api/v1/workflow-runs/{RUN}/cancel"),
    ("GET", f"/api/v1/workflow-runs/{RUN}/report"),
}
SHARED = {
    ("POST", f"/api/v1/screenshots/{SHOT}/extraction"),
    ("POST", "/api/v1/analysis-jobs"),
    ("GET", f"/api/v1/analysis-jobs/{JOB}"),
    ("GET", f"/api/v1/analysis-jobs/{JOB}/result"),
    ("POST", f"/api/v1/analysis-jobs/{JOB}/interpretation"),
    ("GET", f"/api/v1/workflow-runs/{RUN}"),
}
ROBOT_ONLY = {
    ("POST", "/api/v1/workflow-runs/claim-next"),
    ("POST", f"/api/v1/workflow-runs/{RUN}/claim"),
    ("POST", f"/api/v1/workflow-runs/{RUN}/extraction"),
    ("GET", f"/api/v1/workflow-runs/{RUN}/confirmation"),
    ("POST", f"/api/v1/workflow-runs/{RUN}/analysis-job"),
    ("POST", f"/api/v1/workflow-runs/{RUN}/stage"),
    ("POST", f"/api/v1/workflow-runs/{RUN}/fail"),
    ("POST", f"/api/v1/workflow-runs/{RUN}/intelligence"),
    ("GET", f"/api/v1/workflow-runs/{RUN}/intelligence"),
    ("POST", f"/api/v1/workflow-runs/{RUN}/interpretation"),
    ("GET", f"/api/v1/workflow-runs/{RUN}/interpretation"),
    ("POST", f"/api/v1/workflow-runs/{RUN}/report"),
}
ALL = WEBSITE_ONLY | SHARED | ROBOT_ONLY
AUTH_CODES = {"unauthorized", "service_auth_not_configured", "robot_auth_not_configured"}


def _reached():
    raise HTTPException(status_code=418, detail="past authentication")


@pytest.fixture
def matrix(tmp_path):
    state = SimpleNamespace(settings=SimpleNamespace(
        SERVICE_TOKEN=SERVICE, ROBOT_SERVICE_TOKEN=SecretStr(ROBOT), GEMINI_API_KEY=None,
        SCREENSHOT_STORAGE_DIR=str(tmp_path / "missing"),
        WORKFLOW_RUN_STORAGE_DIR=str(tmp_path / "missing")))
    app.dependency_overrides[get_settings] = lambda: state.settings
    for dependency in (get_db, workflow_runs.get_workflow_store,
                       screenshot_extraction.get_vision_guard):
        app.dependency_overrides[dependency] = _reached
    state.client = TestClient(app)
    yield state
    app.dependency_overrides.clear()


def call(client, method, path, headers):
    return client.request(method, path, headers=headers, json={})


def passed_auth(response) -> bool:
    if response.status_code == 401:
        return False
    try:
        code = response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return True
    return code not in AUTH_CODES


def test_every_v1_route_is_classified():
    """A new /api/v1 route must be added to the matrix above (deny-by-review)."""
    def template(path):
        for value in (RUN, JOB, SHOT):
            path = path.replace(value, "X")
        return path
    declared = {(m, template(p)) for m, p in ALL}
    actual = {(method.upper(), re.sub(r"\{[^}]+\}", "X", path))
              for path, operations in app.openapi()["paths"].items()
              if path.startswith("/api/v1/") for method in operations}
    assert actual == declared


@pytest.mark.parametrize(("method", "path"), sorted(WEBSITE_ONLY | SHARED))
def test_service_token_reaches_website_and_shared_endpoints(matrix, method, path):
    assert passed_auth(call(matrix.client, method, path, WEB))


@pytest.mark.parametrize(("method", "path"), sorted(ROBOT_ONLY | SHARED))
def test_robot_token_reaches_robot_and_shared_endpoints(matrix, method, path):
    assert passed_auth(call(matrix.client, method, path, BOT))


@pytest.mark.parametrize(("method", "path"), sorted(WEBSITE_ONLY))
def test_robot_token_is_refused_by_website_only_endpoints(matrix, method, path):
    error_of(call(matrix.client, method, path, BOT), 401, "unauthorized")


@pytest.mark.parametrize(("method", "path"), sorted(ROBOT_ONLY))
def test_service_token_is_refused_by_robot_only_endpoints(matrix, method, path):
    error_of(call(matrix.client, method, path, WEB), 401, "unauthorized")


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"},
                                     {"Authorization": f"Basic {ROBOT}"},
                                     {"Authorization": "Bearer "},
                                     {"Authorization": f"Bearer {ROBOT}x"}])
@pytest.mark.parametrize(("method", "path"), sorted(ALL))
def test_missing_or_wrong_tokens_are_refused_everywhere(matrix, method, path, headers):
    error_of(call(matrix.client, method, path, headers), 401, "unauthorized")


@pytest.mark.parametrize("robot_token", [None, SecretStr(""), SecretStr("  "), SecretStr(SERVICE)])
def test_unusable_robot_token_grants_the_robot_nothing(matrix, robot_token):
    """Unset, blank, or equal to SERVICE_TOKEN: robot-only 503, shared accepts only the website."""
    matrix.settings.ROBOT_SERVICE_TOKEN = robot_token
    for method, path in ROBOT_ONLY:
        error_of(call(matrix.client, method, path, WEB), 503, "robot_auth_not_configured")
    for method, path in SHARED:
        assert passed_auth(call(matrix.client, method, path, WEB))
        if robot_token is not None and robot_token.get_secret_value().strip():
            continue  # equal to SERVICE: the header *is* the website token
        error_of(call(matrix.client, method, path, BOT), 401, "unauthorized")
    for method, path in WEBSITE_ONLY:
        assert passed_auth(call(matrix.client, method, path, WEB))


def test_robot_only_deployment_without_service_token(matrix):
    """SERVICE_TOKEN unset: website endpoints fail closed; the robot keeps its own endpoints."""
    matrix.settings.SERVICE_TOKEN = ""
    for method, path in WEBSITE_ONLY:
        error_of(call(matrix.client, method, path, WEB), 503, "service_auth_not_configured")
    for method, path in SHARED | ROBOT_ONLY:
        assert passed_auth(call(matrix.client, method, path, BOT))


def test_nothing_configured_fails_closed_before_reading_the_header(matrix):
    matrix.settings.SERVICE_TOKEN = ""
    matrix.settings.ROBOT_SERVICE_TOKEN = None
    for method, path in WEBSITE_ONLY | SHARED:
        error_of(call(matrix.client, method, path, {}), 503, "service_auth_not_configured")
    for method, path in ROBOT_ONLY:
        error_of(call(matrix.client, method, path, {}), 503, "robot_auth_not_configured")


# --- what a valid robot still cannot do (real workflow store, fake jobs) ----------------------

def test_robot_cannot_confirm_cancel_or_create(harness):  # noqa: F811
    run_id, robot = claimed(harness)
    c = harness.client
    error_of(c.post(f"/api/v1/workflow-runs/{run_id}/confirm", json=MARKET, headers=robot),
             401, "unauthorized")
    error_of(c.post(f"/api/v1/workflow-runs/{run_id}/cancel", headers=robot), 401, "unauthorized")
    error_of(c.get(f"/api/v1/workflow-runs/{run_id}/report", headers=robot), 401, "unauthorized")
    run = c.get(f"/api/v1/workflow-runs/{run_id}", headers=WEB).json()
    assert run["status"] == "CLAIMED" and run["confirmed_metadata"] is None


def test_claim_token_is_bound_to_its_own_run(harness):  # noqa: F811
    run_a, robot_a = claimed(harness)
    run_b, robot_b = claimed(harness)
    c = harness.client
    for run_id, headers in ((run_b, robot_a), (run_a, robot_b)):
        error_of(c.post(f"/api/v1/workflow-runs/{run_id}/fail", headers=headers,
                        json={"error_code": "x", "error_message": "forged"}),
                 403, "workflow_run_claim_invalid")
        error_of(c.get(f"/api/v1/workflow-runs/{run_id}/confirmation", headers=headers),
                 403, "workflow_run_claim_invalid")
    assert {c.get(f"/api/v1/workflow-runs/{r}", headers=WEB).json()["status"]
            for r in (run_a, run_b)} == {"CLAIMED"}


def test_a_claimed_run_cannot_be_reclaimed_for_a_new_token(harness):  # noqa: F811
    run_id, robot = claimed(harness)
    again = harness.client.post(f"/api/v1/workflow-runs/{run_id}/claim",
                                json={"robot_id": "pc-2"}, headers=BOT)
    error_of(again, 409, "invalid_workflow_transition")
    assert "claim_token" not in again.text
    # the original token still works, so the first claim was not displaced
    assert harness.client.get(f"/api/v1/workflow-runs/{run_id}/confirmation",
                              headers=robot).status_code == 200


def test_robot_reads_never_expose_tokens_or_hashes(harness):  # noqa: F811
    run_a, robot_a = claimed(harness)
    run_b, robot_b = claimed(harness)
    for run_id in (run_a, run_b):
        for headers in (robot_a, BOT):
            text = harness.client.get(f"/api/v1/workflow-runs/{run_id}", headers=headers).text
            assert "claim_token" not in text
            assert robot_a["X-Workflow-Claim-Token"] not in text
            assert robot_b["X-Workflow-Claim-Token"] not in text


@pytest.mark.parametrize("target", ["CONFIRMED", "AWAITING_CONFIRMATION", "ANALYSIS_SUBMITTED",
                                    "COMPLETED", "CANCELLED", "FAILED", "PENDING"])
def test_robot_cannot_jump_to_unowned_states_via_stage(harness, target):  # noqa: F811
    run_id, robot = claimed(harness)
    response = harness.client.post(f"/api/v1/workflow-runs/{run_id}/stage",
                                   json={"status": target}, headers=robot)
    assert response.status_code in (409, 422), response.text
    assert harness.client.get(f"/api/v1/workflow-runs/{run_id}",
                              headers=WEB).json()["status"] == "CLAIMED"


def test_robot_cannot_report_before_the_analysis_is_linked(harness):  # noqa: F811
    run_id, robot = claimed(harness)
    response = harness.client.post(f"/api/v1/workflow-runs/{run_id}/report", json={},
                                   headers=robot)
    assert response.status_code == 409, response.text
    assert harness.client.get(f"/api/v1/workflow-runs/{run_id}",
                              headers=WEB).json()["status"] == "CLAIMED"


def test_website_creation_still_works_with_the_service_token(harness):  # noqa: F811
    assert create(harness).status_code == 201


def test_frontend_never_references_the_robot_token():
    """The browser/BFF only knows ANALYSIN_SERVICE_TOKEN (server-side, no NEXT_PUBLIC_)."""
    src = Path(__file__).resolve().parents[1] / "frontend" / "src"
    if not src.is_dir():
        pytest.skip("frontend/src not present")
    for file in src.rglob("*"):
        if file.suffix not in {".ts", ".tsx", ".js", ".jsx", ".mjs"} or not file.is_file():
            continue
        text = file.read_text(encoding="utf-8", errors="ignore")
        assert "ROBOT_SERVICE_TOKEN" not in text, file
        assert not re.search(r"NEXT_PUBLIC_\w*TOKEN", text), file
