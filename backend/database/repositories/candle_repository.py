from datetime import datetime
from typing import Any, Mapping, Sequence

from sqlalchemy import and_, func, not_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend.database.models.market_candle import MarketCandle


IDENTITY_COLUMNS = ("exchange", "market_type", "symbol", "interval", "open_time")
VALUE_COLUMNS = (
    "close_time", "open", "high", "low", "close",
    "base_volume", "quote_volume", "trade_count", "is_closed",
)
REQUIRED_COLUMNS = IDENTITY_COLUMNS + VALUE_COLUMNS

# PostgreSQL allows at most 65,535 bind parameters per statement; with 14
# columns per row, 1,000 rows (14,000 parameters) stays far below that.
UPSERT_CHUNK_ROWS = 1_000


def dedupe_candle_rows(candles: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Collapse rows with the same identity: a closed row beats an open one,
    otherwise the later row wins. Required because one INSERT ... ON CONFLICT
    statement cannot touch the same row twice."""
    chosen: dict[tuple, Mapping[str, Any]] = {}
    for row in candles:
        missing = [c for c in REQUIRED_COLUMNS if c not in row]
        if missing:
            raise ValueError(f"Candle row missing columns: {', '.join(missing)}")
        key = tuple(row[c] for c in IDENTITY_COLUMNS)
        current = chosen.get(key)
        if current is None or row["is_closed"] or not current["is_closed"]:
            chosen[key] = row
    return list(chosen.values())


def build_upsert_statement(rows: Sequence[Mapping[str, Any]]):
    """INSERT ... ON CONFLICT DO UPDATE that

    - overwrites an existing candle with corrected values (closed candles may
      be corrected by newer closed data);
    - never lets an open snapshot overwrite a stored closed candle;
    - skips rows whose values are unchanged, so the statement's rowcount is
      the number of rows actually inserted or changed.

    `retrieved_at` therefore records when the stored values last changed.
    """
    statement = insert(MarketCandle).values([{c: r[c] for c in REQUIRED_COLUMNS} for r in rows])
    excluded = statement.excluded
    table = MarketCandle.__table__.c

    stored_closed_incoming_open = and_(table.is_closed.is_(True), excluded.is_closed.is_(False))
    values_changed = tuple_(*(table[c] for c in VALUE_COLUMNS)).is_distinct_from(
        tuple_(*(excluded[c] for c in VALUE_COLUMNS))
    )
    return statement.on_conflict_do_update(
        constraint="uq_market_candle_identity",
        set_={**{c: excluded[c] for c in VALUE_COLUMNS}, "retrieved_at": func.now()},
        where=and_(not_(stored_closed_incoming_open), values_changed),
    )


def upsert_candles(
    db: Session,
    candles: Sequence[Mapping[str, Any]],
) -> int:
    """Insert or correct candles; return the number of rows inserted or changed.

    Rows are de-duplicated by identity and written in chunks within the
    caller's transaction. Does not commit: the caller owns the unit of work.
    """
    rows = dedupe_candle_rows(candles)
    if not rows:
        return 0

    affected = 0
    for i in range(0, len(rows), UPSERT_CHUNK_ROWS):
        # SQLAlchemy 2.1 only reports INSERT rowcount when asked to preserve it
        # (statement-level option: equivalent to execution_options= on execute()).
        statement = build_upsert_statement(rows[i : i + UPSERT_CHUNK_ROWS])
        result = db.execute(statement.execution_options(preserve_rowcount=True))
        affected += result.rowcount
    return affected


def get_candles(
    db: Session,
    exchange: str,
    market_type: str,
    symbol: str,
    interval: str,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    limit: int | None = None,
) -> list[MarketCandle]:

    statement = (
        select(MarketCandle)
        .where(
            MarketCandle.exchange == exchange,
            MarketCandle.market_type == market_type,
            MarketCandle.symbol == symbol,
            MarketCandle.interval == interval,
        )
    )

    if start_time is not None:
        statement = statement.where(
            MarketCandle.open_time >= start_time
        )

    if end_time is not None:
        statement = statement.where(
            MarketCandle.open_time <= end_time
        )

    statement = statement.order_by(MarketCandle.open_time.asc())

    if limit is not None:
        if limit <= 0:
            raise ValueError("limit must be greater than zero")

        statement = statement.limit(limit)

    return list(db.scalars(statement).all())


def get_latest_candle(
    db: Session,
    exchange: str,
    market_type: str,
    symbol: str,
    interval: str,
) -> MarketCandle | None:

    statement = (
        select(MarketCandle)
        .where(
            MarketCandle.exchange == exchange,
            MarketCandle.market_type == market_type,
            MarketCandle.symbol == symbol,
            MarketCandle.interval == interval,
        )
        .order_by(MarketCandle.open_time.desc())
        .limit(1)
    )

    return db.scalar(statement)


# --- Lightweight Core reads (no ORM objects) used by backend.database.candle_store ---

CANDLE_VALUE_COLUMNS = ("open_time",) + VALUE_COLUMNS


def _identity_filter(exchange: str, market_type: str, symbol: str, interval: str):
    return and_(
        MarketCandle.exchange == exchange,
        MarketCandle.market_type == market_type,
        MarketCandle.symbol == symbol,
        MarketCandle.interval == interval,
    )


def get_latest_open_time(
    db: Session, exchange: str, market_type: str, symbol: str, interval: str
) -> datetime | None:
    """Open time of the newest stored candle for this identity, or None."""
    statement = select(func.max(MarketCandle.open_time)).where(
        _identity_filter(exchange, market_type, symbol, interval)
    )
    return db.scalar(statement)


def get_open_times_between(
    db: Session,
    exchange: str,
    market_type: str,
    symbol: str,
    interval: str,
    start_time: datetime,
    end_time: datetime,
) -> list[datetime]:
    """Stored open times in [start_time, end_time] (both inclusive), oldest first."""
    statement = (
        select(MarketCandle.open_time)
        .where(
            _identity_filter(exchange, market_type, symbol, interval),
            MarketCandle.open_time >= start_time,
            MarketCandle.open_time <= end_time,
        )
        .order_by(MarketCandle.open_time.asc())
    )
    return list(db.scalars(statement).all())


def get_recent_candle_rows(
    db: Session,
    exchange: str,
    market_type: str,
    symbol: str,
    interval: str,
    limit: int,
    open_time_at_most: datetime | None = None,
) -> list[Mapping[str, Any]]:
    """The `limit` most recent rows (optionally with open_time <= open_time_at_most),
    returned oldest first, as plain mappings of CANDLE_VALUE_COLUMNS."""
    if limit <= 0:
        raise ValueError("limit must be greater than zero")
    conditions = [_identity_filter(exchange, market_type, symbol, interval)]
    if open_time_at_most is not None:
        conditions.append(MarketCandle.open_time <= open_time_at_most)
    table = MarketCandle.__table__.c
    statement = (
        select(*(table[c] for c in CANDLE_VALUE_COLUMNS))
        .where(*conditions)
        .order_by(MarketCandle.open_time.desc())
        .limit(limit)
    )
    rows = list(db.execute(statement).mappings().all())
    rows.reverse()
    return rows
