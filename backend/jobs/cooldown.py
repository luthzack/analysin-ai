"""Process-local exchange rate-limit cooldowns for the worker's market-data refresh (T6.7, TD-61).

When an exchange rate-limits a refresh (HTTP 429, or 418, an IP ban), the worker
sends that exchange no further request until the cooldown ends, instead of letting
the next job hit it again inside the Retry-After window. Nothing ever sleeps for a
cooldown: while one lasts, a refresh is skipped at once and the stored candles are
analysed with a warning (the TD-60 fallback).

Duration, from the RateLimitedError raised by the HTTP client (exchanges/http.py):
- a usable Retry-After (a finite number of seconds > 0) is honoured, capped at
  MAX_COOLDOWN (6 h, the operational maximum of job retries, TD-58). After a capped
  cooldown one request probes the exchange; a new 429/418 starts a new cooldown;
- a missing, malformed, zero or otherwise unusable Retry-After gives
  DEFAULT_RATE_LIMIT_COOLDOWN (60 s) for a 429 and DEFAULT_BAN_COOLDOWN (1 h) for
  a 418 (conservative defaults; nothing is guessed from the response).
Durations use a monotonic clock (injectable), so wall-clock changes cannot shorten
or extend them.

Classification. Each cooldown keeps the job-failure classification of the rate
limit that started it (`policy.classify`): `upstream_rate_limited` (a usable
Retry-After within 6 h), `upstream_retry_after_exceeded` (a malformed or longer
Retry-After) or `upstream_banned` (418). A skipped refresh raises
ExchangeCooldownError with that classification, so a job without stored candles
fails exactly as it would have on the original response (TD-58): retried no
earlier than the cooldown's end for `upstream_rate_limited`, not retried for the
other two. Overlapping events keep one deadline per classification, each never
shortened; while several are active the most restrictive one is reported
(banned, then retry_after_exceeded, then rate_limited) and requests stay paused
until the latest deadline. So a non-retryable classification is never reported
as retryable while its own cooldown lasts, and expires only with it.

No race: every exchange request of a refresh goes through `guard()`, which holds
that exchange's request lock while it checks the cooldown, sends the request and,
on a rate limit, records the cooldown. So no request starts while a cooldown is
active, nor while another request that could start one is still in flight.
Requests to one exchange are therefore serialised within the process (the worker
runs one job at a time, so this costs nothing today); other exchanges are
independent.

Limitations (accepted for the current single-worker deployment): the state lives
in the worker process only. It is lost when the worker restarts, so the first
refresh after a restart may reach an exchange during its cooldown, and it is not
shared between worker processes or hosts: each worker learns a rate limit on its
own.
"""

import math
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta

from backend.core.errors import ExchangeCooldownError, RateLimitedError
from backend.exchanges.base import ExchangeAdapter, InstrumentInfo, MarketType
from backend.jobs.policy import MAX_RETRY_AFTER, RATE_LIMIT_CODES, classify
from backend.market.candles import Candle

__all__ = [
    "BAN_STATUS", "DEFAULT_BAN_COOLDOWN", "DEFAULT_RATE_LIMIT_COOLDOWN", "MAX_COOLDOWN",
    "CooldownGuardedAdapter", "CooldownStatus", "ExchangeCooldownError", "ExchangeCooldowns",
    "cooldown_classification", "cooldown_seconds",
]

MAX_COOLDOWN = MAX_RETRY_AFTER  # 6 h
DEFAULT_RATE_LIMIT_COOLDOWN = timedelta(seconds=60)  # HTTP 429 without a usable Retry-After
DEFAULT_BAN_COOLDOWN = timedelta(hours=1)  # HTTP 418 without a usable Retry-After
BAN_STATUS = 418

# Most restrictive first: reported while several overlapping cooldowns are active.
SEVERITY = ("upstream_banned", "upstream_retry_after_exceeded", "upstream_rate_limited")
assert frozenset(SEVERITY) == RATE_LIMIT_CODES

Clock = Callable[[], float]  # monotonic seconds


@dataclass(frozen=True)
class CooldownStatus:
    remaining: float  # seconds until requests may be sent again, > 0
    status_code: int | None  # HTTP status of the event behind `error_code` (429 or 418)
    error_code: str  # the most restrictive active classification (SEVERITY)


@dataclass(frozen=True)
class _Cooldown:
    until: float  # monotonic deadline
    status_code: int | None


