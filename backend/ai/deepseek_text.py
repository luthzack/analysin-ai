"""DeepSeek implementation of `backend.ai.interpreter.LLMProvider` (text interpretation only).

Optional and off by default. Used only when `DEEPSEEK_ENABLED=true` and either
`AI_INTERPRETATION_PROVIDER=deepseek` or, with `AI_INTERPRETATION_FAILOVER_ENABLED=true`, as
the one-time alternate after a Gemini availability failure (see `backend.ai.providers`).
Screenshot vision stays on Gemini.

One `complete_json()` call is exactly one `POST {base}/chat/completions` request (OpenAI
format, https://api-docs.deepseek.com): key in the `Authorization` header only, TLS
verified, no redirects, `trust_env=False`, a deadline over the whole response
(DEEPSEEK_TIMEOUT_SECONDS), a 1 MiB response cap, a bounded `max_tokens`
(DEEPSEEK_MAX_OUTPUT_TOKENS), thinking mode disabled, temperature 0, JSON mode
(`response_format: json_object`), no streaming and no retry. The base URL must be the
official `https://api.deepseek.com` (anything else: unavailable, nothing sent), so the key
can only ever go to DeepSeek.

DeepSeek's JSON mode has no schema parameter, so the interpretation's JSON schema is
appended to the system message. The answer text is returned unchanged after checking it is
a JSON object; the interpreter then validates it against the schema and runs the same
grounding checks as for Gemini. Nothing is repaired.

A process-local daily cap (DEEPSEEK_MAX_REQUESTS_PER_DAY, UTC day, 0 = none) is counted
before each request is sent, failures included. It is separate from the Gemini guard.

| Cause                                                     | code                                 |
|-----------------------------------------------------------|--------------------------------------|
| disabled, key/model/base URL missing or invalid, cap 0    | interpretation_provider_unavailable  |
| local daily cap used up                                   | interpretation_request_limit_reached |
| 401 / 403                                                 | interpretation_provider_auth_failed  |
| 402 (insufficient balance)                                | interpretation_quota_exhausted       |
| 429                                                       | interpretation_rate_limited          |
| 404                                                       | interpretation_model_not_found       |
| 400 / 422 / other 4xx                                     | interpretation_request_rejected      |
| 5xx, network failure, other status, resource/aborted stop | interpretation_upstream_unavailable  |
| timeout                                                   | interpretation_timeout               |
| finish_reason content_filter                              | interpretation_output_blocked        |
| blank, truncated (length), not JSON, too large            | interpretation_output_invalid        |

Messages name the cause only: never the key, request headers or response bodies.
"""

import json
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
from pydantic import SecretStr

from backend.ai.gemini_text import InterpretationProviderError, InterpretationUnavailableError
from backend.ai.interpreter import LLMProvider

logger = logging.getLogger(__name__)

PROVIDER_NAME = "deepseek"
OFFICIAL_BASE_URL = "https://api.deepseek.com"
CHAT_PATH = "/chat/completions"
DEFAULT_MODEL = "deepseek-flash"
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_TIMEOUT_SECONDS = 120.0
MAX_OUTPUT_TOKENS_CEILING = 8192

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")

_STATUS_CODES = {
    401: "interpretation_provider_auth_failed",
    403: "interpretation_provider_auth_failed",
    402: "interpretation_quota_exhausted",
    404: "interpretation_model_not_found",
    429: "interpretation_rate_limited",
}
_STATUS_TEXT = {
    "interpretation_provider_auth_failed": "DeepSeek refused the credentials",
    "interpretation_quota_exhausted": "DeepSeek balance is insufficient",
    "interpretation_model_not_found": "DeepSeek model not found",
    "interpretation_rate_limited": "DeepSeek rate limit reached",
    "interpretation_request_rejected": "DeepSeek rejected the request",
    "interpretation_upstream_unavailable": "DeepSeek is unavailable",
}


def _unavailable(setting: str) -> InterpretationUnavailableError:
    return InterpretationUnavailableError(
        f"AI interpretation is unavailable: DeepSeek is not enabled or not configured "
        f"({setting})")


@dataclass(frozen=True)
class DeepSeekConfig:
    api_key: SecretStr = field(repr=False)
    model: str
    timeout_seconds: float
    max_output_tokens: int
    max_requests_per_day: int

    def api_key_value(self) -> str:
        return self.api_key.get_secret_value()


