"""PostgreSQL implementations of the ingestion `CandleStore` and the analysis
`CandleReader` protocols (T5.3).

Transaction ownership (TD-51): every public method obtains one session from
the injected factory and runs as exactly one unit of work through
`backend.database.unit_of_work.transaction`, then closes the session. Each
`upsert()` call is therefore durable on its own (an interrupted backfill keeps
the chunks written before the failure), and a failure inside one call rolls back
that whole call. The repository stays flush-only (TD-17).

Factory contract: `session_factory` must return a *new* session that no other
code uses (e.g. a `sessionmaker`), because the store commits and closes every
session it obtains. As a safeguard the store refuses, before any SQL, a session
that is visibly in use: already in a transaction or holding pending new, dirty or
deleted objects (`SessionOwnershipError`; the session is neither committed nor
closed). This check cannot prove ownership: an idle session that a caller still
holds would pass it, and returning one is a violation of the contract.

Validation happens before any session is opened or SQL is issued: the identity,
the interval, every candle (`validate_candle`) and exact representability of
every value in the column types (TD-53). Values are never rounded and Decimal is
never converted to float.

Market resolution (T3.2): the stored candle identity is (exchange_market_id,
interval, open_time). The mapping from `MarketRef` (exchange, market_type,
native_symbol) to the `exchange_markets` row lives only in this module, so the
ingestion and analysis protocols are unchanged. Reads resolve the market in the
same statement (a scalar subquery): an unknown market simply has no candles and
no row is created. `upsert()` resolves the market inside its own transaction and,
if the market is new, inserts an identity-only `exchange_markets` row (asset
mapping, sizes and trading status NULL until instrument sync, T4.6; nothing is
inferred from the symbol), so the market row and its first candles commit or roll
back together.
"""

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from backend.core.errors import ValidationError
from backend.database.models.exchange_market import ExchangeMarket
from backend.database.models.market_candle import MarketCandle
from backend.database.repositories.candle_repository import (
    get_latest_open_time,
    get_open_times_between,
    get_recent_candle_rows,
    upsert_candles,
)
from backend.database.repositories.exchange_market_repository import (
    ensure_exchange_market_id,
    exchange_market_id_subquery,
)
from backend.database.unit_of_work import transaction
from backend.exchanges.base import MarketType
from backend.ingestion.sync import MarketRef
from backend.market.candles import Candle, validate_candle
from backend.market.intervals import ensure_utc, interval_delta

SessionFactory = Callable[[], Session]

_COLUMNS = MarketCandle.__table__.c
_MARKET_COLUMNS = ExchangeMarket.__table__.c
_DECIMAL_COLUMNS = ("open", "high", "low", "close", "base_volume", "quote_volume")
_BIGINT_MAX = 2**63 - 1


class SessionOwnershipError(RuntimeError):
    """The session factory returned a session that is visibly in use elsewhere."""


@contextmanager
def _own_session(session_factory: SessionFactory) -> Iterator[Session]:
    """One session from the factory as one unit of work: commit or roll back, then close.

    A session already in a transaction or holding pending changes is refused
    before any SQL and is left exactly as it was (not committed, not closed).
    """
    session = session_factory()
    if session.in_transaction() or session.new or session.dirty or session.deleted:
        raise SessionOwnershipError(
            "session_factory returned a session that is already in a transaction or has "
            "pending changes; the store requires a new session it alone uses"
        )
    with session, transaction(session):
        yield session


def fits_numeric(value: Decimal, precision: int, scale: int) -> bool:
    """True if a finite Decimal is stored exactly (no rounding, no overflow) in
    NUMERIC(precision, scale). Uses only the digit tuple: no float, no rounding
    context."""
    _sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):  # NaN / Infinity
        return False
    digit_list = list(digits)
    while exponent < 0 and len(digit_list) > 1 and digit_list[-1] == 0:
        digit_list.pop()  # trailing fractional zeros do not need scale
        exponent += 1
    if digit_list == [0]:
        return True
    fractional_digits = max(0, -exponent)
    integer_digits = max(0, len(digit_list) + exponent)
    return fractional_digits <= scale and integer_digits <= precision - scale


def _check_text(name: str, value: object, column) -> str:
    max_length = column.type.length
    if not isinstance(value, str) or not value:
        raise ValidationError(f"{name} must be a non-empty string")
    if "\x00" in value:
        raise ValidationError(f"{name} must not contain a NUL byte")
    if value != value.strip():
        raise ValidationError(f"{name} must not have leading or trailing whitespace")
    if len(value) > max_length:
        raise ValidationError(f"{name} {value!r} exceeds {max_length} characters")
    return value


def _identity(market: MarketRef, interval: str) -> dict[str, str]:
    """Validated values identifying one market and interval: the `exchange_markets`
    identity (exchange, market_type, native_symbol) plus the candle interval."""
    if not isinstance(market, MarketRef):
        raise ValidationError("market must be a MarketRef")
    if not isinstance(interval, str):
        raise ValidationError(f"interval must be a string, got {type(interval).__name__}")
    interval_delta(interval)  # raises ValidationError for unsupported intervals
    try:
        market_type = MarketType(market.market_type)
    except ValueError:
        raise ValidationError(f"Unknown market_type {market.market_type!r}") from None
    return {
        "exchange": _check_text("exchange", market.exchange, _MARKET_COLUMNS.exchange),
        "market_type": _check_text("market_type", market_type.value,
                                   _MARKET_COLUMNS.market_type),
        "native_symbol": _check_text("symbol", market.native_symbol,
                                     _MARKET_COLUMNS.native_symbol),
        "interval": _check_text("interval", interval, _COLUMNS.interval),
    }


