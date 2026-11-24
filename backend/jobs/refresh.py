"""Worker-side market-data refresh before a live analysis (T6.6, TD-60).

When enabled (setting `WORKER_REFRESH_MARKET_DATA`, see backend/jobs/worker.py),
the worker refreshes the requested market's candles right before analysing them,
with the existing ingestion code only: `create_adapter` -> `backfill` ->
`PostgresCandleStore.upsert`. Nothing here fetches, pages, validates, retries or
writes candles itself; the HTTP client keeps its own timeout and retries.

Window. A live analysis (`until` is None) reads the `lookback + 1` most recent
stored candles (`analyze_market`), so the refresh covers exactly those slots:
`start = floor(now) - lookback * interval` through the current candle, because
`backfill(end=None)` ends at `floor(now)`, the candle still running. backfill
fetches only the ranges missing from the store in that window plus the latest
stored candle in it, the only one that can still be stored open: a candle stored
while running is re-fetched, and closed, by the next refresh after it closes. The
running candle is stored open and `include_open=false` excludes it as before.
Writes go through the idempotent upsert (`uq_market_candle_identity`, one
transaction per chunk), so concurrent refreshes of one market cannot create
duplicate identities, and an open snapshot never reopens a closed candle.

Fallback (transparent, never silent). A failure in one of FALLBACK_ERROR_CODES,
as classified by `policy.classify()` (the worker's retry table), is caught here,
logged, and returned as a `RefreshFallback`. The worker then analyses the candles
already stored and adds `RefreshFallback.warning` to the report (`warnings` and
`evidence.known_gaps`), keeping every other warning, e.g. stale data:

| classify() code                 | upstream cause                                 | refresh |
|---------------------------------|------------------------------------------------|---------|
| `upstream_unavailable`          | 5xx, timeout or transport error, invalid JSON  | fallback|
| `upstream_rate_limited`         | 429 with a usable or no Retry-After            | fallback|
| `upstream_retry_after_exceeded` | 429 with a malformed or too long Retry-After   | fallback|
| `upstream_banned`               | 418 (IP ban)                                   | fallback|
| `upstream_rejected`             | other 4xx: the request itself is wrong         | raised  |
| `analysis_failed`               | ValidationError: unsupported market/interval,  | raised  |
|                                 | malformed exchange data                        |         |
| database / other codes          | database errors, bugs                          | raised  |

Raised errors propagate unchanged to the worker's existing failure policy.

Rate-limit cooldown (T6.7, TD-61; backend/jobs/cooldown.py). A 429 or 418 from an
exchange pauses every further request to that exchange for the cooldown (its
Retry-After, capped at 6 h, or a default), across jobs, in this worker process.
While it lasts, a refresh sends nothing and creates no adapter: it falls back at
once with a warning saying the refresh was skipped and until when. The skip keeps
the original rate limit's classification (`upstream_rate_limited`,
`upstream_retry_after_exceeded` or `upstream_banned`) in the warning and, when no
stored candles can be analysed, in the job failure (TD-58 semantics unchanged).
The state is process-local: lost on restart and not shared between workers.

Partial failure. backfill fetches the missing ranges oldest first and writes each
one (one chunk, as a window of at most 1001 candles is below its 5000-candle
chunk size) in its own transaction before fetching the next; a range's pages are
all fetched before anything of it is written. If a later range fails, the earlier
ranges stay committed, the failed range writes nothing, and nothing is deleted or
altered: the fallback analysis sees exactly the stored candles, so its
`candle_count`, `as_of` and gap/stale warnings describe them truthfully.

URLs (T6.7). At startup every exchange base URL the adapters use
(`registry.ADAPTER_URL_SETTINGS`, including the Binance futures client the
Binance adapter always creates) must be `http(s)://host[:port][/path]`: no
whitespace or control characters, a valid host name or IP literal, a port in
1-65535 if given, no credentials, query or fragment, and accepted by httpx. Only
host names are logged; error messages name the setting, never its value.
"""

import ipaddress
import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.errors import ExternalServiceError, ServiceNotConfiguredError
from backend.database.candle_store import PostgresCandleStore
from backend.exchanges.base import ExchangeAdapter
from backend.exchanges.registry import ADAPTER_URL_SETTINGS, create_adapter
from backend.ingestion.sync import CandleStore, MarketRef, backfill
from backend.jobs.cooldown import CooldownGuardedAdapter, ExchangeCooldownError, ExchangeCooldowns
from backend.jobs.policy import classify
from backend.market.intervals import ensure_utc, floor_time, interval_delta

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Session]
AdapterFactory = Callable[[str], ExchangeAdapter]
StoreFactory = Callable[[SessionFactory], CandleStore]

