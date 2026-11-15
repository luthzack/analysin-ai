"""OkxAdapter tests.

Fixtures are SYNTHETIC responses written to OKX's documented V5 format
(public/instruments, market/history-candles); not recordings of live traffic.
Live verification is blocked on this network (see MANUAL_ACTIONS.md, MA-02).
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from backend.core.config import Settings
from backend.core.errors import ExternalServiceError, RateLimitedError, ValidationError
from backend.exchanges.base import ExchangeAdapter, MarketType
from backend.exchanges.http import ExchangeHttpClient
from backend.exchanges.okx import OkxAdapter
from backend.exchanges.registry import create_adapter, supported_exchanges
from backend.ingestion.fetching import fetch_candle_range
from backend.market.intervals import to_millis

T0 = datetime(2026, 1, 1, tzinfo=UTC)
H = 3_600_000

SPOT = {"instType": "SPOT", "instId": "BTC-USDT", "baseCcy": "BTC", "quoteCcy": "USDT",
        "settleCcy": "", "ctVal": "", "ctType": "", "uly": "", "tickSz": "0.1",
        "lotSz": "0.00000001", "state": "live"}
SWAP = {"instType": "SWAP", "instId": "BTC-USDT-SWAP", "baseCcy": "", "quoteCcy": "",
        "settleCcy": "USDT", "ctVal": "0.01", "ctValCcy": "BTC", "ctType": "linear",
        "uly": "BTC-USDT", "tickSz": "0.1", "lotSz": "0.1", "state": "live"}
INVERSE = {**SWAP, "instId": "BTC-USD-SWAP", "ctType": "inverse", "uly": "BTC-USD",
           "settleCcy": "BTC"}


def ok(data):
    return {"code": "0", "msg": "", "data": data}


def row(ts, confirm="1", vol="1250", vol_ccy="12.5"):
    # [ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm]
    return [str(ts), "100", "110", "95", "105", vol, vol_ccy, "1300", confirm]


class FakeOkx:
    """Serves candles newest-first, honouring exclusive after/before and limit."""

    def __init__(self, available=(), instruments=(), body=None, open_ts=()):
        self.available = sorted(available)
        self.instruments = list(instruments)
        self.body = body
        self.open_ts = set(open_ts)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if self.body is not None:
            return httpx.Response(200, json=self.body)
        p = request.url.params
        if request.url.path == "/api/v5/public/instruments":
            return httpx.Response(200, json=ok(
                [i for i in self.instruments if i["instType"] == p["instType"]]))
        after, before, limit = int(p["after"]), int(p["before"]), int(p["limit"])
        rows = [row(t, "0" if t in self.open_ts else "1")
                for t in reversed(self.available) if before < t < after][:limit]
        return httpx.Response(200, json=ok(rows))


def make(fake):
    return OkxAdapter(ExchangeHttpClient("OKX", "https://okx.test",
                                         transport=httpx.MockTransport(fake),
                                         min_request_interval=0, sleep=lambda s: None))


def test_protocol_and_registry():
    adapter = make(FakeOkx())
    assert isinstance(adapter, ExchangeAdapter)
    assert adapter.max_candles_per_request(MarketType.PERP_LINEAR) == 100
    assert supported_exchanges() == ["BINANCE", "BYBIT", "OKX"]
    real = create_adapter("okx", Settings(DATABASE_URL="postgresql+psycopg://x@127.0.0.1:1/n"))
    assert isinstance(real, OkxAdapter)
    real.close()


def test_spot_instruments():
    [btc] = make(FakeOkx(instruments=[SPOT, SWAP])).fetch_instruments(MarketType.SPOT)
    assert (btc.native_symbol, btc.base_asset_code, btc.quote_asset_code) == (
        "BTC-USDT", "BTC", "USDT")
    assert btc.step_size == Decimal("0.00000001") and btc.contract_size is None


def test_swap_instruments_linear_only_with_contract_conversion():
    fake = FakeOkx(instruments=[SPOT, SWAP, INVERSE, {**SWAP, "instId": "X-SWAP", "uly": ""}])
    [perp] = make(fake).fetch_instruments(MarketType.PERP_LINEAR)
    assert perp.native_symbol == "BTC-USDT-SWAP"
    assert (perp.base_asset_code, perp.quote_asset_code, perp.settle_asset_code) == (
        "BTC", "USDT", "USDT")
    assert perp.contract_size == Decimal("0.01")
    assert perp.step_size == Decimal("0.001")  # 0.1 contracts * 0.01 BTC
    assert fake.requests[0].url.params["instType"] == "SWAP"


def test_candles_spot_volume_and_confirm_flag():
    start = to_millis(T0)
    fake = FakeOkx([start, start + H, start + 2 * H], open_ts={start + 2 * H})
    candles = make(fake).fetch_candles(MarketType.SPOT, "BTC-USDT", "1h", T0)
    assert [c.open_time for c in candles] == [T0 + timedelta(hours=h) for h in range(3)]
    assert [c.is_closed for c in candles] == [True, True, False]
    assert candles[0].base_volume == Decimal("1250")  # spot: vol is base volume
    assert candles[0].quote_volume == Decimal("1300") and candles[0].trade_count is None


def test_swap_uses_volccy_for_base_volume():
    fake = FakeOkx([to_millis(T0)])
    [c] = make(fake).fetch_candles(MarketType.PERP_LINEAR, "BTC-USDT-SWAP", "1h", T0)
    assert c.base_volume == Decimal("12.5")  # contracts are ignored


def test_utc_bars_and_exclusive_cursors():
    fake = FakeOkx([to_millis(T0)])
    make(fake).fetch_candles(MarketType.SPOT, "BTC-USDT", "1d", T0, end=T0, limit=1)
    p = fake.requests[0].url.params
    assert p["bar"] == "1Dutc"
    assert int(p["after"]) == to_millis(T0) + 1 and int(p["before"]) == to_millis(T0) - 1


def test_paged_range_fetch_end_to_end_with_gap():
    times = [to_millis(T0) + i * H for i in range(250) if i != 120]
    adapter = make(FakeOkx(times))
    result = fetch_candle_range(adapter, MarketType.SPOT, "BTC-USDT", "1h",
                                T0, T0 + timedelta(hours=249))
    assert len(result.candles) == 249
    assert [(g.first_missing, g.count) for g in result.gaps] == [(T0 + timedelta(hours=120), 1)]
    assert result.requests == 3


@pytest.mark.parametrize("interval", ["8h", "1M"])
def test_unsupported_interval(interval):
    with pytest.raises(ValidationError):
        make(FakeOkx()).fetch_candles(MarketType.SPOT, "BTC-USDT", interval, T0)


def test_error_codes():
    with pytest.raises(RateLimitedError):
        make(FakeOkx(body={"code": "50011", "msg": "Too Many Requests", "data": []})
             ).fetch_candles(MarketType.SPOT, "BTC-USDT", "1h", T0)
    with pytest.raises(ExternalServiceError) as info:
        make(FakeOkx(body={"code": "51001", "msg": "Instrument ID does not exist: secret"})
             ).fetch_candles(MarketType.SPOT, "BTC-USDT", "1h", T0)
    assert "secret" not in str(info.value)


def test_malformed_rows():
    bad_confirm = FakeOkx(body=ok([[str(to_millis(T0)), "100", "110", "95", "105",
                                    "1", "1", "1", "maybe"]]))
    with pytest.raises(ValidationError):
        make(bad_confirm).fetch_candles(MarketType.SPOT, "BTC-USDT", "1h", T0)
    with pytest.raises(ValidationError):
        make(FakeOkx(body=ok([["1"]]))).fetch_candles(MarketType.SPOT, "BTC-USDT", "1h", T0)


def test_page_contract_duplicates_collapsed():
    fake = FakeOkx(body=ok([row(to_millis(T0) + H), row(to_millis(T0)), row(to_millis(T0))]))
    candles = make(fake).fetch_candles(MarketType.SPOT, "BTC-USDT", "1h", T0,
                                       end=T0 + timedelta(hours=2), limit=10)
    assert [c.open_time for c in candles] == [T0, T0 + timedelta(hours=1)]
