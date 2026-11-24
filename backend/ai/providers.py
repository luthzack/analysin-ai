"""Choose the text interpretation provider(s) from settings.

`AI_INTERPRETATION_PROVIDER` is "gemini" (default: exactly the previous behaviour) or
"deepseek" (also needs DEEPSEEK_ENABLED and its settings). The choice is read per request
from the settings object; a selected provider that is disabled or misconfigured raises
InterpretationUnavailableError and nothing is sent.

Failover (MA-18, opt-in): with `AI_INTERPRETATION_FAILOVER_ENABLED=true`,
`failover_provider()` builds the *other* provider (gemini <-> deepseek) for the
multi-source interpreter, which uses it at most once and only after the primary failed
for an availability reason (`FAILOVER_CODES`). Off by default: a second configured key
never causes a request on its own. Screenshot vision is not affected (always Gemini).
"""

from backend.ai.deepseek_text import deepseek_text_provider
from backend.ai.gemini_text import InterpretationUnavailableError, gemini_text_provider
from backend.ai.interpreter import LLMProvider

GEMINI = "gemini"
DEEPSEEK = "deepseek"
_ALTERNATE = {GEMINI: DEEPSEEK, DEEPSEEK: GEMINI}

# Provider failures that say "this provider cannot answer now" (not "the answer or the
# request is wrong"): only these move on to the alternate provider.
FAILOVER_CODES: frozenset[str] = frozenset({
    "interpretation_rate_limited",            # 429 / rate-limit cooldown
    "interpretation_quota_exhausted",         # provider quota, DeepSeek 402 balance
    "interpretation_request_limit_reached",   # the primary's own local daily cap
    "interpretation_timeout",
    "interpretation_upstream_unavailable",    # 5xx, network failure, interrupted answer
})


def _build(choice: str, settings) -> LLMProvider:
    if choice == GEMINI:
        return gemini_text_provider(settings)
    if choice == DEEPSEEK:
        return deepseek_text_provider(settings)
    raise InterpretationUnavailableError(
        "AI interpretation is unavailable: unknown provider (AI_INTERPRETATION_PROVIDER)")


def interpretation_provider(settings) -> LLMProvider:
    return _build(getattr(settings, "AI_INTERPRETATION_PROVIDER", GEMINI), settings)


def failover_enabled(settings) -> bool:
    return getattr(settings, "AI_INTERPRETATION_FAILOVER_ENABLED", False) is True


def failover_provider(settings, primary_name: str) -> LLMProvider | None:
    """The alternate provider, or None when failover is off or there is no alternate.

    Raises InterpretationUnavailableError (nothing sent) when the alternate is disabled
    or not configured. Building it sends nothing; its own guard is applied per request.
    """
    if not failover_enabled(settings):
        return None
    alternate = _ALTERNATE.get(primary_name)
    if alternate is None:
        return None
    return _build(alternate, settings)
