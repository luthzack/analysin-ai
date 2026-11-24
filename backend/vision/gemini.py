"""Gemini implementation of `VisionProvider` over the REST API with httpx (T8.6).

One `extract_json()` call is at most one HTTPS request:

    POST {API_BASE}/models/{model}:generateContent
    x-goog-api-key: <GEMINI_API_KEY>          (header only, never in the URL)

with the screenshot as inline base64 data, the extraction instructions as the
system instruction, `responseMimeType: application/json` and the extraction JSON
Schema as `responseJsonSchema`. The returned text is validated afterwards by
`backend.vision.provider.parse_extraction`; nothing here trusts it.

Transport: TLS verification on (httpx default, never disabled), no redirects,
no proxies from the environment (`trust_env=False`), every phase bounded by
GEMINI_TIMEOUT_SECONDS and the whole exchange by the same deadline while the
body is read, the body capped at MAX_RESPONSE_BYTES. Each request passes the
process-local `VisionRequestGuard` (daily cap + cooldowns, `limits.py`).

Failure mapping (messages never contain the key, the image or response text):

| Upstream                                   | Raised                                     |
|--------------------------------------------|--------------------------------------------|
| 429, quota id "PerDay" (daily quota)       | VisionQuotaExhaustedError (RateLimitedError) |
| 429 otherwise                              | RateLimitedError (Retry-After / RetryInfo) |
| 400 with reason API_KEY_INVALID, 401, 403  | GeminiError `vision_provider_auth_failed`  |
| 404                                        | GeminiError `vision_model_not_found`       |
| other 4xx                                  | GeminiError `vision_request_rejected`      |
| 5xx                                        | GeminiError `vision_upstream_unavailable`  |
| timeout / network failure                  | TimeoutError / ConnectionError             |
| body not JSON, oversized                   | VisionOutputError `vision_output_invalid`  |
| prompt or candidate blocked (safety, ...)  | VisionOutputError `vision_output_blocked`  |
| no candidate / no text                     | `vision_output_invalid` ("empty")          |
| finishReason MAX_TOKENS / other non-STOP   | `vision_output_invalid` ("truncated")      |

No retry is made and no other provider is tried; the caller falls back to manual
entry. Only error codes and HTTP status codes are logged.
"""

import base64
import json
import logging
import re
import time
from collections.abc import Callable

import httpx

from backend.core.errors import ExternalServiceError, RateLimitedError
from backend.vision.config import PROVIDER_NAME, GeminiConfig, GeminiNotConfiguredError
from backend.vision.limits import VisionQuotaExhaustedError, VisionRequestGuard
from backend.vision.provider import VisionInputError, VisionOutputError

logger = logging.getLogger(__name__)

API_BASE = "https://generativelanguage.googleapis.com/v1beta"
MAX_INLINE_IMAGE_BYTES = 15 * 1024 * 1024  # base64 keeps the request under Gemini's 20 MB
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_OUTPUT_TOKENS = 8192
USER_PROMPT = "Extract the chart metadata from this screenshot as JSON."

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_RETRY_DELAY = re.compile(r"(\d{1,6}(?:\.\d{1,9})?)s")
_BLOCK_REASONS = {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII",
                  "IMAGE_SAFETY", "LANGUAGE", "OTHER"}


class GeminiError(ExternalServiceError):
    """A classified Gemini HTTP failure; `code` is the vision error code."""

    def __init__(self, code: str, message: str, *, status_code: int | None):
        super().__init__(message, service=PROVIDER_NAME, status_code=status_code)
        self.code = code


class VisionOutputBlockedError(VisionOutputError):
    """Gemini refused the prompt or the answer (safety, recitation, ...)."""

    code = "vision_output_blocked"


def model_path(model: str) -> str:
    """`models/<id>` for a configured model ("gemini-x" or "models/gemini-x")."""
    name = model.removeprefix("models/")
    if not _MODEL.fullmatch(name):
        raise GeminiNotConfiguredError("Gemini vision is not configured (GEMINI_MODEL)")
    return f"models/{name}"


