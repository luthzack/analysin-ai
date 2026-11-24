"""Construct exchange adapters from settings."""

from collections.abc import Callable

from backend.core.config import Settings
from backend.core.errors import ValidationError
from backend.exchanges.base import ExchangeAdapter
from backend.exchanges import binance, bybit, okx
from backend.exchanges.binance import BinanceAdapter
from backend.exchanges.bybit import BybitAdapter
from backend.exchanges.http import ExchangeHttpClient
from backend.exchanges.okx import OkxAdapter


def _binance(settings: Settings) -> BinanceAdapter:
    return BinanceAdapter(
        spot_client=ExchangeHttpClient("BINANCE", settings.BINANCE_BASE_URL),
        futures_client=ExchangeHttpClient("BINANCE", settings.BINANCE_FUTURES_URL),
    )


def _bybit(settings: Settings) -> BybitAdapter:
    return BybitAdapter(ExchangeHttpClient("BYBIT", settings.BYBIT_BASE_URL))


def _okx(settings: Settings) -> OkxAdapter:
    return OkxAdapter(ExchangeHttpClient("OKX", settings.OKX_BASE_URL))


_FACTORIES: dict[str, Callable[[Settings], ExchangeAdapter]] = {
    "BINANCE": _binance,
    "BYBIT": _bybit,
    "OKX": _okx,
}


# The settings each factory reads: the base URL of every HTTP client it creates
# (the Binance adapter always creates its futures client, also for SPOT use), so
# callers can validate them before any adapter exists (backend/jobs/refresh.py).
ADAPTER_URL_SETTINGS: dict[str, tuple[str, ...]] = {
    "BINANCE": ("BINANCE_BASE_URL", "BINANCE_FUTURES_URL"),
    "BYBIT": ("BYBIT_BASE_URL",),
    "OKX": ("OKX_BASE_URL",),
}


_INTERVALS: dict[str, frozenset[str]] = {
    "BINANCE": binance.SUPPORTED_INTERVALS,
    "BYBIT": bybit.SUPPORTED_INTERVALS,
    "OKX": okx.SUPPORTED_INTERVALS,
}


def supported_exchanges() -> list[str]:
    return sorted(_FACTORIES)


def supported_intervals(exchange: str) -> frozenset[str]:
    """Candle intervals the exchange's adapter accepts (exact, upper-case exchange name)."""
    try:
        return _INTERVALS[exchange]
    except KeyError:
        raise ValidationError(
            f"Unsupported exchange {exchange!r}; supported: {', '.join(supported_exchanges())}"
        ) from None


def create_adapter(exchange: str, settings: Settings) -> ExchangeAdapter:
    try:
        factory = _FACTORIES[exchange.upper()]
    except KeyError:
        raise ValidationError(
            f"Unsupported exchange {exchange!r}; supported: {', '.join(supported_exchanges())}"
        ) from None
    return factory(settings)
