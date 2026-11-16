"""Binance public market data adapter (spot and USDⓈ-M futures).

Endpoints used (public, no API key):
- Spot:     GET /api/v3/exchangeInfo, GET /api/v3/klines   (max 1000 candles/request)
- USDⓈ-M:   GET /fapi/v1/exchangeInfo, GET /fapi/v1/klines (max 1500 candles/request)

Kline array layout: [open_time_ms, open, high, low, close, base_volume,
close_time_ms, quote_volume, trade_count, taker_buy_base, taker_buy_quote, ignore]
"""

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.core.errors import ExternalServiceError, ValidationError
from backend.exchanges.base import InstrumentInfo, MarketType, PaginationMode, normalize_page
from backend.exchanges.http import ExchangeHttpClient
from backend.market.candles import Candle, validate_candle
from backend.market.intervals import INTERVALS, ensure_utc, from_millis, interval_delta, to_millis

EXCHANGE = "BINANCE"
# Binance klines accept every shared interval (the interval string is sent as is).
SUPPORTED_INTERVALS: frozenset[str] = frozenset(INTERVALS)

_SPOT_LIMIT = 1000
_FUTURES_LIMIT = 1500


class BinanceAdapter:
    name = EXCHANGE
    pagination = PaginationMode.NEXT_AVAILABLE

    def __init__(
        self,
        spot_client: ExchangeHttpClient,
        futures_client: ExchangeHttpClient,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._clients = {MarketType.SPOT: spot_client, MarketType.PERP_LINEAR: futures_client}
        self._now = now

    def supported_market_types(self) -> frozenset[MarketType]:
        return frozenset(self._clients)

    def max_candles_per_request(self, market_type: MarketType) -> int:
        self._client(market_type)
        return _SPOT_LIMIT if market_type is MarketType.SPOT else _FUTURES_LIMIT

    def close(self) -> None:
        for client in self._clients.values():
            client.close()

    def _client(self, market_type: MarketType) -> ExchangeHttpClient:
        try:
            return self._clients[market_type]
        except KeyError:
            raise ValidationError(f"Binance adapter does not support {market_type}") from None

    @staticmethod
    def _paths(market_type: MarketType) -> tuple[str, str]:
        if market_type is MarketType.SPOT:
            return "/api/v3/exchangeInfo", "/api/v3/klines"
        return "/fapi/v1/exchangeInfo", "/fapi/v1/klines"

    # -- instruments -------------------------------------------------------

    def fetch_instruments(self, market_type: MarketType) -> list[InstrumentInfo]:
        client = self._client(market_type)
        info_path, _ = self._paths(market_type)
        data = client.get_json(info_path)
        try:
            symbols = data["symbols"]
        except (KeyError, TypeError):
            raise ExternalServiceError(
                "Binance exchangeInfo response has no 'symbols'", service=EXCHANGE
            ) from None

        instruments: list[InstrumentInfo] = []
        for raw in symbols:
            parsed = self._parse_instrument(raw, market_type)
            if parsed is not None:
                instruments.append(parsed)
        return instruments

    @staticmethod
    def _parse_instrument(raw: dict[str, Any], requested: MarketType) -> InstrumentInfo | None:
        filters = {f.get("filterType"): f for f in raw.get("filters", [])}
        tick = _optional_decimal(filters.get("PRICE_FILTER", {}).get("tickSize"))
        step = _optional_decimal(filters.get("LOT_SIZE", {}).get("stepSize"))

        if requested is MarketType.SPOT:
            market_type = MarketType.SPOT
            settle = None
            is_trading = raw.get("status") == "TRADING"
        else:
            # Dated delivery contracts (CURRENT_QUARTER, ...) are not supported yet.
            if raw.get("contractType") != "PERPETUAL":
                return None
            market_type = MarketType.PERP_LINEAR
            settle = raw.get("marginAsset")
            is_trading = raw.get("status") == "TRADING"

        return InstrumentInfo(
            exchange=EXCHANGE,
            market_type=market_type,
            native_symbol=raw["symbol"],
            base_asset_code=raw["baseAsset"],
            quote_asset_code=raw["quoteAsset"],
            settle_asset_code=settle,
            is_trading=is_trading,
            tick_size=tick,
            step_size=step,
            contract_size=None,
        )

    # -- candles -----------------------------------------------------------

    def fetch_candles(
        self,
        market_type: MarketType,
        native_symbol: str,
        interval: str,
        start: datetime,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[Candle]:
        client = self._client(market_type)
        interval_delta(interval)  # validates interval
        max_limit = self.max_candles_per_request(market_type)
        limit = max_limit if limit is None else limit
        if not 1 <= limit <= max_limit:
            raise ValidationError(f"limit must be between 1 and {max_limit}")

        params: dict[str, Any] = {
            "symbol": native_symbol,
            "interval": interval,
            "startTime": to_millis(ensure_utc(start)),
            "limit": limit,
        }
        if end is not None:
            params["endTime"] = to_millis(ensure_utc(end))

        _, klines_path = self._paths(market_type)
        rows = client.get_json(klines_path, params=params)
        if not isinstance(rows, list):
            raise ExternalServiceError("Binance klines response is not a list", service=EXCHANGE)

        now = ensure_utc(self._now())
        candles = [validate_candle(self._parse_kline(row, now), interval) for row in rows]
        return normalize_page(candles, start, end)

    @staticmethod
    def _parse_kline(row: list[Any], now: datetime) -> Candle:
        try:
            close_time = from_millis(row[6])
            return Candle(
                open_time=from_millis(row[0]),
                close_time=close_time,
                open=Decimal(row[1]),
                high=Decimal(row[2]),
                low=Decimal(row[3]),
                close=Decimal(row[4]),
                base_volume=Decimal(row[5]),
                quote_volume=Decimal(row[7]),
                trade_count=int(row[8]),
                is_closed=close_time < now,
            )
        except (IndexError, TypeError, ValueError, InvalidOperation):
            raise ValidationError("Malformed Binance kline row") from None


def _optional_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result > 0 else None
