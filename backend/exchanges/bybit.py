"""Bybit V5 public market data adapter (spot and USDT/USDC linear perpetuals).

Endpoints used (public, no API key), all on one base URL:
- GET /v5/market/instruments-info?category=spot|linear  (cursor-paginated)
- GET /v5/market/kline?category&symbol&interval&start&end&limit  (max 1000)

Bybit specifics handled here:
- Errors arrive as HTTP 200 with a non-zero `retCode` (10006 = rate limited).
- Kline rows are [start_ms, open, high, low, close, volume, turnover], newest
  first. There is no close time and no trade count.
- Bybit has no 8h interval.
- Each request window is capped at `limit` candles, so the result does not
  depend on which end of an oversized range Bybit anchors to.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.core.errors import ExternalServiceError, RateLimitedError, ValidationError
from backend.exchanges.base import InstrumentInfo, MarketType, PaginationMode, normalize_page
from backend.exchanges.http import ExchangeHttpClient
from backend.market.candles import Candle, validate_candle
from backend.market.intervals import ensure_utc, from_millis, interval_delta, to_millis

EXCHANGE = "BYBIT"

_LIMIT = 1000
_ONE_MS = timedelta(milliseconds=1)
_MAX_INSTRUMENT_PAGES = 50
_RATE_LIMIT_CODES = {10006, 10018}
_CATEGORY = {MarketType.SPOT: "spot", MarketType.PERP_LINEAR: "linear"}
_INTERVAL = {
    "1m": "1", "3m": "3", "5m": "5", "15m": "15", "30m": "30",
    "1h": "60", "2h": "120", "4h": "240", "6h": "360", "12h": "720",
    "1d": "D", "1w": "W",
}
SUPPORTED_INTERVALS: frozenset[str] = frozenset(_INTERVAL)  # no "8h" on Bybit


class BybitAdapter:
    name = EXCHANGE
    pagination = PaginationMode.FIXED_WINDOW

    def __init__(
        self,
        client: ExchangeHttpClient,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._client = client
        self._now = now

    def supported_market_types(self) -> frozenset[MarketType]:
        return frozenset(_CATEGORY)

    def max_candles_per_request(self, market_type: MarketType) -> int:
        self._category(market_type)
        return _LIMIT

    def close(self) -> None:
        self._client.close()

    @staticmethod
    def _category(market_type: MarketType) -> str:
        try:
            return _CATEGORY[market_type]
        except KeyError:
            raise ValidationError(f"Bybit adapter does not support {market_type}") from None

    def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        body = self._client.get_json(path, params=params)
        if not isinstance(body, dict) or "retCode" not in body:
            raise ExternalServiceError(f"Bybit returned an unexpected body for {path}",
                                       service=EXCHANGE)
        code = body["retCode"]
        if code != 0:
            error_cls = RateLimitedError if code in _RATE_LIMIT_CODES else ExternalServiceError
            raise error_cls(f"Bybit error retCode={code} for {path}", service=EXCHANGE)
        result = body.get("result")
        if not isinstance(result, dict):
            raise ExternalServiceError(f"Bybit response for {path} has no result",
                                       service=EXCHANGE)
        return result

    # -- instruments -------------------------------------------------------

    def fetch_instruments(self, market_type: MarketType) -> list[InstrumentInfo]:
        category = self._category(market_type)
        instruments: list[InstrumentInfo] = []
        cursor = ""
        for _ in range(_MAX_INSTRUMENT_PAGES):
            params: dict[str, Any] = {"category": category, "limit": _LIMIT}
            if cursor:
                params["cursor"] = cursor
            result = self._get("/v5/market/instruments-info", params)
            for raw in result.get("list", []):
                parsed = self._parse_instrument(raw, market_type)
                if parsed is not None:
                    instruments.append(parsed)
            cursor = result.get("nextPageCursor") or ""
            if not cursor:
                return instruments
        raise ExternalServiceError("Bybit instrument pagination did not terminate",
                                   service=EXCHANGE)

    @staticmethod
    def _parse_instrument(raw: dict[str, Any], market_type: MarketType) -> InstrumentInfo | None:
        lot = raw.get("lotSizeFilter", {})
        if market_type is MarketType.SPOT:
            settle = None
            step = _optional_decimal(lot.get("basePrecision"))
        else:
            # Dated linear futures ("LinearFutures") are not supported yet.
            if raw.get("contractType") != "LinearPerpetual":
                return None
            settle = raw.get("settleCoin")
            step = _optional_decimal(lot.get("qtyStep"))
        return InstrumentInfo(
            exchange=EXCHANGE,
            market_type=market_type,
            native_symbol=raw["symbol"],
            base_asset_code=raw["baseCoin"],
            quote_asset_code=raw["quoteCoin"],
            settle_asset_code=settle,
            is_trading=raw.get("status") == "Trading",
            tick_size=_optional_decimal(raw.get("priceFilter", {}).get("tickSize")),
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
        category = self._category(market_type)
        delta = interval_delta(interval)
        try:
            bybit_interval = _INTERVAL[interval]
        except KeyError:
            raise ValidationError(f"Bybit does not support interval {interval!r}") from None
        limit = _LIMIT if limit is None else limit
        if not 1 <= limit <= _LIMIT:
            raise ValidationError(f"limit must be between 1 and {_LIMIT}")

        start = ensure_utc(start)
        window_end = start + delta * limit - delta  # last open time this request may return
        end = window_end if end is None else min(ensure_utc(end), window_end)

        result = self._get("/v5/market/kline", {
            "category": category, "symbol": native_symbol, "interval": bybit_interval,
            "start": to_millis(start), "end": to_millis(end), "limit": limit,
        })
        rows = result.get("list")
        if not isinstance(rows, list):
            raise ExternalServiceError("Bybit kline result has no list", service=EXCHANGE)

        now = ensure_utc(self._now())
        candles = [validate_candle(self._parse_kline(r, delta, now), interval) for r in rows]
        return normalize_page(candles, start, end)

    @staticmethod
    def _parse_kline(row: list[Any], delta: timedelta, now: datetime) -> Candle:
        try:
            open_time = from_millis(int(row[0]))
            close_time = open_time + delta - _ONE_MS  # exchange convention, as Binance
            return Candle(
                open_time=open_time,
                close_time=close_time,
                open=Decimal(row[1]),
                high=Decimal(row[2]),
                low=Decimal(row[3]),
                close=Decimal(row[4]),
                base_volume=Decimal(row[5]),
                quote_volume=Decimal(row[6]),
                trade_count=None,
                is_closed=close_time < now,
            )
        except (IndexError, TypeError, ValueError, InvalidOperation):
            raise ValidationError("Malformed Bybit kline row") from None


def _optional_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result > 0 else None
