"""BinanceAdapter tests.

Fixtures are SYNTHETIC responses written to Binance's documented response
format (exchangeInfo, klines); they are not recordings of live traffic.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from backend.core.config import Settings
from backend.core.errors import ValidationError
from backend.exchanges.base import ExchangeAdapter, MarketType
from backend.exchanges.binance import BinanceAdapter
from backend.exchanges.http import ExchangeHttpClient
from backend.exchanges.registry import create_adapter, supported_exchanges
from backend.market.intervals import to_millis

T0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
MIN_MS = 60_000


def kline(open_ms, o="100.0", h="110.0", low="95.0", c="105.0"):
    return [open_ms, o, h, low, c, "12.5", open_ms + MIN_MS - 1, "1250.0", 42, "6", "600", "0"]


SPOT_INFO = {
    "symbols": [
        {
            "symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC", "quoteAsset": "USDT",
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
                {"filterType": "LOT_SIZE", "stepSize": "0.00001000"},
            ],
        },
        {"symbol": "OLDBTC", "status": "BREAK", "baseAsset": "OLD", "quoteAsset": "BTC",
         "filters": []},
    ]
}

FUTURES_INFO = {
    "symbols": [
        {"symbol": "BTCUSDT", "status": "TRADING", "contractType": "PERPETUAL",
         "baseAsset": "BTC", "quoteAsset": "USDT", "marginAsset": "USDT",
         "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                     {"filterType": "LOT_SIZE", "stepSize": "0.001"}]},
        {"symbol": "BTCUSDT_261225", "status": "TRADING", "contractType": "CURRENT_QUARTER",
         "baseAsset": "BTC", "quoteAsset": "USDT", "marginAsset": "USDT", "filters": []},
    ]
}


def make_adapter(routes, now=lambda: T0 + timedelta(days=1)):
    requests = []

    def handler(request):
        requests.append(request)
        body = routes[request.url.path]
        return httpx.Response(200, json=body(request) if callable(body) else body)

    def client(url):
        return ExchangeHttpClient("BINANCE", url, transport=httpx.MockTransport(handler),
                                  min_request_interval=0, sleep=lambda s: None)

    adapter = BinanceAdapter(client("https://spot.test"), client("https://fapi.test"), now=now)
    return adapter, requests


def test_satisfies_protocol():
    adapter, _ = make_adapter({})
    assert isinstance(adapter, ExchangeAdapter)
    assert adapter.supported_market_types() == {MarketType.SPOT, MarketType.PERP_LINEAR}
    assert adapter.max_candles_per_request(MarketType.SPOT) == 1000
    assert adapter.max_candles_per_request(MarketType.PERP_LINEAR) == 1500


def test_unsupported_market_type():
    adapter, _ = make_adapter({})
    with pytest.raises(ValidationError):
        adapter.fetch_instruments(MarketType.PERP_INVERSE)


def test_spot_instruments_parsed():
    adapter, _ = make_adapter({"/api/v3/exchangeInfo": SPOT_INFO})
    btc, old = adapter.fetch_instruments(MarketType.SPOT)
    assert btc.native_symbol == "BTCUSDT"
    assert (btc.base_asset_code, btc.quote_asset_code) == ("BTC", "USDT")
    assert btc.market_type is MarketType.SPOT and btc.settle_asset_code is None
    assert btc.tick_size == Decimal("0.01") and btc.step_size == Decimal("0.00001")
    assert btc.is_trading and not old.is_trading
    assert old.tick_size is None


def test_futures_instruments_only_perpetuals_with_settle_asset():
    adapter, _ = make_adapter({"/fapi/v1/exchangeInfo": FUTURES_INFO})
    [perp] = adapter.fetch_instruments(MarketType.PERP_LINEAR)
    assert perp.market_type is MarketType.PERP_LINEAR
    assert perp.settle_asset_code == "USDT"


def test_fetch_candles_parses_and_sends_params():
    start_ms = to_millis(T0)
    adapter, requests = make_adapter(
        {"/api/v3/klines": [kline(start_ms), kline(start_ms + MIN_MS, c="107.5")]}
    )
    candles = adapter.fetch_candles(MarketType.SPOT, "BTCUSDT", "1m", T0,
                                    end=T0 + timedelta(minutes=1), limit=2)

    params = requests[0].url.params
    assert params["symbol"] == "BTCUSDT" and params["interval"] == "1m"
    assert params["startTime"] == str(start_ms) and params["limit"] == "2"
    assert params["endTime"] == str(start_ms + MIN_MS)

    assert [c.open_time for c in candles] == [T0, T0 + timedelta(minutes=1)]
    first = candles[0]
    assert first.close == Decimal("105.0") and isinstance(first.close, Decimal)
    assert first.quote_volume == Decimal("1250.0") and first.trade_count == 42
    assert first.close_time == T0 + timedelta(minutes=1) - timedelta(milliseconds=1)


def test_is_closed_depends_on_clock():
    start_ms = to_millis(T0)
    adapter, _ = make_adapter(
        {"/fapi/v1/klines": [kline(start_ms), kline(start_ms + MIN_MS)]},
        now=lambda: T0 + timedelta(seconds=90),
    )
    closed, live = adapter.fetch_candles(MarketType.PERP_LINEAR, "BTCUSDT", "1m", T0)
    assert closed.is_closed is True
    assert live.is_closed is False


def test_invalid_kline_data_rejected():
    adapter, _ = make_adapter({"/api/v3/klines": [kline(to_millis(T0), h="90.0")]})
    with pytest.raises(ValidationError):
        adapter.fetch_candles(MarketType.SPOT, "BTCUSDT", "1m", T0)


def test_malformed_kline_row_rejected():
    adapter, _ = make_adapter({"/api/v3/klines": [[1, "x"]]})
    with pytest.raises(ValidationError):
        adapter.fetch_candles(MarketType.SPOT, "BTCUSDT", "1m", T0)


@pytest.mark.parametrize("limit", [0, 1001])
def test_limit_bounds(limit):
    adapter, _ = make_adapter({})
    with pytest.raises(ValidationError):
        adapter.fetch_candles(MarketType.SPOT, "BTCUSDT", "1m", T0, limit=limit)


def test_registry():
    settings = Settings(DATABASE_URL="postgresql+psycopg://x@127.0.0.1:1/none")
    assert "BINANCE" in supported_exchanges()
    adapter = create_adapter("binance", settings)
    assert isinstance(adapter, BinanceAdapter)
    adapter.close()
    with pytest.raises(ValidationError):
        create_adapter("KRAKEN", settings)


def test_page_contract_sorted_unique_and_in_bounds():
    # API anomaly: out of order, a duplicate and a row past endTime.
    start_ms = to_millis(T0)
    rows = [kline(start_ms + MIN_MS), kline(start_ms), kline(start_ms + MIN_MS, c="107"),
            kline(start_ms + 5 * MIN_MS)]
    adapter, _ = make_adapter({"/api/v3/klines": rows})
    candles = adapter.fetch_candles(MarketType.SPOT, "BTCUSDT", "1m", T0,
                                    end=T0 + timedelta(minutes=2), limit=10)
    assert [c.open_time for c in candles] == [T0, T0 + timedelta(minutes=1)]
    assert candles[1].close == Decimal("107")  # later duplicate wins (dedupe_candles policy)
