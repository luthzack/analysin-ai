"""OKX V5 public market data adapter (spot and linear perpetual swaps).

Endpoints used (public, no API key):
- GET /api/v5/public/instruments?instType=SPOT|SWAP
- GET /api/v5/market/history-candles?instId&bar&after&before&limit  (max 100)

OKX specifics handled here:
- Errors arrive as HTTP 200 with a non-zero string `code` (50011 = rate limited).
- Candle rows are [ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm], newest
  first. `confirm` = "1" marks a closed candle, so is_closed comes from the
  exchange rather than the local clock.
- For SWAP, `vol` counts contracts; base volume is `volCcy`. For SPOT, `vol`
  is base volume. Quote volume is `volCcyQuote` for both.
- 6H/12H/1D/1W bars default to Hong Kong time (UTC+8); the `utc` variants
  are used so candles align to UTC like the other exchanges. OKX has no 8h bar.
- `after` / `before` are exclusive cursors (older-than / newer-than). Each
  request window is capped to `limit` candles so results are unambiguous.
- Perpetual derivatives report empty baseCcy/quoteCcy; assets come from `uly`
  ("BTC-USDT"). Lot size is in contracts; step_size is converted to base
  units (lotSz * ctVal) and contract_size is ctVal.
"""

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.core.errors import ExternalServiceError, RateLimitedError, ValidationError
from backend.exchanges.base import InstrumentInfo, MarketType, PaginationMode, normalize_page
from backend.exchanges.http import ExchangeHttpClient
from backend.market.candles import Candle, validate_candle
from backend.market.intervals import ensure_utc, from_millis, interval_delta, to_millis

EXCHANGE = "OKX"

_LIMIT = 100
_ONE_MS = timedelta(milliseconds=1)
_RATE_LIMIT_CODES = {"50011", "50061"}
_INST_TYPE = {MarketType.SPOT: "SPOT", MarketType.PERP_LINEAR: "SWAP"}
_BAR = {
    "1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m",
    "1h": "1H", "2h": "2H", "4h": "4H",
    "6h": "6Hutc", "12h": "12Hutc", "1d": "1Dutc", "1w": "1Wutc",
}
SUPPORTED_INTERVALS: frozenset[str] = frozenset(_BAR)  # no "8h" on OKX


class OkxAdapter:
    name = EXCHANGE
    pagination = PaginationMode.FIXED_WINDOW

    def __init__(self, client: ExchangeHttpClient):
        self._client = client

    def supported_market_types(self) -> frozenset[MarketType]:
        return frozenset(_INST_TYPE)

    def max_candles_per_request(self, market_type: MarketType) -> int:
        self._inst_type(market_type)
        return _LIMIT

    def close(self) -> None:
        self._client.close()

    @staticmethod
    def _inst_type(market_type: MarketType) -> str:
        try:
            return _INST_TYPE[market_type]
        except KeyError:
            raise ValidationError(f"OKX adapter does not support {market_type}") from None

    def _get(self, path: str, params: dict[str, Any]) -> list[Any]:
        body = self._client.get_json(path, params=params)
        if not isinstance(body, dict) or "code" not in body:
            raise ExternalServiceError(f"OKX returned an unexpected body for {path}",
                                       service=EXCHANGE)
        code = str(body["code"])
        if code != "0":
            error_cls = RateLimitedError if code in _RATE_LIMIT_CODES else ExternalServiceError
            raise error_cls(f"OKX error code={code} for {path}", service=EXCHANGE)
        data = body.get("data")
        if not isinstance(data, list):
            raise ExternalServiceError(f"OKX response for {path} has no data list",
                                       service=EXCHANGE)
        return data

    # -- instruments -------------------------------------------------------

    def fetch_instruments(self, market_type: MarketType) -> list[InstrumentInfo]:
        data = self._get("/api/v5/public/instruments", {"instType": self._inst_type(market_type)})
        instruments = []
        for raw in data:
            parsed = self._parse_instrument(raw, market_type)
            if parsed is not None:
                instruments.append(parsed)
        return instruments

    @staticmethod
    def _parse_instrument(raw: dict[str, Any], market_type: MarketType) -> InstrumentInfo | None:
        tick = _optional_decimal(raw.get("tickSz"))
        lot = _optional_decimal(raw.get("lotSz"))
        if market_type is MarketType.SPOT:
            base, quote = raw.get("baseCcy"), raw.get("quoteCcy")
            settle, contract_size, step = None, None, lot
        else:
            if raw.get("ctType") != "linear":
                return None  # inverse swaps not supported yet
            underlying = (raw.get("uly") or "").split("-")
            if len(underlying) != 2:
                return None
            base, quote = underlying
            settle = raw.get("settleCcy") or None
            contract_size = _optional_decimal(raw.get("ctVal"))
            step = lot * contract_size if lot is not None and contract_size is not None else None
        if not base or not quote:
            return None
        return InstrumentInfo(
            exchange=EXCHANGE,
            market_type=market_type,
            native_symbol=raw["instId"],
            base_asset_code=base,
            quote_asset_code=quote,
            settle_asset_code=settle,
            is_trading=raw.get("state") == "live",
            tick_size=tick,
            step_size=step,
            contract_size=contract_size,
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
        self._inst_type(market_type)
        delta = interval_delta(interval)
        try:
            bar = _BAR[interval]
        except KeyError:
            raise ValidationError(f"OKX does not support interval {interval!r}") from None
        limit = _LIMIT if limit is None else limit
        if not 1 <= limit <= _LIMIT:
            raise ValidationError(f"limit must be between 1 and {_LIMIT}")

        start = ensure_utc(start)
        window_end = start + delta * (limit - 1)
        end = window_end if end is None else min(ensure_utc(end), window_end)
        if end < start:
            return []

        rows = self._get("/api/v5/market/history-candles", {
            "instId": native_symbol,
            "bar": bar,
            "after": to_millis(end + _ONE_MS),      # exclusive: older than end + 1 ms
            "before": to_millis(start - _ONE_MS),   # exclusive: newer than start - 1 ms
            "limit": limit,
        })
        volume_index = 6 if market_type is MarketType.PERP_LINEAR else 5
        candles = [
            validate_candle(self._parse_row(r, delta, volume_index), interval) for r in rows
        ]
        return normalize_page(candles, start, end)

    @staticmethod
    def _parse_row(row: list[Any], delta: timedelta, volume_index: int) -> Candle:
        try:
            open_time = from_millis(int(row[0]))
            confirm = row[8]
            if confirm not in ("0", "1"):
                raise ValueError("confirm flag")
            return Candle(
                open_time=open_time,
                close_time=open_time + delta - _ONE_MS,
                open=Decimal(row[1]),
                high=Decimal(row[2]),
                low=Decimal(row[3]),
                close=Decimal(row[4]),
                base_volume=Decimal(row[volume_index]),
                quote_volume=Decimal(row[7]),
                trade_count=None,
                is_closed=confirm == "1",
            )
        except (IndexError, TypeError, ValueError, InvalidOperation):
            raise ValidationError("Malformed OKX candle row") from None


def _optional_decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result > 0 else None