def _market_key(identity: Mapping[str, str]) -> dict[str, str]:
    return {k: identity[k] for k in ("exchange", "market_type", "native_symbol")}


def _market_id_expression(identity: Mapping[str, str]):
    """SQL expression resolving the market id within a read statement (NULL if unknown)."""
    return exchange_market_id_subquery(**_market_key(identity))


def _check_candle_type(candle: object) -> Candle:
    if not isinstance(candle, Candle):
        raise ValidationError(f"expected a Candle, got {type(candle).__name__}")
    return candle


def _check_storable(candle: Candle) -> Candle:
    """Reject values PostgreSQL would round or overflow. Assumes validate_candle passed."""
    where = candle.open_time.isoformat()
    for name in _DECIMAL_COLUMNS:
        column_type = _COLUMNS[name].type
        if not fits_numeric(getattr(candle, name), column_type.precision, column_type.scale):
            raise ValidationError(
                f"{name} {getattr(candle, name)} at {where} is not exactly representable in "
                f"NUMERIC({column_type.precision},{column_type.scale})"
            )
    if candle.trade_count is not None and candle.trade_count > _BIGINT_MAX:
        raise ValidationError(f"trade_count at {where} exceeds the BIGINT range")
    return candle


def candle_to_row(exchange_market_id: int, interval: str, candle: Candle) -> dict[str, Any]:
    return {
        "exchange_market_id": exchange_market_id,
        "interval": interval,
        "open_time": ensure_utc(candle.open_time),
        "close_time": ensure_utc(candle.close_time),
        "open": candle.open,
        "high": candle.high,
        "low": candle.low,
        "close": candle.close,
        "base_volume": candle.base_volume,
        "quote_volume": candle.quote_volume,
        "trade_count": candle.trade_count,
        "is_closed": candle.is_closed,
    }


def row_to_candle(row: Mapping[str, Any]) -> Candle:
    return Candle(
        open_time=ensure_utc(row["open_time"]),
        close_time=ensure_utc(row["close_time"]),
        open=row["open"],
        high=row["high"],
        low=row["low"],
        close=row["close"],
        base_volume=row["base_volume"],
        quote_volume=row["quote_volume"],
        trade_count=row["trade_count"],
        is_closed=row["is_closed"],
    )


class PostgresCandleStore:
    """`backend.ingestion.sync.CandleStore` backed by `market_candles`."""

    def __init__(self, session_factory: SessionFactory):
        """`session_factory` must return a new, unused session per call (see module docstring)."""
        self._session_factory = session_factory

    def latest_open_time(self, market: MarketRef, interval: str) -> datetime | None:
        identity = _identity(market, interval)
        with _own_session(self._session_factory) as session:
            latest = get_latest_open_time(session, _market_id_expression(identity),
                                          identity["interval"])
        return None if latest is None else ensure_utc(latest)

    def open_times_between(
        self, market: MarketRef, interval: str, start: datetime, end: datetime
    ) -> list[datetime]:
        """Stored open times in [start, end], both inclusive, oldest first, in UTC."""
        identity = _identity(market, interval)
        start, end = ensure_utc(start), ensure_utc(end)
        with _own_session(self._session_factory) as session:
            times = get_open_times_between(session, _market_id_expression(identity),
                                           identity["interval"], start_time=start,
                                           end_time=end)
        return [ensure_utc(t) for t in times]

    def upsert(self, market: MarketRef, interval: str, candles: Sequence[Candle]) -> int:
        """Insert or correct candles in one transaction; return rows inserted or changed.

        The whole batch is validated before any database I/O; one invalid candle
        rejects the batch and nothing is written.
        """
        identity = _identity(market, interval)
        checked = [_check_storable(validate_candle(_check_candle_type(c), interval))
                   for c in candles]
        if not checked:
            return 0
        with _own_session(self._session_factory) as session:
            market_id = ensure_exchange_market_id(session, **_market_key(identity))
            rows = [candle_to_row(market_id, interval, c) for c in checked]
            return upsert_candles(session, rows)


class PostgresCandleReader:
    """`backend.services.market_analysis.CandleReader` backed by `market_candles`."""

    def __init__(self, session_factory: SessionFactory):
        """`session_factory` must return a new, unused session per call (see module docstring)."""
        self._session_factory = session_factory

    def recent_candles(
        self, market: MarketRef, interval: str, limit: int, until: datetime | None = None
    ) -> list[Candle]:
        """Up to `limit` most recent candles, oldest first, open and closed alike.

        With `until`, only candles whose interval has ended by then are eligible:
        open_time + interval <= until (inclusive point-in-time cutoff, TD-52).
        """
        identity = _identity(market, interval)
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValidationError("limit must be an integer")
        if limit < 1:
            raise ValidationError("limit must be >= 1")
        cutoff = None if until is None else ensure_utc(until) - interval_delta(interval)
        with _own_session(self._session_factory) as session:
            rows = get_recent_candle_rows(session, _market_id_expression(identity),
                                          identity["interval"], limit=limit,
                                          open_time_at_most=cutoff)
        return [row_to_candle(row) for row in rows]
