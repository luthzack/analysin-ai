"""One tradable instrument on one exchange (T3.1, TD-12, TD-62).

The identity is (exchange, market_type, native_symbol), the same triple as the
ingestion-facing `MarketRef`; candles and analyses reference the row by id.

Global asset mapping is a separate, explicit workflow (T4.6): the base, quote and
settle asset foreign keys are NULL until that workflow sets them, and nothing in
the database layer infers them (e.g. by splitting the symbol). `is_trading` and the
tick/step/contract sizes are NULL until instrument information has been synced
(`backend.exchanges.base.InstrumentInfo`): NULL means "not known yet", never a
default.

Keep these definitions in sync with migration 7c3e5a9d2b41.
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.database.connection import Base
from backend.exchanges.base import MarketType

MARKET_TYPES_SQL = ", ".join(f"'{m.value}'" for m in MarketType)

EXCHANGE_MARKET_CHECKS: dict[str, str] = {
    "ck_exchange_markets_market_type": f"market_type IN ({MARKET_TYPES_SQL})",
    "ck_exchange_markets_exchange_format": "exchange <> '' AND exchange = btrim(exchange)",
    "ck_exchange_markets_native_symbol_format":
        "native_symbol <> '' AND native_symbol = btrim(native_symbol)",
    "ck_exchange_markets_tick_size": "tick_size IS NULL OR tick_size > 0",
    "ck_exchange_markets_step_size": "step_size IS NULL OR step_size > 0",
    "ck_exchange_markets_contract_size": "contract_size IS NULL OR contract_size > 0",
    "ck_exchange_markets_distinct_assets":
        "base_asset_id IS NULL OR quote_asset_id IS NULL OR base_asset_id <> quote_asset_id",
}


class ExchangeMarket(Base):
    __tablename__ = "exchange_markets"

    __table_args__ = (
        UniqueConstraint("exchange", "market_type", "native_symbol",
                         name="uq_exchange_markets_identity"),
        # Target of the analyses composite FK (exchange_market_id, asset_id) ->
        # (id, base_asset_id): an analysis can only name the market's own base asset.
        UniqueConstraint("id", "base_asset_id", name="uq_exchange_markets_id_base_asset"),
        Index("ix_exchange_markets_base_asset_id", "base_asset_id"),
        Index("ix_exchange_markets_quote_asset_id", "quote_asset_id"),
        Index("ix_exchange_markets_settle_asset_id", "settle_asset_id"),
        *(CheckConstraint(condition, name=name)
          for name, condition in EXCHANGE_MARKET_CHECKS.items()),
    )

    id: Mapped[int] = mapped_column(
        Integer,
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

    native_symbol: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
    )

    # NULL until mapped explicitly to global assets (T4.6); never inferred.
    base_asset_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("assets.id", ondelete="RESTRICT",
                   name="exchange_markets_base_asset_id_fkey"),
        nullable=True,
    )

    quote_asset_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("assets.id", ondelete="RESTRICT",
                   name="exchange_markets_quote_asset_id_fkey"),
        nullable=True,
    )

    settle_asset_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("assets.id", ondelete="RESTRICT",
                   name="exchange_markets_settle_asset_id_fkey"),
        nullable=True,
    )

    # NULL until instrument information is synced (InstrumentInfo, T4.6).
    is_trading: Mapped[bool | None] = mapped_column(
        Boolean,
        nullable=True,
    )

    tick_size: Mapped[Decimal | None] = mapped_column(
        Numeric(38, 18),
        nullable=True,
    )

    step_size: Mapped[Decimal | None] = mapped_column(
        Numeric(38, 18),
        nullable=True,
    )

    contract_size: Mapped[Decimal | None] = mapped_column(
        Numeric(38, 18),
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

    def __repr__(self) -> str:
        return (f"ExchangeMarket(id={self.id}, exchange={self.exchange!r}, "
                f"market_type={self.market_type!r}, native_symbol={self.native_symbol!r})")
