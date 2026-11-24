"""Application settings.

Values come from environment variables first, then the project's `.env` file.
The `.env` path is resolved from the project root, so behaviour does not depend
on the current working directory. Settings are created lazily on first use
(`get_settings()`), so importing modules never requires configuration.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Upper bounds for the screenshot limits. Uploads are buffered in memory while they
# are validated, so the byte limit is capped; the pixel ceiling equals Pillow's
# default Image.MAX_IMAGE_PIXELS (checked by tests/test_screenshots.py).
MAX_SCREENSHOT_BYTES_CEILING = 64 * 1024 * 1024
MAX_SCREENSHOT_PIXELS_CEILING = 89_478_485
MAX_GEMINI_TIMEOUT_SECONDS = 120.0


class Settings(BaseSettings):
    APP_ENV: str = "development"
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "text"  # "text" or "json"
    DATABASE_URL: str

    BINANCE_BASE_URL: str = "https://api.binance.com"
    BINANCE_FUTURES_URL: str = "https://fapi.binance.com"

    BYBIT_BASE_URL: str = "https://api.bybit.com"
    OKX_BASE_URL: str = "https://www.okx.com"

    SERVICE_TOKEN: str = ""
    # Workflow runs (backend/workflows, docs/WORKFLOW_RUNS.md): the UiPath robot's own
    # bearer token for the robot-only workflow-run endpoints. Unset, or equal to
    # SERVICE_TOKEN, makes those endpoints answer 503 (fail closed): the roles must be
    # distinguishable. Never logged or returned.
    ROBOT_SERVICE_TOKEN: SecretStr | None = None
    # File-backed workflow-run state. Same rules as SCREENSHOT_STORAGE_DIR: an existing
    # absolute directory outside the repository, never created automatically (503 otherwise).
    WORKFLOW_RUN_STORAGE_DIR: str = "/mnt/d/AnalysinData/workflow-runs"

    # Worker (T6.6, TD-60): refresh the analysed market's candles from the exchange
    # before each live analysis. Off by default, so the worker makes no exchange
    # request unless this is enabled explicitly (e.g. WORKER_REFRESH_MARKET_DATA=true).
    WORKER_REFRESH_MARKET_DATA: bool = False

    # Chart screenshot uploads (T-SS1, docs/SCREENSHOTS.md). The directory must be an
    # existing absolute path outside the repository; it is never created
    # automatically, and an empty, relative, missing or in-repository value makes
    # the screenshot endpoints answer 503 (fail closed).
    SCREENSHOT_STORAGE_DIR: str = "/mnt/d/AnalysinData/screenshots"
    # 16 MiB: a full-screen PNG of a 5K display is typically well below this.
    SCREENSHOT_MAX_BYTES: int = Field(16 * 1024 * 1024, gt=0, le=MAX_SCREENSHOT_BYTES_CEILING)
    # 25 megapixels: covers 6K screens (6016 x 3384 = 20.4 MP). Bounded by Pillow's own
    # decompression-bomb threshold, so that protection is never weakened.
    SCREENSHOT_MAX_PIXELS: int = Field(25_000_000, gt=0, le=MAX_SCREENSHOT_PIXELS_CEILING)

    # Gemini vision extraction (backend/vision; no HTTP transport yet). Off unless
    # GEMINI_ENABLED is true; the key is a SecretStr and never logged or returned.
    GEMINI_ENABLED: bool = False
    GEMINI_API_KEY: SecretStr | None = None
    GEMINI_MODEL: str = Field("", max_length=100)  # required when enabled; no default model
    GEMINI_TIMEOUT_SECONDS: float = Field(30.0, gt=0, le=MAX_GEMINI_TIMEOUT_SECONDS)
    GEMINI_MAX_REQUESTS_PER_DAY: int = Field(100, ge=0, le=100_000)  # local cap; 0 = none allowed

    # Text interpretation provider (backend/ai/providers.py). "gemini" keeps the previous
    # behaviour. "deepseek" is optional, paid (prepaid balance) and also needs
    # DEEPSEEK_ENABLED. Screenshot vision always stays on Gemini. Keys are SecretStr,
    # never logged or returned.
    AI_INTERPRETATION_PROVIDER: Literal["gemini", "deepseek"] = "gemini"
    # MA-18: when true, a workflow interpretation whose primary provider fails for an
    # availability reason (rate limit, quota, local cap, timeout, upstream) tries the
    # other provider once, if it is enabled, configured and its own guard admits the
    # request. Off by default: a second configured key never causes a request by itself.
    AI_INTERPRETATION_FAILOVER_ENABLED: bool = False
    DEEPSEEK_ENABLED: bool = False
    DEEPSEEK_API_KEY: SecretStr | None = None
    DEEPSEEK_MODEL: str = Field("deepseek-flash", max_length=100)
    DEEPSEEK_BASE_URL: str = Field("https://api.deepseek.com", max_length=200)  # official only
    DEEPSEEK_TIMEOUT_SECONDS: float = Field(60.0, gt=0, le=120)
    DEEPSEEK_MAX_OUTPUT_TOKENS: int = Field(8192, ge=1, le=8192)  # as Gemini's cap
    DEEPSEEK_MAX_REQUESTS_PER_DAY: int = Field(2, ge=0, le=1000)  # local cap; 0 = none allowed

    # Market intelligence collectors (backend/intelligence, docs/INTELLIGENCE.md; Phase 2A,
    # not wired into workflow runs yet). Off unless INTELLIGENCE_ENABLED is true, so no
    # collector makes an outbound request by default. Keys are SecretStr, never logged.
    INTELLIGENCE_ENABLED: bool = False
    INTELLIGENCE_HTTP_TIMEOUT_SECONDS: float = Field(10.0, gt=0, le=30)
    INTELLIGENCE_MAX_RESPONSE_BYTES: int = Field(2 * 1024 * 1024, gt=0, le=8 * 1024 * 1024)
    COINGECKO_API_KEY: SecretStr | None = None  # required for project intelligence
    COINGECKO_API_PLAN: Literal["demo", "pro"] = "demo"
    DEFILLAMA_ENABLED: bool = True
    # Keyless CoinPaprika public API for project data (TD-73): off by default; only for
    # registry assets with a hand-checked coinpaprika_id. Public display of its data
    # needs its terms checked first (MANUAL_ACTIONS MA-15).
    COINPAPRIKA_ENABLED: bool = False
    # Controlled demo (Phase 2F.2): a hard per-collection request budget (CoinPaprika <= 2
    # sends, RSS <= 5 sends, every other host 0) and no retries. Enables no source itself.
    INTELLIGENCE_CONTROLLED_DEMO: bool = False
    GDELT_ENABLED: bool = True
    RSS_FEEDS_ENABLED: bool = True
    X_API_BEARER_TOKEN: SecretStr | None = None
    # Set to true only after the X API tier and endpoints were verified by hand; until
    # then the X section is unavailable (access_not_verified) even when a token is set.
    X_API_ACCESS_VERIFIED: bool = False

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings, created on first call. Use get_settings.cache_clear()
    in tests that change the environment."""
    return Settings()


def __getattr__(name: str):
    # Backward compatibility: `from backend.core.config import settings` still works,
    # but the Settings object is only built when first accessed.
    if name == "settings":
        return get_settings()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
