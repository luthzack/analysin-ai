"""T8.6: POST /api/v1/screenshots/{screenshot_id}/extraction.

No database and no network: settings are overridden, screenshots are stored in
`tmp_path`, and Gemini is reached only through an httpx.MockTransport.
"""

import base64
import hashlib
import json
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import SecretStr

from backend.api.v1 import screenshot_extraction as api
from backend.core.config import get_settings
from backend.jobs.payload import AnalysisJobRequest, canonical_payload
from backend.main import app
from backend.screenshots.storage import open_store
from backend.screenshots.validation import validate_image
from backend.vision.limits import VisionRequestGuard
from backend.vision.provider import PROMPT_VERSION
from backend.vision.service import SIDECAR_SUFFIX

TOKEN = "test-token-not-a-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
KEY = "dummy-gemini-key-0123456789"
MODEL = "gemini-test-model"

VALID = {
    "status": "chart_detected",
    "symbol": {"displayed": "BINANCE:BTCUSDT", "normalized": "BTC/USDT", "confidence": 0.9},
    "exchange": {"value": "Binance", "confidence": 0.8},
    "market_type": {"value": None, "confidence": 0.0},
    "timeframe": {"value": "4h", "confidence": 0.9},
    "chart_title": {"value": None, "confidence": 0.0},
    "chart_type": {"value": "candlestick", "confidence": 0.95},
    "indicators": [{"name": "RSI 14", "confidence": 0.7}],
    "uncertainties": ["market type not shown"], "unreadable_fields": [],
}


