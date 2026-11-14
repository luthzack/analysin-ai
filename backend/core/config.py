"""Application settings.

Values come from environment variables first, then the project's `.env` file.
The `.env` path is resolved from the project root, so behaviour does not depend
on the current working directory. Settings are created lazily on first use
(`get_settings()`), so importing modules never requires configuration.
"""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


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
