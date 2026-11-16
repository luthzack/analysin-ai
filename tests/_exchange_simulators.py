"""Deterministic simulated exchanges behind httpx.MockTransport (no network).

Each simulator implements the *exchange side* of one documented REST kline
endpoint, so the real adapters (backend/exchanges/*) run unchanged on top of it:

- Binance  GET /api/v3/klines           startTime/endTime inclusive, oldest first, `limit`
                                         earliest rows, periods without data skipped.
- Bybit    GET /v5/market/kline          start/end inclusive, newest first, `limit` rows,
                                         no close time, no trade count.
- OKX      GET /api/v5/market/history-candles
                                         after/before exclusive, newest first, `limit` rows,
                                         `confirm` = "0" for the candle still running.

All three serve one `SimulatedMarket`: hourly candles keyed by hour offset from
T0, with a controllable clock. A candle is visible once it has opened; while it
is running it is served as an "open snapshot" (close = open, smaller volume).
Fault injection: HTTP 503 from a given hour on (`fail_from_hour`), HTTP 429
with a Retry-After header from a given hour on (`rate_limit_from_hour`,
`retry_after`), duplicate rows and rows outside the requested window
(`duplicate_rows`, `overreach`).

Every kline request must carry the expected identity parameters (`identity`,
e.g. Binance symbol + interval); a missing or different value raises
AssertionError from the transport, which fails the test immediately.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx

T0 = datetime(2026, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)
HOUR_MS = 3_600_000
T0_MS = int(T0.timestamp() * 1000)


def at(hour: float) -> datetime:
    """Clock half-way through `hour` (that candle is running, earlier ones closed)."""
    return T0 + timedelta(hours=hour) + timedelta(minutes=30)


@dataclass(frozen=True)
class Values:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    base_volume: Decimal
    quote_volume: Decimal
    trade_count: int


def final_values(hour: int, close: Decimal | None = None) -> Values:
    open_ = Decimal(100 + hour)
    close = open_ + 1 if close is None else close
    base = Decimal(hour + 1).scaleb(-3)  # exact, 3 decimal places
    return Values(open_, open_ + 2, open_ - 1, close, base, close * base, 10 + hour)


def open_snapshot(final: Values) -> Values:
    """What the exchange serves while the candle is still running."""
    base = Decimal("0.0005")
    return Values(final.open, final.high, final.low, final.open, base, final.open * base,
                  final.trade_count // 2)


class SimulatedMarket:
    def __init__(self, hours: Iterable[int], now: datetime):
        self.final: dict[int, Values] = {h: final_values(h) for h in hours}
        self.hidden: set[int] = set()  # an outage: the exchange does not serve these
        self.now = now

    def clock(self) -> datetime:
        return self.now

    def is_closed(self, hour: int) -> bool:
        return T0 + (hour + 1) * H <= self.now

    def visible(self) -> list[int]:
        return sorted(h for h in self.final
                      if h not in self.hidden and T0 + h * H <= self.now)

    def served(self, hour: int) -> Values:
        values = self.final[hour]
        return values if self.is_closed(hour) else open_snapshot(values)

    def correct(self, hour: int, close: Decimal) -> None:
        self.final[hour] = final_values(hour, close)


@dataclass
class Request:
    first_hour: int  # first open time the request asks for
    last_hour: int  # last open time it asks for (inclusive)
    rows: int  # rows returned (-1 for an injected failure)


class SimulatedExchange:
    path: str

    def __init__(self, market: SimulatedMarket, identity: dict[str, str]):
        self.market = market
        self.identity = dict(identity)  # exchange request params that identify the market
        self.requests: list[Request] = []
        self.failures = 0
        self.fail_from_hour: int | None = None
        self.rate_limited = 0
        self.rate_limit_from_hour: int | None = None
        self.retry_after: str | None = None  # Retry-After header value of the 429
        self.duplicate_rows = False
        self.overreach = 0

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != self.path:
            return httpx.Response(404, json={})
        self.check_identity(request.url.params)
        first_ms, last_ms, limit = self.window(request.url.params)
        first, last = _hour_ceil(first_ms), _hour_floor(last_ms)
        if self.fail_from_hour is not None and first >= self.fail_from_hour:
            self.failures += 1
            self.requests.append(Request(first, last, -1))
            return httpx.Response(503, json={})
        if self.rate_limit_from_hour is not None and first >= self.rate_limit_from_hour:
            self.rate_limited += 1
            self.requests.append(Request(first, last, -1))
            headers = {} if self.retry_after is None else {"Retry-After": self.retry_after}
            return httpx.Response(429, headers=headers, json={})
        hours = self.select([h for h in self.market.visible() if first <= h <= last], limit)
        if self.overreach:
            beyond = [h for h in self.market.visible() if h > last][: self.overreach]
            hours = hours + beyond
        if self.duplicate_rows and hours:
            hours = hours + [hours[0]]
        self.requests.append(Request(first, last, len(hours)))
        return httpx.Response(200, json=self.envelope([self.row(h) for h in self.order(hours)]))

    def check_identity(self, params) -> None:
        wrong = {key: params.get(key) for key, value in self.identity.items()
                 if params.get(key) != value}
        if wrong:
            raise AssertionError(
                f"{type(self).__name__}: unexpected identity params {wrong}; "
                f"expected {self.identity} (None = missing)")

    # exchange-specific parts ------------------------------------------------
    def window(self, params) -> tuple[int, int, int]: ...
    def select(self, hours: list[int], limit: int) -> list[int]: ...
    def order(self, hours: list[int]) -> list[int]: ...
    def row(self, hour: int) -> list: ...
    def envelope(self, rows: list) -> object: ...


class BinanceSimulator(SimulatedExchange):
    path = "/api/v3/klines"

    def window(self, params):
        end = params.get("endTime")
        return int(params["startTime"]), (int(end) if end is not None else 2**62), int(
            params["limit"])

    def select(self, hours, limit):
        return hours[:limit]  # earliest `limit` rows: periods without data are skipped

    def order(self, hours):
        return hours  # as selected: oldest first

    def row(self, hour):
        v, t = self.market.served(hour), T0_MS + hour * HOUR_MS
        return [t, str(v.open), str(v.high), str(v.low), str(v.close), str(v.base_volume),
                t + HOUR_MS - 1, str(v.quote_volume), v.trade_count, "0", "0", "0"]

    def envelope(self, rows):
        return rows


class BybitSimulator(SimulatedExchange):
    path = "/v5/market/kline"

    def window(self, params):
        return int(params["start"]), int(params["end"]), int(params["limit"])

    def select(self, hours, limit):
        return sorted(hours, reverse=True)[:limit]

    def order(self, hours):
        return hours  # newest first, as Bybit

    def row(self, hour):
        v = self.market.served(hour)
        return [str(T0_MS + hour * HOUR_MS), str(v.open), str(v.high), str(v.low), str(v.close),
                str(v.base_volume), str(v.quote_volume)]

    def envelope(self, rows):
        return {"retCode": 0, "retMsg": "OK", "result": {"category": "spot", "list": rows},
                "time": 0}


class OkxSimulator(SimulatedExchange):
    path = "/api/v5/market/history-candles"

    def window(self, params):
        # after/before are exclusive: open times strictly between them
        return int(params["before"]) + 1, int(params["after"]) - 1, int(params["limit"])

    def select(self, hours, limit):
        return sorted(hours, reverse=True)[:limit]

    def order(self, hours):
        return hours  # newest first, as OKX

    def row(self, hour):
        v = self.market.served(hour)
        confirm = "1" if self.market.is_closed(hour) else "0"
        return [str(T0_MS + hour * HOUR_MS), str(v.open), str(v.high), str(v.low), str(v.close),
                str(v.base_volume), str(v.quote_volume), str(v.quote_volume), confirm]

    def envelope(self, rows):
        return {"code": "0", "msg": "", "data": rows}


def _hour_floor(ms: int) -> int:
    return (ms - T0_MS) // HOUR_MS


def _hour_ceil(ms: int) -> int:
    return -((T0_MS - ms) // HOUR_MS)
