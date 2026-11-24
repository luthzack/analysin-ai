"""Gemini implementation of `backend.ai.interpreter.LLMProvider` (AI interpretation).

One `complete_json()` call is exactly one `generateContent` request, sent with the
shared vision transport (`backend.vision.gemini.generate_content`): key in the
`x-goog-api-key` header only, TLS verified, no redirects, `trust_env=False`, the
GEMINI_TIMEOUT_SECONDS deadline, the 1 MiB response cap, no retry. Each request
passes the process-wide Gemini guard (`shared_gemini_guard()`, injected), so text
and vision share one daily count (GEMINI_MAX_REQUESTS_PER_DAY) and one cooldown.
Configuration is the vision configuration (`gemini_config`): no new settings.

The request carries the interpreter's system prompt and user message as text and
asks for JSON matching the interpretation schema (`responseMimeType`,
`responseJsonSchema`, temperature 0). The answer text is returned unchanged:
`interpret()` validates it against `Interpretation` and runs `grounding_issues()`;
nothing here repairs or trusts it.

Failures are re-raised as `InterpretationProviderError` with interpretation codes
(below), always *after* the guard has seen the original error, so cooldowns are
started exactly as for vision. Vision errors and codes are not changed.

| Cause                                         | code                                   |
|-----------------------------------------------|----------------------------------------|
| disabled, key/model missing or invalid, cap 0 | interpretation_provider_unavailable    |
| local daily cap used up                       | interpretation_request_limit_reached   |
| Gemini 429 / rate-limit cooldown              | interpretation_rate_limited            |
| Gemini daily quota / its cooldown             | interpretation_quota_exhausted         |
| 5xx, network failure, other status / cooldown | interpretation_upstream_unavailable    |
| timeout                                       | interpretation_timeout                 |
| 401/403 or invalid key                        | interpretation_provider_auth_failed    |
| 404 (model)                                   | interpretation_model_not_found         |
| other 4xx                                     | interpretation_request_rejected        |
| answer blocked (safety, ...)                  | interpretation_output_blocked          |
| answer empty, truncated, not JSON, too large  | interpretation_output_invalid          |

Messages name the cause only: never the key, request headers or response bodies.
"""

import re
import time
from collections.abc import Callable

import httpx

from backend.ai.interpreter import LLMProvider
from backend.core.errors import (
    AnalysinError,
    ExternalServiceError,
    RateLimitedError,
    ServiceNotConfiguredError,
)
from backend.vision.config import (
    PROVIDER_NAME,
    GeminiConfig,
    GeminiNotConfiguredError,
    gemini_config,
)
from backend.vision.gemini import (
    API_BASE,
    MAX_OUTPUT_TOKENS,
    GeminiError,
    VisionOutputBlockedError,
    generate_content,
    model_path,
)
from backend.vision.limits import (
    QUOTA_EXHAUSTED,
    RATE_LIMITED,
    VisionCooldownError,
    VisionQuotaExhaustedError,
    VisionRequestGuard,
    VisionRequestLimitError,
    shared_gemini_guard,
)
from backend.vision.provider import VisionOutputError

_SETTING = re.compile(r"\((GEMINI_[A-Z_]+)\)")

_HTTP_CODES = {  # GeminiError.code (vision) -> interpretation code
    "vision_provider_auth_failed": "interpretation_provider_auth_failed",
    "vision_model_not_found": "interpretation_model_not_found",
    "vision_request_rejected": "interpretation_request_rejected",
    "vision_upstream_unavailable": "interpretation_upstream_unavailable",
}
_COOLDOWN_CODES = {  # VisionCooldownError.code (the cooldown's reason)
    RATE_LIMITED: "interpretation_rate_limited",
    QUOTA_EXHAUSTED: "interpretation_quota_exhausted",
}


class InterpretationProviderError(AnalysinError):
    """A Gemini text request failed or returned no usable answer.

    `code` is one of the interpretation codes in the module docstring;
    `retry_after` (seconds) is set when known; `issues` lists safe output problems.
    `request_sent` is False when a local guard (daily cap, cooldown) refused the request
    before anything was sent.
    """

    code = "interpretation_upstream_unavailable"

    def __init__(self, code: str, message: str, *, retry_after: float | None = None,
                 issues: list[str] | None = None, request_sent: bool = True):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after
        self.issues = list(issues or [])
        self.request_sent = request_sent


class InterpretationUnavailableError(ServiceNotConfiguredError):
    """Gemini is disabled or not configured for interpretation (nothing was sent)."""

    code = "interpretation_provider_unavailable"