FALLBACK_ERROR_CODES = frozenset({
    "upstream_unavailable",
    "upstream_rate_limited",
    "upstream_retry_after_exceeded",
    "upstream_banned",
})

# Every base URL the adapters the refresh creates read (registry.ADAPTER_URL_SETTINGS).
REFRESH_URL_SETTINGS = tuple(name for names in ADAPTER_URL_SETTINGS.values() for name in names)


@dataclass(frozen=True)
class RefreshFallback:
    """A refresh that failed in a fallback category: analyse the stored candles."""

    error: BaseException  # the original upstream error, re-raised if no analysis is possible
    error_code: str  # policy.classify() code, one of FALLBACK_ERROR_CODES
    warning: str  # added to the report; no URL, parameters or response body


def _utc_now() -> datetime:
    return datetime.now(UTC)


def refresh_start(now: datetime, interval: str, lookback: int) -> datetime:
    """First open time of the refresh window: `lookback` closed candles plus the
    current one, i.e. the `lookback + 1` candles a live analysis reads."""
    return floor_time(ensure_utc(now), interval) - lookback * interval_delta(interval)


def fallback_warning(exchange: str, error_code: str, status_code: int | None) -> str:
    """The report warning: exchange, error code and HTTP error status only."""
    shown = isinstance(status_code, int) and status_code >= 400  # not e.g. 200 + invalid JSON
    detail = f"{error_code}, HTTP {status_code}" if shown else error_code
    return (f"Market data refresh from {exchange} failed ({detail}); the analysis used "
            "candles already stored in the database as a fallback, so it may not include "
            "the latest market data.")


def cooldown_warning(exchange: str, error_code: str, until: datetime) -> str:
    """The report warning for a refresh skipped by a rate-limit cooldown."""
    stamp = ensure_utc(until).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (f"Market data refresh from {exchange} was skipped: the exchange rate-limited "
            f"earlier requests ({error_code}) and refreshes are paused until {stamp}; the "
            "analysis used candles already stored in the database as a fallback, so it may "
            "not include the latest market data.")


def fallback_for(error: BaseException, exchange: str, *,
                 now: datetime | None = None) -> RefreshFallback | None:
    """The fallback for an upstream availability failure, or None (re-raise it).

    `now` (default: the current time) dates the end of a cooldown in its warning.
    """
    if not isinstance(error, (ExternalServiceError, TimeoutError, ConnectionError)):
        return None
    code = classify(error).error_code
    if code not in FALLBACK_ERROR_CODES:
        return None
    if isinstance(error, ExchangeCooldownError):
        until = (now if now is not None else _utc_now()) + timedelta(
            seconds=math.ceil(error.remaining))
        warning = cooldown_warning(exchange, code, until)
    else:
        warning = fallback_warning(exchange, code, getattr(error, "status_code", None))
    return RefreshFallback(error=error, error_code=code, warning=warning)


