"""T6.1: /api/v1/analysis-jobs on the real app with the test database (rolled back)."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.core.config import get_settings
from backend.database.dependencies import get_db
from backend.database.repositories.job_repository import get_job_by_idempotency_key
from backend.main import app

pytestmark = pytest.mark.integration

TOKEN = "api-test-token-not-a-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BODY = {"exchange": "BYBIT", "symbol": "ETHUSDT", "interval": "4h", "lookback": 200}
STATUS_FIELDS = {"job_id", "status", "created_at", "started_at", "completed_at", "error_code"}
INTERNAL = ("idempotency_key", "locked_by", "locked_at", "analysis_id", "retry_count",
            "max_retries", "error_message", "payload", '"id"')


@pytest.fixture
def client(db_session):
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_settings] = lambda: SimpleNamespace(SERVICE_TOKEN=TOKEN)
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def submit(client, key="api-1", body=BODY, headers=AUTH):
    return client.post("/api/v1/analysis-jobs", json=body,
                       headers={**headers, **({"Idempotency-Key": key} if key else {})})


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code
    assert error["request_id"] == response.headers["X-Request-ID"]
    return error


def test_create_returns_202_with_location(client):
    response = submit(client)
    assert response.status_code == 202
    body = response.json()
    assert set(body) == STATUS_FIELDS
    assert body["status"] == "QUEUED" and body["started_at"] is None
    assert body["completed_at"] is None and body["error_code"] is None
    job_id = str(uuid.UUID(body["job_id"]))
    assert response.headers["Location"] == f"/api/v1/analysis-jobs/{job_id}"
    assert "Idempotent-Replayed" not in response.headers
    assert not any(field in response.text for field in INTERNAL)


def test_replay_returns_200_with_the_same_job(client):
    first = submit(client).json()
    replay = submit(client)
    assert replay.status_code == 200
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert replay.json()["job_id"] == first["job_id"]
    assert "Location" not in replay.headers


def test_explicit_defaults_replay_the_same_job(client):
    first = submit(client, key="api-defaults",
                   body={"exchange": "BINANCE", "symbol": "BTCUSDT", "interval": "1h"})
    explicit = submit(client, key="api-defaults", body={
        "exchange": "BINANCE", "market_type": "SPOT", "symbol": "BTCUSDT", "interval": "1h",
        "lookback": 300, "until": None, "include_open": False})
    assert (first.status_code, explicit.status_code) == (202, 200)
    assert first.json()["job_id"] == explicit.json()["job_id"]


def test_same_key_different_payload_returns_409(client, db_session):
    submit(client)
    response = submit(client, body={**BODY, "lookback": 201})
    assert_error(response, 409, "idempotency_conflict")
    assert get_job_by_idempotency_key(db_session, "api-1").payload["lookback"] == 200


@pytest.mark.parametrize("key, code", [(None, "idempotency_key_required"),
                                       ("", "idempotency_key_required"),
                                       ("has space", "invalid_idempotency_key"),
                                       ("x" * 101, "invalid_idempotency_key")])
def test_missing_or_invalid_idempotency_key_returns_422(client, key, code):
    headers = AUTH if key is None else {**AUTH, "Idempotency-Key": key}
    response = client.post("/api/v1/analysis-jobs", json=BODY, headers=headers)
    assert_error(response, 422, code)


@pytest.mark.parametrize("body", [
    {**BODY, "interval": "8h"}, {**BODY, "symbol": "ethusdt"}, {**BODY, "lookback": "200"},
    {**BODY, "market_type": "PERP_LINEAR"}, {**BODY, "extra": 1}, {**BODY, "exchange": "bybit"},
    {**BODY, "until": "2026-01-01T00:00:00"},
    {**BODY, "until": (datetime.now(UTC) + timedelta(days=1)).isoformat()},
    {**BODY, "include_open": True, "until": "2026-01-01T00:00:00Z"},
    {**BODY, "until": "0001-01-01T00:30:00+01:00"},  # UTC underflow: 422, never 500
    {**BODY, "until": "9999-12-31T23:59:59-01:00"},  # UTC overflow: 422, never 500
    {**BODY, "until": "2008-12-31T23:59:59Z"},  # before the lower bound
    {"exchange": "BYBIT"}, [],
])
def test_invalid_payload_returns_422_with_details(client, body):
    error = assert_error(submit(client, body=body), 422, "invalid_request")
    assert error["details"]


def test_invalid_payload_without_auth_is_still_401(client):
    response = submit(client, body={"nonsense": True}, headers={})
    assert_error(response, 401, "unauthorized")


@pytest.mark.parametrize("method, path", [
    ("post", "/api/v1/analysis-jobs"),
    ("get", f"/api/v1/analysis-jobs/{uuid.uuid4()}"),
    ("get", f"/api/v1/analysis-jobs/{uuid.uuid4()}/result"),
])
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
def test_all_endpoints_require_a_valid_token(client, method, path, headers):
    response = getattr(client, method)(path, headers={**headers, "Idempotency-Key": "k"},
                                       **({"json": BODY} if method == "post" else {}))
    assert_error(response, 401, "unauthorized")
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("configured", ["", None])
def test_unconfigured_service_token_returns_503(client, configured):
    app.dependency_overrides[get_settings] = lambda: SimpleNamespace(SERVICE_TOKEN=configured)
    for response in (submit(client), client.get(f"/api/v1/analysis-jobs/{uuid.uuid4()}",
                                                headers=AUTH)):
        assert_error(response, 503, "service_auth_not_configured")


def test_status_endpoint(client):
    job_id = submit(client).json()["job_id"]
    response = client.get(f"/api/v1/analysis-jobs/{job_id}", headers=AUTH)
    assert response.status_code == 200
    assert set(response.json()) == STATUS_FIELDS
    assert response.json()["job_id"] == job_id and response.json()["status"] == "QUEUED"
    assert not any(field in response.text for field in INTERNAL)


@pytest.mark.parametrize("job_id", [str(uuid.uuid4()), "not-a-uuid", "123", "%27%20OR%201=1"])
def test_unknown_or_malformed_id_returns_404(client, job_id):
    for suffix in ("", "/result"):
        response = client.get(f"/api/v1/analysis-jobs/{job_id}{suffix}", headers=AUTH)
        error = assert_error(response, 404, "job_not_found")
        assert "uuid" not in error["message"].lower()


def _move(db_session, key, **values):
    job = get_job_by_idempotency_key(db_session, key)
    for name, value in values.items():
        setattr(job, name, value)
    db_session.flush()


def test_result_endpoint_by_status(client, db_session):
    now = datetime.now(UTC)
    ids = {key: submit(client, key=key).json()["job_id"]
           for key in ("res-q", "res-r", "res-f", "res-c", "res-s")}
    _move(db_session, "res-r", status="RUNNING", started_at=now, locked_at=now,
          locked_by="worker-secret-host")
    _move(db_session, "res-f", status="FAILED", completed_at=now, error_code="no_data",
          error_message="ValidationError: internal detail /home/x")
    _move(db_session, "res-c", status="CANCELLED", completed_at=now)
    _move(db_session, "res-s", status="SUCCEEDED", started_at=now, completed_at=now,
          result={"trend": "up", "candles": 200})

    def result(key):
        return client.get(f"/api/v1/analysis-jobs/{ids[key]}/result", headers=AUTH)

    assert_error(result("res-q"), 409, "job_not_finished")
    running = result("res-r")
    assert_error(running, 409, "job_not_finished")
    assert "worker-secret-host" not in running.text
    failed = result("res-f")
    error = assert_error(failed, 409, "job_failed")
    assert error["details"] == [{"job_error_code": "no_data"}]
    assert "internal detail" not in failed.text
    assert_error(result("res-c"), 409, "job_cancelled")

    succeeded = result("res-s")
    assert succeeded.status_code == 200
    assert succeeded.json() == {"job_id": ids["res-s"], "status": "SUCCEEDED",
                                "completed_at": succeeded.json()["completed_at"],
                                "result": {"trend": "up", "candles": 200}}

    status = client.get(f"/api/v1/analysis-jobs/{ids['res-f']}", headers=AUTH).json()
    assert status["status"] == "FAILED" and status["error_code"] == "no_data"
    assert "internal detail" not in str(status)


def test_openapi_documents_the_endpoints(client):
    paths = client.get("/openapi.json").json()["paths"]
    assert {"/api/v1/analysis-jobs", "/api/v1/analysis-jobs/{job_id}",
            "/api/v1/analysis-jobs/{job_id}/result"} <= set(paths)