def png() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (32, 24), (10, 20, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def settings(storage_dir, **overrides):
    values = dict(SERVICE_TOKEN=TOKEN, SCREENSHOT_STORAGE_DIR=str(storage_dir),
                  SCREENSHOT_MAX_BYTES=1024 * 1024, SCREENSHOT_MAX_PIXELS=1_000_000,
                  GEMINI_ENABLED=True, GEMINI_API_KEY=SecretStr(KEY), GEMINI_MODEL=MODEL,
                  GEMINI_TIMEOUT_SECONDS=5.0, GEMINI_MAX_REQUESTS_PER_DAY=10)
    values.update(overrides)
    return SimpleNamespace(**values)


class Gemini:
    """Mock Gemini endpoint: records requests, replies with `status`/`body`."""

    def __init__(self, status=200, body=None, headers=None, raises=None):
        self.status, self.headers, self.raises = status, headers or {}, raises
        self.body = body if body is not None else {"candidates": [{
            "finishReason": "STOP", "content": {"parts": [{"text": json.dumps(VALID)}]}}]}
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if self.raises:
            raise self.raises
        return httpx.Response(self.status, json=self.body, headers=self.headers)


@pytest.fixture
def storage_dir(tmp_path):
    path = tmp_path / "screenshots"
    path.mkdir()
    return path


@pytest.fixture
def stored(storage_dir):
    data = png()
    return open_store(str(storage_dir)).save(data, validate_image(data, max_pixels=10_000))


@pytest.fixture
def harness(storage_dir):
    state = SimpleNamespace(gemini=Gemini(), guard=VisionRequestGuard(),
                            settings=settings(storage_dir))
    app.dependency_overrides[get_settings] = lambda: state.settings
    app.dependency_overrides[api.get_vision_guard] = lambda: state.guard
    app.dependency_overrides[api.get_gemini_transport] = (
        lambda: httpx.MockTransport(lambda request: state.gemini(request)))
    state.client = TestClient(app)
    yield state
    app.dependency_overrides.clear()


def url(screenshot_id: str) -> str:
    return f"/api/v1/screenshots/{screenshot_id}/extraction"


def error_of(response):
    body = response.json()["error"]
    assert set(body) == {"code", "message", "request_id", "details"}
    return body


def assert_manual_fallback(response, status, code):
    assert response.status_code == status, response.text
    body = error_of(response)
    assert body["code"] == code
    assert {"fallback": "manual_entry"} in body["details"]
    assert KEY not in response.text
    return body


# --- success ---------------------------------------------------------------------------------

def test_successful_extraction_contract(harness, stored, storage_dir):
    response = harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["screenshot_id"] == stored.screenshot_id
    assert body["provider"] == "gemini" and body["model"] == MODEL
    assert body["prompt_version"] == PROMPT_VERSION
    assert body["extraction_schema_version"] == 1
    assert body["extraction"] == VALID
    assert body["requires_confirmation"] is True
    assert body["confirmation"]["submit_to"] == "/api/v1/analysis-jobs"
    assert body["confirmation"]["fields"] == ["exchange", "market_type", "symbol", "interval"]
    assert body["candidate"] == {
        "exchange": "BINANCE", "market_type": None, "symbol": "BTCUSDT", "base": None,
        "quote": None, "interval": "4h",  # "BTCUSDT" is never split by guessing
        "confidence": {"symbol": 0.9, "exchange": 0.8, "market_type": 0.0, "timeframe": 0.9},
        "issues": ["market_type_unknown"], "is_complete": False, "confirmed": False}
    assert body["cached"] is False and body["stored"] is True
    assert str(storage_dir) not in response.text and KEY not in response.text
    sent = harness.gemini.requests[0]
    assert sent.headers["x-goog-api-key"] == KEY and KEY not in str(sent.url)


def test_the_original_image_is_sent_and_left_untouched(harness, stored, storage_dir):
    image = storage_dir / f"{stored.screenshot_id}.png"
    before = image.read_bytes()
    harness.client.post(url(stored.screenshot_id), headers=AUTH)
    sent = json.loads(harness.gemini.requests[0].content)
    inline = sent["contents"][0]["parts"][0]["inlineData"]
    assert inline["mimeType"] == "image/png"
    assert base64.b64decode(inline["data"]) == before == image.read_bytes()


def test_extraction_is_persisted_as_a_sidecar_and_reused(harness, stored, storage_dir):
    first = harness.client.post(url(stored.screenshot_id), headers=AUTH).json()
    sidecar = storage_dir / f"{stored.screenshot_id}{SIDECAR_SUFFIX}"
    record = json.loads(sidecar.read_text())
    assert record["model"] == MODEL and record["extraction"] == VALID
    assert not [p for p in storage_dir.iterdir() if p.name.endswith(".tmp")]
    second = harness.client.post(url(stored.screenshot_id), headers=AUTH).json()
    assert second["cached"] is True and second["extraction"] == first["extraction"]
    assert second["extracted_at"] == first["extracted_at"]
    assert len(harness.gemini.requests) == 1
    third = harness.client.post(url(stored.screenshot_id) + "?refresh=true", headers=AUTH)
    assert third.json()["cached"] is False and len(harness.gemini.requests) == 2


def test_sidecar_for_another_model_or_corrupt_is_ignored(harness, stored, storage_dir):
    sidecar = storage_dir / f"{stored.screenshot_id}{SIDECAR_SUFFIX}"
    for content in ("{not json", json.dumps({"record_version": 1, "model": "other"})):
        sidecar.write_text(content)
        response = harness.client.post(url(stored.screenshot_id), headers=AUTH)
        assert response.status_code == 200 and response.json()["cached"] is False
    assert len(harness.gemini.requests) == 2


def test_extraction_creates_no_analysis_job(harness, stored, monkeypatch):
    from backend.api.v1 import analysis_jobs
    calls = []
    monkeypatch.setattr(analysis_jobs, "create_analysis_job", lambda *a, **k: calls.append(a))
    harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert calls == []


# --- request and screenshot errors ---------------------------------------------------------

def test_authentication_required(harness, stored):
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        response = harness.client.post(url(stored.screenshot_id), headers=headers)
        assert response.status_code == 401 and error_of(response)["code"] == "unauthorized"
    assert harness.gemini.requests == []


@pytest.mark.parametrize("bad", ["abc", "A" * 64, "g" * 64, "0" * 63])
def test_invalid_screenshot_id(harness, bad):
    response = harness.client.post(url(bad), headers=AUTH)
    assert response.status_code == 422
    assert error_of(response)["code"] == "invalid_screenshot_id"
    assert harness.gemini.requests == []


def test_unknown_screenshot(harness):
    response = harness.client.post(url("0" * 64), headers=AUTH)
    assert response.status_code == 404
    assert error_of(response)["code"] == "screenshot_not_found"
    assert harness.gemini.requests == []


def test_missing_stored_image_after_upload(harness, stored, storage_dir):
    (storage_dir / f"{stored.screenshot_id}.png").unlink()
    response = harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert response.status_code == 404 and harness.gemini.requests == []


def test_stored_bytes_not_matching_their_id_are_refused(harness, stored, storage_dir):
    path = storage_dir / f"{stored.screenshot_id}.png"
    data = bytearray(path.read_bytes())
    data[-5] ^= 0xFF  # same size and signature, different content
    path.write_bytes(bytes(data))
    response = harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert response.status_code == 500 and error_of(response)["code"] == "internal_error"
    assert harness.gemini.requests == [] and str(storage_dir) not in response.text


def test_stored_file_with_a_disguised_type_is_refused(harness, storage_dir):
    gif = b"GIF89a" + b"\x00" * 64  # stored under a .png name: never sent
    screenshot_id = hashlib.sha256(gif).hexdigest()
    (storage_dir / f"{screenshot_id}.png").write_bytes(gif)
    response = harness.client.post(url(screenshot_id), headers=AUTH)
    assert response.status_code == 500 and harness.gemini.requests == []


def test_unsupported_media_type_is_refused_before_the_provider(harness, stored, monkeypatch):
    from backend.screenshots.storage import ScreenshotStore
    real = ScreenshotStore.read

    def as_gif(self, screenshot_id):
        meta, data = real(self, screenshot_id)
        return SimpleNamespace(**{**meta.__dict__, "media_type": "image/gif"}), data

    monkeypatch.setattr(ScreenshotStore, "read", as_gif)
    response = harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert_manual_fallback(response, 422, "invalid_vision_input")
    assert harness.gemini.requests == []


def test_image_above_the_configured_limit_is_refused(harness, stored):
    harness.settings.SCREENSHOT_MAX_BYTES = 10
    response = harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert_manual_fallback(response, 422, "invalid_vision_input")
    assert harness.gemini.requests == []


# --- provider unavailable / limits ---------------------------------------------------------

@pytest.mark.parametrize("overrides", [
    {"GEMINI_ENABLED": False}, {"GEMINI_API_KEY": None}, {"GEMINI_API_KEY": SecretStr(" ")},
    {"GEMINI_MODEL": ""}, {"GEMINI_MODEL": "../evil"}, {"GEMINI_MAX_REQUESTS_PER_DAY": 0},
])
def test_gemini_unavailable(harness, stored, overrides):
    for name, value in overrides.items():
        setattr(harness.settings, name, value)
    response = harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert_manual_fallback(response, 503, "vision_provider_unavailable")
    assert harness.gemini.requests == []


def test_local_daily_cap_reached(harness, stored):
    harness.settings.GEMINI_MAX_REQUESTS_PER_DAY = 1
    assert harness.client.post(url(stored.screenshot_id), headers=AUTH).status_code == 200
    response = harness.client.post(url(stored.screenshot_id) + "?refresh=true", headers=AUTH)
    assert_manual_fallback(response, 429, "vision_request_limit_reached")
    assert int(response.headers["Retry-After"]) > 0
    assert len(harness.gemini.requests) == 1


def test_gemini_rate_limited(harness, stored):
    harness.gemini = Gemini(status=429, body={}, headers={"Retry-After": "42"})
    response = harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert_manual_fallback(response, 503, "vision_rate_limited")
    assert response.headers["Retry-After"] == "42"
    again = harness.client.post(url(stored.screenshot_id), headers=AUTH)  # cooldown
    assert_manual_fallback(again, 503, "vision_rate_limited")
    assert len(harness.gemini.requests) == 1


def test_gemini_quota_exceeded(harness, stored):
    harness.gemini = Gemini(status=429, body={"error": {"details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "120s"}]}})
    response = harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert_manual_fallback(response, 503, "vision_quota_exhausted")
    assert response.headers["Retry-After"] == "120"


@pytest.mark.parametrize("gemini,status,code", [
    (Gemini(status=500, body={"error": {"message": "internal secret detail"}}), 502,
     "vision_upstream_unavailable"),
    (Gemini(status=403, body={}), 502, "vision_provider_auth_failed"),
    (Gemini(status=404, body={}), 502, "vision_model_not_found"),
    (Gemini(status=400, body={}), 502, "vision_request_rejected"),
    (Gemini(raises=httpx.ReadTimeout("t")), 504, "vision_timeout"),
    (Gemini(raises=httpx.ConnectError("c")), 502, "vision_upstream_unavailable"),
    (Gemini(body={"promptFeedback": {"blockReason": "SAFETY"}}), 502, "vision_output_blocked"),
    (Gemini(body={"candidates": []}), 502, "vision_output_invalid"),
    (Gemini(body={"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"text": json.dumps({**VALID, "rsi_value": 71.3})}]}}]}), 502,
     "vision_output_invalid"),
])
def test_provider_failures_are_classified(harness, stored, storage_dir, gemini, status, code):
    harness.gemini = gemini
    response = harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert_manual_fallback(response, status, code)
    assert "internal secret detail" not in response.text and "Traceback" not in response.text
    assert not (storage_dir / f"{stored.screenshot_id}{SIDECAR_SUFFIX}").exists()


def test_invalid_output_lists_schema_issues_without_input(harness, stored):
    harness.gemini = Gemini(body={"candidates": [{"finishReason": "STOP", "content": {
        "parts": [{"text": json.dumps({**VALID, "price": 64123.5})}]}}]})
    body = error_of(harness.client.post(url(stored.screenshot_id), headers=AUTH))
    assert any("price" in d.get("issue", "") for d in body["details"])
    assert "64123.5" not in json.dumps(body)


def test_unexpected_provider_bug_is_not_exposed(harness, stored, monkeypatch):
    from backend.vision import gemini as gemini_module

    def boom(*args, **kwargs):
        raise KeyError("secret internal state")

    monkeypatch.setattr(gemini_module.GeminiVisionProvider, "extract_json", boom)
    response = harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert_manual_fallback(response, 502, "vision_provider_error")
    assert "secret internal state" not in response.text


# --- manual confirmation contract -----------------------------------------------------------

def test_manual_confirmation_works_without_extraction(harness, stored):
    """With Gemini disabled the user enters the values; the confirmed job request is the
    existing AnalysisJobRequest with screenshot_id (payload schema v2)."""
    harness.settings.GEMINI_ENABLED = False
    failed = harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert failed.status_code == 503
    confirmed = AnalysisJobRequest.model_validate({
        "exchange": "BINANCE", "market_type": "SPOT", "symbol": "BTCUSDT", "interval": "4h",
        "screenshot_id": stored.screenshot_id})
    payload = canonical_payload(confirmed)
    assert payload["schema_version"] == 2 and payload["screenshot_id"] == stored.screenshot_id


def test_complete_candidate_is_a_valid_job_request_once_confirmed(harness, stored):
    harness.gemini = Gemini(body={"candidates": [{"finishReason": "STOP", "content": {
        "parts": [{"text": json.dumps({**VALID, "market_type": {"value": "Spot",
                                                                "confidence": 0.7}})}]}}]})
    candidate = harness.client.post(url(stored.screenshot_id), headers=AUTH).json()["candidate"]
    assert candidate["is_complete"] is True and candidate["confirmed"] is False
    request = AnalysisJobRequest.model_validate(
        {field: candidate[field] for field in ("exchange", "market_type", "symbol", "interval")}
        | {"screenshot_id": stored.screenshot_id})
    assert request.symbol == "BTCUSDT"


def test_openapi_documents_the_endpoint(harness):
    spec = harness.client.get("/openapi.json").json()
    operation = spec["paths"]["/api/v1/screenshots/{screenshot_id}/extraction"]["post"]
    assert {"200", "401", "404", "422", "429", "502", "503", "504"} <= set(operation["responses"])


def test_guard_override_is_used_and_the_shared_guard_is_untouched(harness, stored):
    from backend.vision.limits import shared_gemini_guard

    before = shared_gemini_guard().used_today()
    response = harness.client.post(url(stored.screenshot_id), headers=AUTH)
    assert response.status_code == 200, response.text
    assert harness.guard.used_today() == 1 and len(harness.gemini.requests) == 1
    assert shared_gemini_guard().used_today() == before
