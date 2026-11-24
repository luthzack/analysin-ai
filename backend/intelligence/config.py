"""Collector configuration, read from Settings (names only in docs; values never logged)."""

from dataclasses import dataclass
from typing import Literal

from pydantic import SecretStr

from backend.core.config import Settings, get_settings


@dataclass(frozen=True)
class IntelligenceConfig:
    enabled: bool = False
    timeout_seconds: float = 10.0
    max_response_bytes: int = 2 * 1024 * 1024
    coingecko_api_key: SecretStr | None = None
    coingecko_plan: Literal["demo", "pro"] = "demo"
    defillama_enabled: bool = True
    coinpaprika_enabled: bool = False
    controlled_demo: bool = False  # hard request budget, no retries
    gdelt_enabled: bool = True
    rss_enabled: bool = True
    x_bearer_token: SecretStr | None = None
    x_access_verified: bool = False

    def __repr__(self) -> str:  # never show secrets, not even masked lengths
        return (f"IntelligenceConfig(enabled={self.enabled}, coingecko_key="
                f"{'set' if self.has_coingecko_key else 'unset'}, x_token="
                f"{'set' if self.has_x_token else 'unset'}, "
                f"x_access_verified={self.x_access_verified}, "
                f"coinpaprika_enabled={self.coinpaprika_enabled}, "
                f"controlled_demo={self.controlled_demo})")

    @property
    def has_coingecko_key(self) -> bool:
        return self.coingecko_api_key is not None and bool(
            self.coingecko_api_key.get_secret_value().strip())

    @property
    def has_x_token(self) -> bool:
        return self.x_bearer_token is not None and bool(
            self.x_bearer_token.get_secret_value().strip())


def intelligence_config(settings: Settings | None = None) -> IntelligenceConfig:
    """Config from Settings; a setting that is absent counts as its (off) default."""
    s = settings or get_settings()
    d = IntelligenceConfig()

    def get(name: str, default):
        return getattr(s, name, default)

    return IntelligenceConfig(
        enabled=bool(get("INTELLIGENCE_ENABLED", d.enabled)),
        timeout_seconds=get("INTELLIGENCE_HTTP_TIMEOUT_SECONDS", d.timeout_seconds),
        max_response_bytes=get("INTELLIGENCE_MAX_RESPONSE_BYTES", d.max_response_bytes),
        coingecko_api_key=get("COINGECKO_API_KEY", None),
        coingecko_plan=get("COINGECKO_API_PLAN", d.coingecko_plan),
        defillama_enabled=bool(get("DEFILLAMA_ENABLED", d.defillama_enabled)),
        coinpaprika_enabled=get("COINPAPRIKA_ENABLED", False) is True,
        controlled_demo=get("INTELLIGENCE_CONTROLLED_DEMO", False) is True,
        gdelt_enabled=bool(get("GDELT_ENABLED", d.gdelt_enabled)),
        rss_enabled=bool(get("RSS_FEEDS_ENABLED", d.rss_enabled)),
        x_bearer_token=get("X_API_BEARER_TOKEN", None),
        x_access_verified=get("X_API_ACCESS_VERIFIED", False) is True,
    )
