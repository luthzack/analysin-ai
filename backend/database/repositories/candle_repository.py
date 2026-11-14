from datetime import datetime
from typing import Any, Mapping, Sequence

from sqlalchemy import select, func, delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend.database.models.market_candle import MarketCandle


def upsert_candles(
    db: Session,
    candles: Sequence[Mapping[str, Any]],
) -> int:
    """
    Insert multiple candles.
    Update existing candles when their unique identity already exists.
    """

    if not candles:
        return 0

    statement = insert(MarketCandle).values(list(candles))

    statement = statement.on_conflict_do_update(
        constraint="uq_market_candle_identity",
        set_={
            "close_time": statement.excluded.close_time,
            "open": statement.excluded.open,
            "high": statement.excluded.high,
            "low": statement.excluded.low,
            "close": statement.excluded.close,
            "base_volume": statement.excluded.base_volume,
            "quote_volume": statement.excluded.quote_volume,
            "trade_count": statement.excluded.trade_count,
            "is_closed": statement.excluded.is_closed,
            "retrieved_at": func.now(),
        },
    )

    try:
        db.execute(statement)
        db.commit()
        return len(candles)
    except Exception:
        db.rollback()
        raise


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
