"""T-SS2: optional screenshot reference on analysis jobs (no database).

The real app is used with `get_db` and `get_settings` overridden; the job
repository functions used by the service are replaced by an in-memory store,
so the real service (idempotency comparison) and the real routes run.
Screenshots are stored in a per-test `tmp_path` directory, never the
configured one. The worker is exercised with the fakes of test_job_worker_unit.
"""

import hashlib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError as PydanticValidationError

import test_job_result as sample  # real AnalysisReport built from in-memory candles
import test_job_worker_unit as wu  # worker fakes (Harness, Analyzer)
from backend.core.config import get_settings
from backend.database.dependencies import get_db
from backend.jobs import service, worker
from backend.jobs.payload import (
    AnalysisJobRequest,
    InvalidStoredPayloadError,
    canonical_payload,
    request_from_payload,
)
from backend.jobs.result import report_to_result
from backend.jobs.worker import Outcome, RunResult
from backend.main import app
from backend.screenshots.storage import ScreenshotStore
from backend.screenshots.validation import validate_image
from test_screenshots import PNG_BYTES, WEBP_BYTES

TOKEN = "test-token-not-a-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
JOBS = "/api/v1/analysis-jobs"
BASE = {"exchange": "BINANCE", "symbol": "BTCUSDT", "interval": "1h"}
V1_PAYLOAD = {"schema_version": 1, "exchange": "BINANCE", "market_type": "SPOT",
              "symbol": "BTCUSDT", "interval": "1h", "lookback": 300, "until": None,
              "include_open": False}
SHOT_A = hashlib.sha256(PNG_BYTES).hexdigest()
SHOT_B = hashlib.sha256(WEBP_BYTES).hexdigest()
UNKNOWN_SHOT = "0" * 64


# --- payload -----------------------------------------------------------------------------

def test_request_without_screenshot_keeps_the_exact_v1_payload():
    assert canonical_payload(AnalysisJobRequest.model_validate(BASE)) == V1_PAYLOAD
    explicit_none = AnalysisJobRequest.model_validate({**BASE, "screenshot_id": None})
    assert canonical_payload(explicit_none) == V1_PAYLOAD


def test_stored_v1_payload_still_validates_unchanged():
    payload = dict(V1_PAYLOAD)
    request = request_from_payload("MARKET_ANALYSIS", payload)
    assert request.screenshot_id is None and payload == V1_PAYLOAD


def test_request_with_screenshot_gives_a_v2_payload():
    request = AnalysisJobRequest.model_validate({**BASE, "screenshot_id": SHOT_A})
    payload = canonical_payload(request)
    assert payload == {**V1_PAYLOAD, "schema_version": 2, "screenshot_id": SHOT_A}
    assert canonical_payload(request) == payload  # deterministic
    assert request_from_payload("MARKET_ANALYSIS", payload) == request


@pytest.mark.parametrize("value", [
    "A" * 64, SHOT_A.upper(), SHOT_A[:-1], SHOT_A + "0", "g" * 64, "", " " + SHOT_A[1:],
    SHOT_A[:-1] + "\n", "../" + SHOT_A[3:], 123, ["x"], {"id": SHOT_A}, True,
])
def test_invalid_screenshot_ids_are_rejected(value):
    with pytest.raises(PydanticValidationError, match="screenshot_id"):
        AnalysisJobRequest.model_validate({**BASE, "screenshot_id": value})


def test_unknown_fields_are_still_rejected_with_a_screenshot():
    with pytest.raises(PydanticValidationError, match="extra"):
        AnalysisJobRequest.model_validate({**BASE, "screenshot_id": SHOT_A, "chart": "x"})


V2_PAYLOAD = {**V1_PAYLOAD, "schema_version": 2, "screenshot_id": SHOT_A}


