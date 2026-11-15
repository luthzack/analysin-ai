"""BybitAdapter tests.

Fixtures are SYNTHETIC responses written to Bybit's documented V5 format
(instruments-info, kline); they are not recordings of live traffic. Live
verification is blocked on this network (see MANUAL_ACTIONS.md, MA-02).
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from backend.core.config import Settings
from backend.core.errors import ExternalServiceError, RateLimitedError, ValidationError
from backend.exchanges.base import ExchangeAdapter, MarketType
from backend.exchanges.bybit import BybitAdapter
from backend.exchanges.http import ExchangeHttpClient
from backend.exchanges.registry import create_adapter
from backend.ingestion.fetching import fetch_candle_range
from backend.market.intervals import from_millis, to_millis

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR_MS = 3_600_000


def ok(result):
    return {"retCode": 0, "retMsg": "OK", "result": result, "time": 0}


def kline_row(open_ms, close="105"):
    return [str(open_ms), "100", "110", "95", close, "12.5", "1250"]


class FakeBybit:
    """Serves hourly candles from `available` like Bybit (newest first, within [start, end])."""

    def __init__(self, available_ms=(), instruments_pages=None, body=None):
        self.available = sorted(available_ms)
        self.instruments_pages = instruments_pages or []
        self.body = body
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if self.body is not None:
            return httpx.Response(200, json=self.body)
        p = request.url.params
        if request.url.path == "/v5/market/instruments-info":
            page = int(p.get("cursor") or 0)
            items, last = self.instruments_pages[page], page == len(self.instruments_pages) - 1
            return httpx.Response(200, json=ok({
                "category": p["category"], "list": items,
                "nextPageCursor": "" if last else str(page + 1),
            }))
        start, end, limit = int(p["start"]), int(p["end"]), int(p["limit"])
        rows = [kline_row(t) for t in reversed(self.available) if start <= t <= end][:limit]
        return httpx.Response(200, json=ok({"category": p["category"], "list": rows}))


def make(fake, now=lambda: T0 + timedelta(days=30)):
    client = ExchangeHttpClient("BYBIT", "https://bybit.test", transport=httpx.MockTransport(fake),
                                min_request_interval=0, sleep=lambda s: None)
    return BybitAdapter(client, now=now)


def test_protocol_and_capabilities():
    adapter = make(FakeBybit())
    assert isinstance(adapter, ExchangeAdapter)
    assert adapter.supported_market_types() == {MarketType.SPOT, MarketType.PERP_LINEAR}
    assert adapter.max_candles_per_request(MarketType.SPOT) == 1000
    with pytest.raises(ValidationError):
        adapter.max_candles_per_request(MarketType.PERP_INVERSE)


def test_spot_instruments():
    fake = FakeBybit(instruments_pages=[[{
        "symbol": "BTCUSDT", "baseCoin": "BTC", "quoteCoin": "USDT", "status": "Trading",
        "lotSizeFilter": {"basePrecision": "0.000001"}, "priceFilter": {"tickSize": "0.01"},
    }]])
    [btc] = make(fake).fetch_instruments(MarketType.SPOT)
    assert btc.native_symbol == "BTCUSDT"
    assert (btc.base_asset_code, btc.quote_asset_code) == ("BTC", "USDT")
    assert btc.tick_size == Decimal("0.01") and btc.step_size == Decimal("0.000001")
    assert btc.settle_asset_code is None and btc.is_trading
    assert fake.requests[0].url.params["category"] == "spot"


def test_linear_instruments_paginate_and_keep_only_perpetuals():
    perp = {"symbol": "ETHUSDT", "contractType": "LinearPerpetual", "status": "Trading",
            "baseCoin": "ETH", "quoteCoin": "USDT", "settleCoin": "USDT",
            "lotSizeFilter": {"qtyStep": "0.01"}, "priceFilter": {"tickSize": "0.05"}}
    dated = {**perp, "symbol": "ETH-26DEC26", "contractType": "LinearFutures"}
    closed = {**perp, "symbol": "OLDUSDT", "status": "Closed"}
    fake = FakeBybit(instruments_pages=[[perp, dated], [closed]])
    result = make(fake).fetch_instruments(MarketType.PERP_LINEAR)
    assert [i.native_symbol for i in result] == ["ETHUSDT", "OLDUSDT"]
    assert result[0].settle_asset_code == "USDT" and result[0].step_size == Decimal("0.01")
    assert not result[1].is_trading
    assert len(fake.requests) == 2 and fake.requests[1].url.params["cursor"] == "1"


def test_klines_parsed_sorted_and_marked():
    start = to_millis(T0)
    fake = FakeBybit([start, start + HOUR_MS, start + 2 * HOUR_MS])
    adapter = make(fake, now=lambda: T0 + timedelta(hours=2, minutes=30))
    candles = adapter.fetch_candles(MarketType.PERP_LINEAR, "BTCUSDT", "1h", T0)

    assert [c.open_time for c in candles] == [T0 + timedelta(hours=h) for h in range(3)]
    assert [c.is_closed for c in candles] == [True, True, False]
    first = candles[0]
    assert first.close_time == T0 + timedelta(hours=1) - timedelta(milliseconds=1)
    assert first.quote_volume == Decimal("1250") and first.trade_count is None
    params = fake.requests[0].url.params
    assert params["interval"] == "60" and params["category"] == "linear"


def test_request_window_capped_to_limit():
    fake = FakeBybit([to_millis(T0) + i * HOUR_MS for i in range(50)])
    candles = make(fake).fetch_candles(MarketType.SPOT, "BTCUSDT", "1h", T0,
                                       end=T0 + timedelta(hours=49), limit=10)
    params = fake.requests[0].url.params
    assert from_millis(int(params["end"])) == T0 + timedelta(hours=9)
    assert len(candles) == 10 and candles[0].open_time == T0


def test_paged_range_fetch_end_to_end():
    times = [to_millis(T0) + i * HOUR_MS for i in range(2500) if i not in (1200, 1201)]
    fake = FakeBybit(times)
    result = fetch_candle_range(make(fake), MarketType.SPOT, "BTCUSDT", "1h",
                                T0, T0 + timedelta(hours=2499))
    assert len(result.candles) == 2498
    assert [(g.first_missing, g.count) for g in result.gaps] == [(T0 + timedelta(hours=1200), 2)]
    assert result.requests == 3


@pytest.mark.parametrize("interval", ["8h", "1M", "3d"])
def test_unsupported_intervals(interval):
    with pytest.raises(ValidationError):
        make(FakeBybit()).fetch_candles(MarketType.SPOT, "BTCUSDT", interval, T0)


def test_retcode_errors():
    with pytest.raises(RateLimitedError):
        make(FakeBybit(body={"retCode": 10006, "retMsg": "Too many visits"})).fetch_candles(
            MarketType.SPOT, "BTCUSDT", "1h", T0)
    with pytest.raises(ExternalServiceError) as info:
        make(FakeBybit(body={"retCode": 10001, "retMsg": "params error: secret"})).fetch_candles(
            MarketType.SPOT, "BTCUSDT", "1h", T0)
    assert "secret" not in str(info.value)
    with pytest.raises(ExternalServiceError):
        make(FakeBybit(body={"unexpected": True})).fetch_candles(
            MarketType.SPOT, "BTCUSDT", "1h", T0)


def test_invalid_rows_rejected():
    bad = FakeBybit(body=ok({"list": [[str(to_millis(T0)), "100", "90", "95", "105", "1", "1"]]}))
    with pytest.raises(ValidationError):  # high below close
        make(bad).fetch_candles(MarketType.SPOT, "BTCUSDT", "1h", T0)
    malformed = FakeBybit(body=ok({"list": [["x"]]}))
    with pytest.raises(ValidationError):
        make(malformed).fetch_candles(MarketType.SPOT, "BTCUSDT", "1h", T0)


def test_registry_creates_bybit():
    adapter = create_adapter("bybit", Settings(DATABASE_URL="postgresql+psycopg://x@127.0.0.1:1/n"))
    assert isinstance(adapter, BybitAdapter)
    adapter.close()


def test_page_contract_duplicates_collapsed():
    t = to_millis(T0)
    fake = FakeBybit(body=ok({"category": "spot",
                              "list": [kline_row(t + HOUR_MS), kline_row(t), kline_row(t, "106")]}))
    candles = make(fake).fetch_candles(MarketType.SPOT, "BTCUSDT", "1h", T0,
                                       end=T0 + timedelta(hours=2), limit=10)
    assert [c.open_time for c in candles] == [T0, T0 + timedelta(hours=1)]
    assert candles[0].close == Decimal("106")
