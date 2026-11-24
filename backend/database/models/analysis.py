"""Persisted analysis of one exchange market and interval (T3.3; persistence is T7.7).

`exchange_market_id` names the analysed market; `interval` replaces the former
`timeframe`. `asset_id` is optional while global asset mapping (T4.6) does not
exist. When it is set, the composite foreign key
(exchange_market_id, asset_id) -> exchange_markets (id, base_asset_id) requires it
to be the market's mapped base asset (PostgreSQL MATCH SIMPLE: not checked while
`asset_id` is NULL; the plain `exchange_market_id` FK always is), so an analysis
can never name an asset inconsistent with its market (TD-62).

Keep these definitions in sync with migration 7c3e5a9d2b41.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.database.connection import Base
from backend.database.models.market_candle import INTERVALS_SQL

ANALYSIS_CHECKS: dict[str, str] = {
    "ck_analyses_interval": f'"interval" IN ({INTERVALS_SQL})',
    "ck_analyses_timestamps":
        "started_at IS NULL OR completed_at IS NULL OR started_at <= completed_at",
}


class Analysis(Base):
    __tablename__ = "analyses"

    __table_args__ = (
        Index("ix_analysis_status_created", "status", "created_at"),
        # Serves both foreign keys on exchange_market_id (leading column).
        Index("ix_analyses_exchange_market_asset", "exchange_market_id", "asset_id"),
        ForeignKeyConstraint(
            ["exchange_market_id", "asset_id"],
            ["exchange_markets.id", "exchange_markets.base_asset_id"],
            name="fk_analyses_market_base_asset",
            ondelete="RESTRICT",
        ),
        *(CheckConstraint(condition, name=name) for name, condition in ANALYSIS_CHECKS.items()),
    )

    id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
    )

    # NULL while the market has no mapped base asset (T4.6); see module docstring.
    asset_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("assets.id", ondelete="RESTRICT", name="analyses_asset_id_fkey"),
        nullable=True,
    )

    exchange_market_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("exchange_markets.id", ondelete="RESTRICT",
                   name="analyses_exchange_market_id_fkey"),
        nullable=False,
    )

    interval: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="PENDING",
        server_default="PENDING",
    )

    summary: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
