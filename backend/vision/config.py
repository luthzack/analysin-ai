"""Resolved Gemini settings for a future vision adapter (Phase 1: no HTTP calls).

`gemini_config()` fails closed with GeminiNotConfiguredError (HTTP 503,
`vision_provider_unavailable`) when GEMINI_ENABLED is false (the default), or
the key or model is missing. Messages name the setting, never its value; the
key stays a SecretStr and is only revealed by `GeminiConfig.api_key_value()`
at the point of use (Phase 2 transport).
"""

from dataclasses import dataclass, field

from pydantic import SecretStr

from backend.core.errors import ServiceNotConfiguredError

PROVIDER_NAME = "gemini"


class GeminiNotConfiguredError(ServiceNotConfiguredError):
    code = "vision_provider_unavailable"


@dataclass(frozen=True)
class GeminiConfig:
    model: str
    timeout_seconds: float
    max_requests_per_day: int
    api_key: SecretStr = field(repr=False)

    def api_key_value(self) -> str:
        return self.api_key.get_secret_value()


def gemini_config(settings) -> GeminiConfig:
    if not getattr(settings, "GEMINI_ENABLED", False):
        raise GeminiNotConfiguredError("Gemini vision is disabled (GEMINI_ENABLED)")
    key = getattr(settings, "GEMINI_API_KEY", None)
    if not isinstance(key, SecretStr) or not key.get_secret_value().strip():
        raise GeminiNotConfiguredError("Gemini vision is not configured (GEMINI_API_KEY)")
    model = (getattr(settings, "GEMINI_MODEL", "") or "").strip()
    if not model:
        raise GeminiNotConfiguredError("Gemini vision is not configured (GEMINI_MODEL)")
    if settings.GEMINI_MAX_REQUESTS_PER_DAY == 0:
        raise GeminiNotConfiguredError(
            "Gemini vision has no request allowance (GEMINI_MAX_REQUESTS_PER_DAY)")
    return GeminiConfig(model=model, timeout_seconds=settings.GEMINI_TIMEOUT_SECONDS,
                        max_requests_per_day=settings.GEMINI_MAX_REQUESTS_PER_DAY,
                        api_key=key)
