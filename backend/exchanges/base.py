"""Exchange-neutral adapter contract.

Ingestion and analysis code depend only on this module, never on a concrete
exchange. Adding Bybit or OKX means implementing ExchangeAdapter and
registering it in backend.exchanges.registry.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol, runtime_checkable

from backend.market.candles import Candle


class MarketType(StrEnum):
    SPOT = "SPOT"
    PERP_LINEAR = "PERP_LINEAR"  # perpetual, margined/settled in the quote asset
    PERP_INVERSE = "PERP_INVERSE"  # perpetual, margined/settled in the base asset
    FUTURE = "FUTURE"  # dated delivery contract


@dataclass(frozen=True, slots=True)
class InstrumentInfo:
    """An exchange-specific tradable instrument, before mapping to global assets.

    Asset codes are the exchange's own codes (e.g. "BTC", "USDT"); mapping them
    to Asset rows is an explicit, separate step because codes are not unique
    identifiers of assets.
    """

    exchange: str
    market_type: MarketType
    native_symbol: str
    base_asset_code: str
    quote_asset_code: str
    settle_asset_code: str | None
    is_trading: bool
    tick_size: Decimal | None
    step_size: Decimal | None
    contract_size: Decimal | None = None


@runtime_checkable
class ExchangeAdapter(Protocol):
    name: str

    def supported_market_types(self) -> frozenset[MarketType]: ...

    def max_candles_per_request(self, market_type: MarketType) -> int: ...

    def fetch_instruments(self, market_type: MarketType) -> list[InstrumentInfo]: ...

    def fetch_candles(
        self,
        market_type: MarketType,
        native_symbol: str,
        interval: str,
        start: datetime,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[Candle]:
        """Return candles with open_time in [start, end], oldest first."""
        ...