def _unavailable(error: GeminiNotConfiguredError) -> InterpretationUnavailableError:
    match = _SETTING.search(str(error))
    setting = f" ({match.group(1)})" if match else ""
    return InterpretationUnavailableError(f"AI interpretation is unavailable: Gemini is not "
                                          f"enabled or not configured{setting}")


def _translate(error: Exception) -> AnalysinError:
    """The interpretation error for a failure of one guarded Gemini request."""
    if isinstance(error, GeminiNotConfiguredError):
        return _unavailable(error)
    if isinstance(error, VisionRequestLimitError):
        return InterpretationProviderError(
            "interpretation_request_limit_reached",
            "The local daily Gemini request limit is reached (GEMINI_MAX_REQUESTS_PER_DAY)",
            retry_after=error.retry_after, request_sent=False)
    if isinstance(error, VisionCooldownError):
        return InterpretationProviderError(
            _COOLDOWN_CODES.get(error.code, "interpretation_upstream_unavailable"),
            "Gemini requests are paused after an earlier failure; no request sent",
            retry_after=error.retry_after, request_sent=False)
    if isinstance(error, VisionQuotaExhaustedError):
        return InterpretationProviderError("interpretation_quota_exhausted",
                                           "Gemini quota is exhausted",
                                           retry_after=error.retry_after)
    if isinstance(error, RateLimitedError):
        return InterpretationProviderError("interpretation_rate_limited",
                                           "Gemini rate limit reached",
                                           retry_after=error.retry_after)
    if isinstance(error, GeminiError):
        return InterpretationProviderError(
            _HTTP_CODES.get(error.code, "interpretation_upstream_unavailable"),
            f"Gemini request failed (HTTP {error.status_code})")
    if isinstance(error, ExternalServiceError):
        return InterpretationProviderError("interpretation_upstream_unavailable",
                                           "Gemini request failed")
    if isinstance(error, VisionOutputBlockedError):
        return InterpretationProviderError("interpretation_output_blocked",
                                           "Gemini blocked the interpretation answer",
                                           issues=error.issues)
    if isinstance(error, VisionOutputError):
        return InterpretationProviderError("interpretation_output_invalid",
                                           "Gemini returned no usable interpretation answer",
                                           issues=error.issues)
    if isinstance(error, TimeoutError):
        return InterpretationProviderError("interpretation_timeout",
                                           "Gemini did not answer in time")
    if isinstance(error, ConnectionError):
        return InterpretationProviderError("interpretation_upstream_unavailable",
                                           "Gemini could not be reached")
    raise error  # not a provider failure (a bug): never disguised


class GeminiTextProvider:
    """`LLMProvider` for Gemini text generation (see the module docstring)."""

    name = PROVIDER_NAME

    def __init__(self, config: GeminiConfig, guard: VisionRequestGuard, *,
                 transport: httpx.BaseTransport | None = None, api_base: str = API_BASE,
                 monotonic: Callable[[], float] = time.monotonic):
        try:
            self._path = model_path(config.model)
        except GeminiNotConfiguredError as error:
            raise _unavailable(error) from None
        self.model = self._path.removeprefix("models/")
        self._config, self._guard = config, guard
        self._transport, self._api_base, self._monotonic = transport, api_base, monotonic

    def request_body(self, system: str, user: str, json_schema: dict) -> dict:
        return {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": json_schema,
                "temperature": 0,
                "candidateCount": 1,
                "maxOutputTokens": MAX_OUTPUT_TOKENS,
            },
        }

    def complete_json(self, system: str, user: str, json_schema: dict) -> str:
        body = self.request_body(system, user, json_schema)
        try:
            return generate_content(self._path, body, self._config, self._guard,
                                    transport=self._transport, api_base=self._api_base,
                                    monotonic=self._monotonic)
        except (AnalysinError, TimeoutError, ConnectionError) as error:
            raise _translate(error) from None


def gemini_text_provider(settings, *, guard: VisionRequestGuard | None = None,
                         transport: httpx.BaseTransport | None = None) -> GeminiTextProvider:
    """A provider from the Gemini settings, using the process-wide guard by default.

    Raises InterpretationUnavailableError (nothing sent) when Gemini is disabled or
    not configured. `guard` exists for tests; production uses the shared guard.
    """
    try:
        config = gemini_config(settings)
    except GeminiNotConfiguredError as error:
        raise _unavailable(error) from None
    return GeminiTextProvider(config, guard if guard is not None else shared_gemini_guard(),
                              transport=transport)


def _check_protocol(provider: GeminiTextProvider) -> LLMProvider:  # static conformance
    return provider