def _json(body: bytes) -> object:
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None


def _error_details(payload: object) -> tuple[list[dict], str | None]:
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return [], None
    details = error.get("details")
    details = [d for d in details if isinstance(d, dict)] if isinstance(details, list) else []
    status = error.get("status")
    return details, status if isinstance(status, str) else None


def _retry_after(response: httpx.Response, details: list[dict]) -> tuple[float | None, bool]:
    """Seconds from Retry-After or google.rpc.RetryInfo; (None, malformed?)."""
    header = response.headers.get("retry-after")
    if header is not None:
        try:
            seconds = float(header.strip())
        except ValueError:
            return None, True
        return (seconds, False) if seconds >= 0 and seconds == seconds else (None, True)
    for detail in details:
        if str(detail.get("@type", "")).endswith("google.rpc.RetryInfo"):
            match = _RETRY_DELAY.fullmatch(str(detail.get("retryDelay", "")))
            return (float(match.group(1)), False) if match else (None, True)
    return None, False


def _is_daily_quota(details: list[dict]) -> bool:
    for detail in details:
        if not str(detail.get("@type", "")).endswith("google.rpc.QuotaFailure"):
            continue
        violations = detail.get("violations")
        for violation in violations if isinstance(violations, list) else []:
            if not isinstance(violation, dict):
                continue
            ids = f"{violation.get('quotaId', '')} {violation.get('quotaMetric', '')}"
            if "perday" in ids.casefold():
                return True
    return False


def _has_reason(details: list[dict], reason: str) -> bool:
    return any(str(d.get("@type", "")).endswith("google.rpc.ErrorInfo")
               and d.get("reason") == reason for d in details)


def _raise_for_status(response: httpx.Response, body: bytes) -> None:
    status = response.status_code
    if 200 <= status < 300:
        return
    details, _ = _error_details(_json(body))
    if status == 429:
        retry_after, malformed = _retry_after(response, details)
        error_class = VisionQuotaExhaustedError if _is_daily_quota(details) else RateLimitedError
        raise error_class("Gemini quota or rate limit reached", service=PROVIDER_NAME,
                          status_code=status, retry_after=retry_after,
                          retry_after_malformed=malformed)
    if status in (401, 403) or (status == 400 and _has_reason(details, "API_KEY_INVALID")):
        raise GeminiError("vision_provider_auth_failed",
                          "Gemini rejected the configured credentials", status_code=status)
    if status == 404:
        raise GeminiError("vision_model_not_found", "Gemini model not found (GEMINI_MODEL)",
                          status_code=status)
    if 400 <= status < 500:
        raise GeminiError("vision_request_rejected", f"Gemini rejected the request ({status})",
                          status_code=status)
    raise GeminiError("vision_upstream_unavailable", f"Gemini is unavailable ({status})",
                      status_code=status)


def reply_text(payload: object) -> str:
    """The model's answer text from a generateContent response, or a VisionOutputError."""
    if not isinstance(payload, dict):
        raise VisionOutputError("Gemini response is not a JSON object", ["response"])
    feedback = payload.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason"):
        raise VisionOutputBlockedError("Gemini blocked the screenshot",
                                       [f"blocked: {str(feedback['blockReason'])[:40]}"])
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        raise VisionOutputError("Gemini returned no answer", ["empty: no candidates"])
    candidate = candidates[0]
    reason = str(candidate.get("finishReason") or "STOP")
    if reason in _BLOCK_REASONS:
        raise VisionOutputBlockedError("Gemini blocked the answer", [f"blocked: {reason[:40]}"])
    if reason != "STOP":
        raise VisionOutputError("Gemini answer is incomplete", [f"truncated: {reason[:40]}"])
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    texts = [part["text"] for part in parts if isinstance(part, dict)
             and isinstance(part.get("text"), str) and not part.get("thought")
             ] if isinstance(parts, list) else []
    text = "".join(texts)
    if not text.strip():
        raise VisionOutputError("Gemini returned no answer", ["empty: no text"])
    return text