def deepseek_config(settings) -> DeepSeekConfig:
    """Validated DeepSeek settings; InterpretationUnavailableError (nothing sent) otherwise."""
    if getattr(settings, "DEEPSEEK_ENABLED", False) is not True:
        raise _unavailable("DEEPSEEK_ENABLED")
    key = getattr(settings, "DEEPSEEK_API_KEY", None)
    if not isinstance(key, SecretStr) or not key.get_secret_value().strip():
        raise _unavailable("DEEPSEEK_API_KEY")
    model = str(getattr(settings, "DEEPSEEK_MODEL", "") or "").strip()
    if not _MODEL.fullmatch(model):
        raise _unavailable("DEEPSEEK_MODEL")
    base = str(getattr(settings, "DEEPSEEK_BASE_URL", "") or "").strip().rstrip("/")
    if base != OFFICIAL_BASE_URL:
        raise _unavailable("DEEPSEEK_BASE_URL")
    timeout = getattr(settings, "DEEPSEEK_TIMEOUT_SECONDS", None)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
            or not 0 < timeout <= MAX_TIMEOUT_SECONDS:
        raise _unavailable("DEEPSEEK_TIMEOUT_SECONDS")
    tokens = getattr(settings, "DEEPSEEK_MAX_OUTPUT_TOKENS", None)
    if isinstance(tokens, bool) or not isinstance(tokens, int) \
            or not 1 <= tokens <= MAX_OUTPUT_TOKENS_CEILING:
        raise _unavailable("DEEPSEEK_MAX_OUTPUT_TOKENS")
    cap = getattr(settings, "DEEPSEEK_MAX_REQUESTS_PER_DAY", None)
    if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
        raise _unavailable("DEEPSEEK_MAX_REQUESTS_PER_DAY")
    return DeepSeekConfig(key, model, float(timeout), tokens, cap)


class DeepSeekRequestGuard:
    """Process-local daily request count (UTC day), checked and counted before sending."""

    def __init__(self, *, wall_clock: Callable[[], float] = time.time):
        self._wall_clock = wall_clock
        self._lock = threading.Lock()
        self._day: str | None = None
        self._count = 0

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._wall_clock(), UTC)

    def used_today(self) -> int:
        with self._lock:
            return self._count if self._day == self._now().date().isoformat() else 0

    def admit(self, limit: int) -> None:
        with self._lock:
            now = self._now()
            today = now.date().isoformat()
            if self._day != today:
                self._day, self._count = today, 0
            if self._count >= limit:
                midnight = datetime(now.year, now.month, now.day, tzinfo=UTC) + timedelta(days=1)
                raise InterpretationProviderError(
                    "interpretation_request_limit_reached",
                    "The local daily DeepSeek request limit is reached "
                    "(DEEPSEEK_MAX_REQUESTS_PER_DAY)",
                    retry_after=max((midnight - now).total_seconds(), 1.0),
                    request_sent=False)
            self._count += 1


_SHARED_GUARD = DeepSeekRequestGuard()


def shared_deepseek_guard() -> DeepSeekRequestGuard:
    return _SHARED_GUARD


def _fail(code: str, message: str | None = None, *, issues: list[str] | None = None,
          retry_after: float | None = None) -> InterpretationProviderError:
    return InterpretationProviderError(code, message or _STATUS_TEXT[code], issues=issues,
                                       retry_after=retry_after)


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after", "").strip()
    if re.fullmatch(r"\d{1,6}(\.\d{1,3})?", value):
        return float(value)
    return None


def _status_error(response: httpx.Response) -> InterpretationProviderError:
    status = response.status_code
    if status in _STATUS_CODES:
        code = _STATUS_CODES[status]
    elif 400 <= status < 500:
        code = "interpretation_request_rejected"
    else:
        code = "interpretation_upstream_unavailable"
    retry = _retry_after(response) if status == 429 else None
    return _fail(code, f"{_STATUS_TEXT[code]} (HTTP {status})", retry_after=retry)