@pytest.mark.parametrize("payload, match", [
    ({**V1_PAYLOAD, "screenshot_id": SHOT_A}, "schema_version 1 must not contain"),
    ({**V1_PAYLOAD, "screenshot_id": None}, "schema_version 1 must not contain"),
    ({**V1_PAYLOAD, "schema_version": 2}, "schema_version 2 requires screenshot_id"),
    ({**V2_PAYLOAD, "screenshot_id": None}, "schema_version 2 requires screenshot_id"),
    ({**V2_PAYLOAD, "screenshot_id": SHOT_A.upper()}, "screenshot_id"),
    ({**V2_PAYLOAD, "screenshot_id": 5}, "screenshot_id"),
    ({**V2_PAYLOAD, "schema_version": 3}, "schema_version 3"),
    ({**V2_PAYLOAD, "schema_version": "2"}, "schema_version '2'"),
    ({**V2_PAYLOAD, "schema_version": 2.0}, "schema_version 2.0"),
    ({**V2_PAYLOAD, "screenshot": {"id": SHOT_A}}, "screenshot"),
    ({**V2_PAYLOAD, "until": "2026-01-01T07:00:00+07:00"}, "canonical form"),
    ({**V2_PAYLOAD, "until": "2026-01-01T00:00:00+00:00"}, "canonical form"),
])
def test_malformed_or_noncanonical_v2_payloads_are_rejected(payload, match):
    with pytest.raises(InvalidStoredPayloadError, match=match) as error:
        request_from_payload("MARKET_ANALYSIS", payload)
    assert error.value.code == "invalid_payload"


# --- API with an in-memory job repository -------------------------------------------------

class FakeJobs:
    """Replaces the repository functions the service uses, keyed by idempotency key."""

    def __init__(self, monkeypatch):
        self.rows: dict[str, SimpleNamespace] = {}
        monkeypatch.setattr(service, "insert_job_if_absent", self.insert)
        monkeypatch.setattr(service, "get_job_by_idempotency_key", self.by_key)

    def insert(self, session, *, idempotency_key, job_type, payload):
        if idempotency_key in self.rows:
            return None
        row = SimpleNamespace(public_id=uuid.uuid4(), job_type=job_type, payload=payload,
                              status="QUEUED", created_at=datetime.now(UTC), started_at=None,
                              completed_at=None, error_code=None, result=None)
        self.rows[idempotency_key] = row
        return row

    def by_key(self, session, key):
        return self.rows.get(key)


class FakeSession:
    def commit(self):
        pass

    def rollback(self):
        pass


@pytest.fixture
def storage_dir(tmp_path):
    path = tmp_path / "screenshots"
    path.mkdir()
    store = ScreenshotStore(path)
    for data in (PNG_BYTES, WEBP_BYTES):
        store.save(data, validate_image(data, max_pixels=1_000_000))
    return path


@pytest.fixture
def jobs(monkeypatch):
    return FakeJobs(monkeypatch)


@pytest.fixture
def make_client(jobs):
    def build(storage, *, token=TOKEN):
        config = SimpleNamespace(SERVICE_TOKEN=token, SCREENSHOT_STORAGE_DIR=str(storage),
                                 SCREENSHOT_MAX_BYTES=1024 * 1024, SCREENSHOT_MAX_PIXELS=10**6)
        app.dependency_overrides[get_settings] = lambda: config
        app.dependency_overrides[get_db] = FakeSession
        return TestClient(app)
    yield build
    app.dependency_overrides.clear()


@pytest.fixture
def client(make_client, storage_dir):
    return make_client(storage_dir)


def submit(client, body, key="k-1", headers=AUTH):
    return client.post(JOBS, json=body, headers={**headers, "Idempotency-Key": key})


def error(response):
    return response.json()["error"]


def test_existing_screenshot_is_attached_to_the_job(client, jobs):
    response = submit(client, {**BASE, "screenshot_id": SHOT_A})
    assert response.status_code == 202, response.text
    assert jobs.rows["k-1"].payload == V2_PAYLOAD


