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

from backend.market.candles import Candle, dedupe_candles
from backend.market.intervals import ensure_utc


class MarketType(StrEnum):
    SPOT = "SPOT"
    PERP_LINEAR = "PERP_LINEAR"  # perpetual, margined/settled in the quote asset
    PERP_INVERSE = "PERP_INVERSE"  # perpetual, margined/settled in the base asset
    FUTURE = "FUTURE"  # dated delivery contract


class PaginationMode(StrEnum):
    """How an adapter's fetch_candles(start, end, limit) behaves; the paging loop
    in backend.ingestion.fetching depends on it.

    NEXT_AVAILABLE: returns up to `limit` of the earliest candles with
        open_time >= start, skipping over periods without data (Binance).
        An empty page means there is no data at all in [start, end].
    FIXED_WINDOW: returns the candles in the time window
        [start, start + (limit - 1) * interval] only (Bybit, OKX). An empty page
        means only that this window is empty; later windows may have data.
    """

    NEXT_AVAILABLE = "NEXT_AVAILABLE"
    FIXED_WINDOW = "FIXED_WINDOW"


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
    pagination: PaginationMode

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
        """Return candles with open_time in [start, end], honouring `pagination`.

        Implementations must return:
        - Candle objects already checked with validate_candle(candle, interval);
        - open_time values aligned to `interval` (UTC, timezone-aware);
        - candles ordered oldest first, at most one per open_time;
        - only candles with start <= open_time (and open_time <= end when `end`
          is given).
        Which candles a page covers (and what an empty page means) is defined by
        `pagination`; see PaginationMode. Implementations should finish with
        normalize_page(). fetch_candle_range additionally drops out-of-range
        candles and de-duplicates across pages, but does not re-validate candles.
        """
        ...


def normalize_page(
    candles: list[Candle], start: datetime, end: datetime | None
) -> list[Candle]:
    """Enforce the ordering, bounds and uniqueness parts of the fetch_candles
    contract on an already-validated page.

    Drops candles outside [start, end] and collapses duplicate open times with
    dedupe_candles (closed beats open, otherwise the later row wins); the result
    is sorted oldest first.
    """
    start = ensure_utc(start)
    end = None if end is None else ensure_utc(end)
    in_range = [c for c in candles if start <= c.open_time and (end is None or c.open_time <= end)]
    return dedupe_candles(in_range)
