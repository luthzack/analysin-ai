"""Construct exchange adapters from settings."""

from collections.abc import Callable

from backend.core.config import Settings
from backend.core.errors import ValidationError
from backend.exchanges.base import ExchangeAdapter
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


def supported_exchanges() -> list[str]:
    return sorted(_FACTORIES)


def create_adapter(exchange: str, settings: Settings) -> ExchangeAdapter:
    try:
        factory = _FACTORIES[exchange.upper()]
    except KeyError:
        raise ValidationError(
            f"Unsupported exchange {exchange!r}; supported: {', '.join(supported_exchanges())}"
        ) from None
    return factory(settings)