def test_request_without_screenshot_is_unchanged_and_ignores_storage(make_client, jobs,
                                                                     tmp_path):
    # Storage that does not exist: a request without a screenshot never looks at it.
    client = make_client(tmp_path / "missing")
    response = submit(client, BASE)
    assert response.status_code == 202, response.text
    assert jobs.rows["k-1"].payload == V1_PAYLOAD


def test_missing_screenshot_is_404_and_creates_no_job(client, jobs):
    response = submit(client, {**BASE, "screenshot_id": UNKNOWN_SHOT})
    assert response.status_code == 404
    assert error(response)["code"] == "screenshot_not_found"
    assert jobs.rows == {}


@pytest.mark.parametrize("value", ["A" * 64, SHOT_A[:10], "../../etc/passwd", 7])
def test_malformed_screenshot_id_is_422_and_creates_no_job(client, jobs, value):
    response = submit(client, {**BASE, "screenshot_id": value})
    assert response.status_code == 422
    body = error(response)
    assert body["code"] == "invalid_request"
    assert any("screenshot_id" in str(d) for d in body["details"])
    assert jobs.rows == {}


def test_unavailable_storage_is_503_and_reveals_no_path(make_client, jobs, tmp_path):
    missing = tmp_path / "no-such-dir-xyz"
    response = submit(make_client(missing), {**BASE, "screenshot_id": SHOT_A})
    assert response.status_code == 503
    assert error(response)["code"] == "screenshot_storage_unavailable"
    assert "no-such-dir-xyz" not in response.text and str(tmp_path) not in response.text
    assert jobs.rows == {}


def test_not_found_response_reveals_no_path(client, storage_dir):
    response = submit(client, {**BASE, "screenshot_id": UNKNOWN_SHOT})
    assert str(storage_dir) not in response.text


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
def test_authentication_is_unchanged(client, jobs, headers):
    for body in (BASE, {**BASE, "screenshot_id": SHOT_A}, {**BASE, "screenshot_id": "bad"}):
        response = submit(client, body, headers=headers)
        assert response.status_code == 401 and error(response)["code"] == "unauthorized"
    assert jobs.rows == {}


def test_unconfigured_token_is_still_503(make_client, storage_dir):
    response = submit(make_client(storage_dir, token=""), {**BASE, "screenshot_id": SHOT_A})
    assert response.status_code == 503
    assert error(response)["code"] == "service_auth_not_configured"


# --- idempotency ------------------------------------------------------------------------

def test_same_key_same_screenshot_is_a_replay(client, jobs):
    first = submit(client, {**BASE, "screenshot_id": SHOT_A})
    again = submit(client, {**BASE, "screenshot_id": SHOT_A})
    assert (first.status_code, again.status_code) == (202, 200)
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["job_id"] == first.json()["job_id"]
    assert len(jobs.rows) == 1


@pytest.mark.parametrize("first, second", [
    ({"screenshot_id": SHOT_A}, {"screenshot_id": SHOT_B}),
    ({"screenshot_id": SHOT_A}, {}),
    ({}, {"screenshot_id": SHOT_A}),
])
def test_same_key_different_screenshot_is_a_conflict(client, jobs, first, second):
    assert submit(client, {**BASE, **first}).status_code == 202
    response = submit(client, {**BASE, **second})
    assert response.status_code == 409
    assert error(response)["code"] == "idempotency_conflict"
    assert len(jobs.rows) == 1


def test_v1_replay_is_unchanged(client, jobs):
    first = submit(client, BASE)
    again = submit(client, {**BASE, "screenshot_id": None})  # explicit null == absent
    assert (first.status_code, again.status_code) == (202, 200)
    conflict = submit(client, {**BASE, "lookback": 301})
    assert conflict.status_code == 409


# --- worker -----------------------------------------------------------------------------

V2_WORKER_PAYLOAD = {**wu.PAYLOAD, "schema_version": 2, "screenshot_id": SHOT_A}