def _close(adapter: ExchangeAdapter, exchange: str) -> None:
    close = getattr(adapter, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception:  # never mask the refresh outcome; the clients are discarded anyway
        logger.warning("closing the %s adapter failed", exchange, exc_info=True)


class MarketDataRefresher:
    """Refresh one market's candles for a live analysis; see the module docstring.

    `adapter_factory(exchange)` returns a new adapter per refresh (closed in a
    `finally`); `store_factory(session_factory)` returns the CandleStore
    (default `PostgresCandleStore`, which owns its sessions and transactions,
    independent of the job's lease). `cooldowns` (default: a new, empty
    registry owned by this refresher) holds the rate-limit cooldowns; the worker
    keeps one refresher for its lifetime, so they persist across its jobs.
    """

    def __init__(self, adapter_factory: AdapterFactory, *,
                 now: Callable[[], datetime] = _utc_now,
                 store_factory: StoreFactory = PostgresCandleStore,
                 cooldowns: ExchangeCooldowns | None = None):
        self._adapter_factory = adapter_factory
        self._now = now
        self._store_factory = store_factory
        self.cooldowns = cooldowns if cooldowns is not None else ExchangeCooldowns()

    def __call__(self, session_factory: SessionFactory, market: MarketRef, interval: str,
                 lookback: int) -> RefreshFallback | None:
        """None if the refresh succeeded; a RefreshFallback for a fallback failure
        or while the exchange is in a rate-limit cooldown (nothing sent then).

        Any other exception (invalid request or configuration, malformed exchange
        data, database errors, bugs) propagates unchanged.
        """
        now = ensure_utc(self._now())  # one clock reading for the window and its end
        paused = self.cooldowns.active(market.exchange)
        if paused is not None:  # no adapter, no store access, no request
            fallback = fallback_for(
                ExchangeCooldownError(market.exchange, paused.remaining,
                                      status_code=paused.status_code,
                                      original_error_code=paused.error_code),
                market.exchange, now=now)
            logger.warning("market-data refresh of %s %s %s skipped: rate-limit cooldown "
                           "(%s), %d s left; analysing stored candles", market.exchange,
                           market.native_symbol, interval, fallback.error_code,
                           math.ceil(paused.remaining))
            return fallback
        start = refresh_start(now, interval, lookback)
        adapter = CooldownGuardedAdapter(self._adapter_factory(market.exchange),
                                         self.cooldowns)
        try:
            result = backfill(adapter, self._store_factory(session_factory), market, interval,
                              start, now=lambda: now)
        except Exception as exc:
            fallback = fallback_for(exc, market.exchange, now=now)
            if fallback is None:
                raise
            paused = self.cooldowns.active(market.exchange)
            logger.warning("market-data refresh of %s %s %s failed (%s: %s); analysing "
                           "stored candles%s", market.exchange, market.native_symbol, interval,
                           fallback.error_code, type(exc).__name__,
                           "" if paused is None else
                           f"; requests to {market.exchange} paused for "
                           f"{math.ceil(paused.remaining)} s")
            return fallback
        finally:
            _close(adapter, market.exchange)
        logger.info("market-data refresh of %s %s %s: fetched=%d written=%d requests=%d",
                    market.exchange, market.native_symbol, interval, result.fetched,
                    result.written, result.requests)
        return None


_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def _valid_host(host: str) -> bool:
    """An IP literal, or an ASCII DNS name (letters, digits, inner hyphens; the last
    label not all digits, which would be a malformed IPv4 address)."""
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    name = host[:-1] if host.endswith(".") else host
    labels = name.split(".")
    return (0 < len(name) <= 253 and all(_DNS_LABEL.fullmatch(label) for label in labels)
            and not labels[-1].isdigit())


def validate_exchange_url(name: str, value: object) -> str:
    """The host of a usable exchange base URL; ServiceNotConfiguredError otherwise.

    Accepted: `http(s)://host[:port][/path]` (see the module docstring). The value is
    never echoed in the error: it is configuration and may hold credentials.
    """
    def invalid(problem: str) -> ServiceNotConfiguredError:
        return ServiceNotConfiguredError(
            f"{name} {problem}; market-data refresh needs an absolute URL of the form "
            "http(s)://host[:port][/path]")

    if not isinstance(value, str) or not value:
        raise invalid("is empty")
    if any(char.isspace() or not char.isprintable() for char in value):
        raise invalid("contains whitespace or control characters")
    if not value.isascii():
        raise invalid("contains non-ASCII characters")
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port  # .port raises for a malformed port
    except ValueError:
        raise invalid("is not a valid URL (malformed host or port)") from None
    if parts.scheme not in ("http", "https"):
        raise invalid("must use http or https")
    if "@" in parts.netloc:
        raise invalid("must not contain credentials")
    if parts.query or parts.fragment or "?" in value or "#" in value:
        raise invalid("must not contain a query or fragment")
    if not host or not _valid_host(host):
        raise invalid("has no valid host name")
    if port is not None and not 1 <= port <= 65535:
        raise invalid("has a port outside 1-65535")
    expected_netloc = (f"[{host}]" if ":" in host else host) + (
        "" if port is None else f":{port}")
    if parts.netloc.lower() != expected_netloc.lower():  # e.g. "host:" or "host:08080x"
        raise invalid("is not a valid URL (malformed host or port)")
    try:
        httpx.URL(value)
    except httpx.InvalidURL:
        raise invalid("is not a valid URL") from None
    return host


def build_market_data_refresher(settings: Settings) -> MarketDataRefresher:
    """The worker's refresher: adapters from the registry with these settings.

    Raises ServiceNotConfiguredError (before any job runs) if a base URL any
    adapter uses (REFRESH_URL_SETTINGS) is not valid (`validate_exchange_url`), so a
    malformed URL is never turned into per-job failures or fallbacks. Logs host
    names only. The refresher starts with no cooldown (process-local state).
    """
    hosts = {name: validate_exchange_url(name, getattr(settings, name, None))
             for name in REFRESH_URL_SETTINGS}
    logger.info("market-data refresh enabled (%s)",
                ", ".join(f"{name} host {host}" for name, host in hosts.items()))
    return MarketDataRefresher(lambda exchange: create_adapter(exchange, settings))
