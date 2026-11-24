"""One OHLCV candle of one exchange market (T3.2).

Identity: (exchange_market_id, interval, open_time). The exchange, market type
and native symbol live on `exchange_markets`; `backend.database.candle_store`
alone maps a `MarketRef` to that row (TD-51).

Database CHECK constraints (TD-16) enforce only part of the candle rules:
supported interval, close_time > open_time, finite prices and volumes, low > 0,
OHLC consistency, non-negative volumes and trade count. Finite: NUMERIC(p,s) stores
NaN, which compares greater than every number and would pass the price and volume
checks, so `ck_market_candles_finite` rejects it; +/-Infinity is already rejected by
the constrained column type (SQLSTATE 22003), and the CHECK excludes it as well in
case the type is ever unconstrained.
`backend.market.candles.validate_candle` enforces more before any write through the
candle store: open_time aligned to the interval, close_time < open_time + interval,
Decimal and int types; `candle_store` also checks exact representability (TD-53).
Rows written with raw SQL bypass those application rules.

Keep these definitions in sync with migration 7c3e5a9d2b41.
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.database.connection import Base
from backend.market.intervals import INTERVALS

INTERVALS_SQL = ", ".join(f"'{name}'" for name in INTERVALS)

NUMERIC_VALUE_COLUMNS = ("open", "high", "low", "close", "base_volume", "quote_volume")
# NaN = NaN is true for NUMERIC, so NOT IN rejects NaN as well as +/-Infinity.
_NON_FINITE_SQL = "'NaN'::numeric, 'Infinity'::numeric, '-Infinity'::numeric"

MARKET_CANDLE_CHECKS: dict[str, str] = {
    "ck_market_candles_interval": f'"interval" IN ({INTERVALS_SQL})',
    "ck_market_candles_close_after_open": "close_time > open_time",
    "ck_market_candles_finite": " AND ".join(
        f"{column} NOT IN ({_NON_FINITE_SQL})" for column in NUMERIC_VALUE_COLUMNS),
    "ck_market_candles_prices":
        "low > 0 AND high >= open AND high >= close AND low <= open AND low <= close",
    "ck_market_candles_volumes": "base_volume >= 0 AND quote_volume >= 0",
    "ck_market_candles_trade_count": "trade_count IS NULL OR trade_count >= 0",
}


class MarketCandle(Base):
    __tablename__ = "market_candles"

    __table_args__ = (
        # Also serves every candle lookup (leading exchange_market_id, interval) and
        # the foreign key; no separate lookup index is needed.
        UniqueConstraint(
            "exchange_market_id",
            "interval",
            "open_time",
            name="uq_market_candles_identity",
        ),
        *(CheckConstraint(condition, name=name)
          for name, condition in MARKET_CANDLE_CHECKS.items()),
    )

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
    )

    exchange_market_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("exchange_markets.id", ondelete="RESTRICT",
                   name="market_candles_exchange_market_id_fkey"),
        nullable=False,
    )

    interval: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
    )

    open_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    close_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    open: Mapped[Decimal] = mapped_column(
        Numeric(30, 12),
        nullable=False,
    )

    high: Mapped[Decimal] = mapped_column(
        Numeric(30, 12),
        nullable=False,
    )

    low: Mapped[Decimal] = mapped_column(
        Numeric(30, 12),
        nullable=False,
    )

    close: Mapped[Decimal] = mapped_column(
        Numeric(30, 12),
        nullable=False,
    )

    base_volume: Mapped[Decimal] = mapped_column(
        Numeric(38, 18),
        nullable=False,
    )

    quote_volume: Mapped[Decimal] = mapped_column(
        Numeric(38, 18),
        nullable=False,
    )

    # NULL: the exchange does not report a trade count (Bybit, OKX); never 0 (TD-19).
    trade_count: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
    )

    is_closed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )

    retrieved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