def cooldown_seconds(error: RateLimitedError) -> float:
    """How long to pause an exchange after this rate limit (see the module docstring)."""
    seconds = error.retry_after
    usable = (not error.retry_after_malformed and isinstance(seconds, (int, float))
              and not isinstance(seconds, bool) and not math.isnan(seconds) and seconds > 0)
    if not usable:
        default = DEFAULT_BAN_COOLDOWN if error.status_code == BAN_STATUS else (
            DEFAULT_RATE_LIMIT_COOLDOWN)
        return default.total_seconds()
    return min(float(seconds), MAX_COOLDOWN.total_seconds())  # inf is capped too


def cooldown_classification(error: RateLimitedError) -> str:
    """The job-failure classification a cooldown started by `error` keeps (policy.classify);
    anything that is not a rate-limit classification fails closed as non-retryable."""
    code = classify(error).error_code
    return code if code in RATE_LIMIT_CODES else "upstream_retry_after_exceeded"


class ExchangeCooldowns:
    """Per-exchange cooldowns of one worker process; thread-safe."""

    def __init__(self, *, clock: Clock = time.monotonic):
        self._clock = clock
        self._state = threading.Lock()  # guards _cooldowns and _request_locks
        # exchange -> classification -> its cooldown (one deadline per classification)
        self._cooldowns: dict[str, dict[str, _Cooldown]] = {}
        self._request_locks: dict[str, threading.Lock] = {}

    def _current(self, exchange: str, now: float) -> CooldownStatus | None:
        """Drop expired events; the status of those left. Caller holds `_state`."""
        events = self._cooldowns.get(exchange)
        if events is None:
            return None
        for code in [code for code, event in events.items() if event.until <= now]:
            del events[code]
        if not events:
            del self._cooldowns[exchange]
            return None
        code = min(events, key=SEVERITY.index)
        latest = max(event.until for event in events.values())
        return CooldownStatus(latest - now, events[code].status_code, code)

    def active(self, exchange: str) -> CooldownStatus | None:
        """The running cooldown of `exchange`, or None (expired events are dropped)."""
        with self._state:
            return self._current(exchange, self._clock())

    def record(self, exchange: str, error: RateLimitedError) -> float:
        """Start or extend (never shorten) the cooldown of this event's classification;
        returns the seconds until the exchange may be contacted again."""
        seconds = cooldown_seconds(error)
        code = cooldown_classification(error)
        with self._state:
            now = self._clock()
            events = self._cooldowns.setdefault(exchange, {})
            current = events.get(code)
            if current is None or now + seconds > current.until:
                events[code] = _Cooldown(now + seconds, error.status_code)
            return self._current(exchange, now).remaining

    def _request_lock(self, exchange: str) -> threading.Lock:
        with self._state:
            return self._request_locks.setdefault(exchange, threading.Lock())

    @contextmanager
    def guard(self, exchange: str) -> Iterator[None]:
        """Around one exchange request: refuse it during a cooldown (raises
        ExchangeCooldownError, nothing sent) and record the cooldown when the
        request itself is rate-limited (the RateLimitedError is re-raised)."""
        with self._request_lock(exchange):
            status = self.active(exchange)
            if status is not None:
                raise ExchangeCooldownError(exchange, status.remaining,
                                            status_code=status.status_code,
                                            original_error_code=status.error_code)
            try:
                yield
            except ExchangeCooldownError:
                raise  # a skip is not a new rate limit: never recorded as one
            except RateLimitedError as error:
                self.record(exchange, error)
                raise


class CooldownGuardedAdapter:
    """An ExchangeAdapter whose every exchange request passes `ExchangeCooldowns.guard`."""

    def __init__(self, adapter: ExchangeAdapter, cooldowns: ExchangeCooldowns):
        self._adapter, self._cooldowns = adapter, cooldowns
        self.name = adapter.name
        self.pagination = adapter.pagination

    def supported_market_types(self) -> frozenset[MarketType]:
        return self._adapter.supported_market_types()

    def max_candles_per_request(self, market_type: MarketType) -> int:
        return self._adapter.max_candles_per_request(market_type)

    def fetch_instruments(self, market_type: MarketType) -> list[InstrumentInfo]:
        with self._cooldowns.guard(self.name):
            return self._adapter.fetch_instruments(market_type)

    def fetch_candles(self, market_type, native_symbol, interval, start, end=None,
                      limit=None) -> list[Candle]:
        with self._cooldowns.guard(self.name):
            return self._adapter.fetch_candles(market_type, native_symbol, interval, start,
                                               end=end, limit=limit)

    def close(self) -> None:
        close = getattr(self._adapter, "close", None)
        if close is not None:
            close()
