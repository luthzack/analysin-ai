
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.database.connection import Base


class MarketCandle(Base):
    __tablename__ = "market_candles"

    __table_args__ = (
        UniqueConstraint(
            "exchange",
            "market_type",
            "symbol",
            "interval",
            "open_time",
            name="uq_market_candle_identity",
        ),
        Index(
            "ix_market_candle_lookup",
            "symbol",
            "market_type",
            "interval",
            "open_time",
        ),
    )

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
    )

    exchange: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
    )

    market_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )

    symbol: Mapped[str] = mapped_column(
        String(50),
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