def answer_text(payload: object) -> str:
    """The JSON answer of a chat completion, or InterpretationProviderError."""
    if not isinstance(payload, dict):
        raise _fail("interpretation_output_invalid", "DeepSeek returned no usable answer",
                    issues=["response: not an object"])
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise _fail("interpretation_output_invalid", "DeepSeek returned no usable answer",
                    issues=["response: no choices"])
    choice = choices[0]
    reason = choice.get("finish_reason")
    if reason == "content_filter":
        raise _fail("interpretation_output_blocked", "DeepSeek blocked the interpretation answer",
                    issues=["finish_reason: content_filter"])
    if reason in ("insufficient_system_resource", "aborted"):
        raise _fail("interpretation_upstream_unavailable",
                    "DeepSeek interrupted the answer")
    if reason == "length":
        raise _fail("interpretation_output_invalid", "DeepSeek answer was truncated",
                    issues=["finish_reason: length"])
    if reason != "stop":
        raise _fail("interpretation_output_invalid", "DeepSeek returned no usable answer",
                    issues=["finish_reason: unexpected"])
    message = choice.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise _fail("interpretation_output_invalid", "DeepSeek returned an empty answer",
                    issues=["content: empty"])
    text = content.strip()
    try:
        document = json.loads(text)
    except ValueError:
        raise _fail("interpretation_output_invalid", "DeepSeek answer is not JSON",
                    issues=["content: not JSON"]) from None
    if not isinstance(document, dict):
        raise _fail("interpretation_output_invalid", "DeepSeek answer is not a JSON object",
                    issues=["content: not an object"])
    return text


def system_message(system: str, json_schema: dict) -> str:
    """The interpreter's system prompt plus the schema (JSON mode has no schema parameter)."""
    schema = json.dumps(json_schema, sort_keys=True, separators=(",", ":"))
    return (f"{system}\nReturn one JSON object only, valid against this JSON schema "
            f"(no prose, no code fences):\n{schema}")


class DeepSeekTextProvider:
    """`LLMProvider` for DeepSeek chat completions (see the module docstring)."""

    name = PROVIDER_NAME

    def __init__(self, config: DeepSeekConfig, guard: DeepSeekRequestGuard, *,
                 transport: httpx.BaseTransport | None = None,
                 monotonic: Callable[[], float] = time.monotonic):
        self.model = config.model
        self._config, self._guard = config, guard
        self._transport, self._monotonic = transport, monotonic

    def request_body(self, system: str, user: str, json_schema: dict) -> dict:
        return {
            "model": self._config.model,
            "messages": [{"role": "system", "content": system_message(system, json_schema)},
                         {"role": "user", "content": user}],
            "response_format": {"type": "json_object"},
            "thinking": {"type": "disabled"},
            "temperature": 0,
            "max_tokens": self._config.max_output_tokens,
            "stream": False,
        }

    def _send(self, body: dict) -> bytes:
        timeout = self._config.timeout_seconds
        deadline = self._monotonic() + timeout
        headers = {"Authorization": f"Bearer {self._config.api_key_value()}",
                   "Content-Type": "application/json", "Accept": "application/json"}
        with httpx.Client(transport=self._transport, timeout=httpx.Timeout(timeout),
                          verify=True, follow_redirects=False, trust_env=False) as client:
            with client.stream("POST", OFFICIAL_BASE_URL + CHAT_PATH, headers=headers,
                               json=body) as response:
                if response.status_code != 200:
                    raise _status_error(response)
                chunks, size = [], 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise _fail("interpretation_output_invalid",
                                    "DeepSeek response is too large",
                                    issues=["response: too large"])
                    if self._monotonic() > deadline:
                        raise TimeoutError
                    chunks.append(chunk)
                return b"".join(chunks)

    def complete_json(self, system: str, user: str, json_schema: dict) -> str:
        body = self.request_body(system, user, json_schema)
        self._guard.admit(self._config.max_requests_per_day)  # counted before sending
        try:
            raw = self._send(body)
        except InterpretationProviderError as exc:
            logger.warning("DeepSeek request failed", extra={"interpretation_error": exc.code})
            raise
        except (TimeoutError, httpx.TimeoutException):
            logger.warning("DeepSeek request timed out")
            raise _fail("interpretation_timeout", "DeepSeek did not answer in time") from None
        except httpx.HTTPError as exc:  # transport failure; never the request or headers
            logger.warning("DeepSeek request failed: %s", type(exc).__name__)
            raise _fail("interpretation_upstream_unavailable",
                        "DeepSeek could not be reached") from None
        try:
            payload = json.loads(raw)
        except ValueError:
            raise _fail("interpretation_output_invalid", "DeepSeek response is not JSON",
                        issues=["response: not JSON"]) from None
        return answer_text(payload)


def deepseek_text_provider(settings, *, guard: DeepSeekRequestGuard | None = None,
                           transport: httpx.BaseTransport | None = None) -> DeepSeekTextProvider:
    """A provider from the DeepSeek settings (InterpretationUnavailableError: nothing sent)."""
    return DeepSeekTextProvider(deepseek_config(settings),
                                guard if guard is not None else shared_deepseek_guard(),
                                transport=transport)


def _check_protocol(provider: DeepSeekTextProvider) -> LLMProvider:  # static conformance
    return provider