def test_v1_job_still_produces_the_unchanged_v1_result(monkeypatch):
    h = wu.Harness(monkeypatch)
    analyze = wu.Analyzer()
    assert worker.run_once(h.factory, "w", analyze=analyze) == RunResult(
        Outcome.SUCCEEDED, h.job.public_id)
    result = h.calls[1][1]["result"]
    assert result == report_to_result(sample.report())
    assert result["result_schema_version"] == 1 and "screenshot" not in result


def test_v2_job_executes_and_keeps_the_screenshot_reference(monkeypatch):
    h = wu.Harness(monkeypatch, payload=V2_WORKER_PAYLOAD)
    analyze = wu.Analyzer()
    assert worker.run_once(h.factory, "w", analyze=analyze) == RunResult(
        Outcome.SUCCEEDED, h.job.public_id)
    result = h.calls[1][1]["result"]
    assert result["screenshot"] == {"screenshot_id": SHOT_A}
    assert result["result_schema_version"] == 2
    # Every other field is exactly the v1 result.
    v1 = report_to_result(sample.report())
    assert {k: v for k, v in result.items() if k not in ("screenshot", "result_schema_version")
            } == {k: v for k, v in v1.items() if k != "result_schema_version"}
    assert h.job.payload == V2_WORKER_PAYLOAD  # stored payload not modified


def test_analysis_receives_no_screenshot_parameter(monkeypatch):
    h = wu.Harness(monkeypatch, payload=V2_WORKER_PAYLOAD)
    analyze = wu.Analyzer()
    worker.run_once(h.factory, "w", analyze=analyze)
    v1 = wu.Harness(monkeypatch)
    analyze_v1 = wu.Analyzer()
    worker.run_once(v1.factory, "w", analyze=analyze_v1)
    (_, market, interval, kw), = analyze.calls
    (_, market_v1, interval_v1, kw_v1), = analyze_v1.calls
    assert (market, interval, kw) == (market_v1, interval_v1, kw_v1)
    assert set(kw) == {"lookback", "until", "include_open"}
    assert SHOT_A not in repr(analyze.calls)


def test_live_v2_job_refreshes_without_the_screenshot(monkeypatch):
    payload = {**V2_WORKER_PAYLOAD, "until": None}
    h = wu.Harness(monkeypatch, payload=payload)
    calls = []

    def refresh(*args, **kwargs):
        calls.append((args, kwargs))
        return None

    analyze = wu.Analyzer()
    assert worker.run_once(h.factory, "w", analyze=analyze, refresh=refresh).outcome is (
        Outcome.SUCCEEDED)
    assert len(calls) == 1 and SHOT_A not in repr(calls) and SHOT_A not in repr(analyze.calls)
    assert h.calls[-1][1]["result"]["screenshot"] == {"screenshot_id": SHOT_A}


def test_invalid_v2_payload_fails_without_analysis(monkeypatch):
    h = wu.Harness(monkeypatch, payload={**V2_WORKER_PAYLOAD, "screenshot_id": "x" * 64})
    analyze = wu.Analyzer()
    worker.run_once(h.factory, "w", analyze=analyze)
    assert analyze.calls == [] and h.names() == ["claim", "fail"]
    assert h.calls[1][1]["error_code"] == "invalid_payload"


def test_api_payload_runs_through_the_worker(client, jobs, monkeypatch):
    """The payload the API stores is the one the worker accepts, end to end."""
    assert submit(client, {**BASE, "screenshot_id": SHOT_A}).status_code == 202
    stored = jobs.rows["k-1"].payload
    h = wu.Harness(monkeypatch, payload=stored)
    assert worker.run_once(h.factory, "w", analyze=wu.Analyzer()).outcome is Outcome.SUCCEEDED
    assert h.calls[-1][1]["result"]["screenshot"] == {"screenshot_id": SHOT_A}


def test_result_rejects_a_non_string_screenshot_reference():
    with pytest.raises(Exception, match="screenshot"):
        report_to_result(sample.report(), screenshot_id=123)