def _send(client: httpx.Client, url: str, headers: dict, body: dict, timeout: float,
          monotonic: Callable[[], float]) -> bytes:
    deadline = monotonic() + timeout
    try:
        with client.stream("POST", url, headers=headers, json=body) as response:
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    raise VisionOutputError("Gemini response is too large",
                                            ["response: too large"])
                if monotonic() > deadline:
                    raise TimeoutError("Gemini request timed out")
                chunks.append(chunk)
            raw = b"".join(chunks)
            _raise_for_status(response, raw)
            return raw
    except httpx.TimeoutException:
        logger.warning("Gemini request timed out")
        raise TimeoutError("Gemini request timed out") from None
    except httpx.HTTPError as exc:  # transport failures; the URL holds no secret
        logger.warning("Gemini request failed: %s", type(exc).__name__)
        raise ConnectionError(f"Gemini request failed ({type(exc).__name__})") from None
    except ExternalServiceError as exc:
        logger.warning("Gemini request failed", extra={
            "vision_error": getattr(exc, "code", "upstream"),
            "upstream_status": exc.status_code})
        raise


def generate_content(path: str, body: dict, config: GeminiConfig, guard: VisionRequestGuard, *,
                     transport: httpx.BaseTransport | None = None, api_base: str = API_BASE,
                     monotonic: Callable[[], float] = time.monotonic) -> str:
    """One `generateContent` request through `guard`; the model's answer text.

    Shared by every Gemini caller (vision and text) so the transport rules of the
    module docstring hold for all of them: key in the `x-goog-api-key` header only,
    TLS verified, no redirects, no proxies from the environment, the timeout and
    response-size limits, exactly one request (no retry), counted by `guard`
    before it is sent. Raises the errors of the module docstring's table; the
    guard sees them unchanged (cooldowns).
    """
    timeout = config.timeout_seconds
    url = f"{api_base}/{path}:generateContent"
    headers = {"x-goog-api-key": config.api_key_value(), "content-type": "application/json"}
    with httpx.Client(transport=transport, timeout=httpx.Timeout(timeout),
                      verify=True, follow_redirects=False, trust_env=False) as client:
        with guard.request(config.max_requests_per_day):
            raw = _send(client, url, headers, body, timeout, monotonic)
    payload = _json(raw)
    if payload is None:
        raise VisionOutputError("Gemini response is not valid JSON", ["response: not JSON"])
    return reply_text(payload)


class GeminiVisionProvider:
    """`VisionProvider` for Gemini (see the module docstring)."""

    name = PROVIDER_NAME

    def __init__(self, config: GeminiConfig, guard: VisionRequestGuard, *,
                 transport: httpx.BaseTransport | None = None, api_base: str = API_BASE,
                 monotonic: Callable[[], float] = time.monotonic):
        self._path = model_path(config.model)
        self.model = self._path.removeprefix("models/")
        self._config, self._guard = config, guard
        self._transport, self._api_base, self._monotonic = transport, api_base, monotonic

    def request_body(self, image: bytes, media_type: str, instructions: str,
                     json_schema: dict) -> dict:
        return {
            "systemInstruction": {"parts": [{"text": instructions}]},
            "contents": [{"role": "user", "parts": [
                {"inlineData": {"mimeType": media_type,
                                "data": base64.b64encode(image).decode("ascii")}},
                {"text": USER_PROMPT},
            ]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": json_schema,
                "temperature": 0,
                "candidateCount": 1,
                "maxOutputTokens": MAX_OUTPUT_TOKENS,
            },
        }

    def extract_json(self, image: bytes, media_type: str, instructions: str,
                     json_schema: dict) -> str:
        if len(image) > MAX_INLINE_IMAGE_BYTES:
            raise VisionInputError("image is too large for Gemini inline data")
        body = self.request_body(image, media_type, instructions, json_schema)
        return generate_content(self._path, body, self._config, self._guard,
                                transport=self._transport, api_base=self._api_base,
                                monotonic=self._monotonic)
