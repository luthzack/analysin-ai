"""make market_candles.trade_count nullable

Bybit and OKX klines do not report a trade count. `Candle.trade_count` is
`None` for them, which means "not reported" (TD-19); storing 0 instead would
be false data. The column therefore allows NULL.

The downgrade restores NOT NULL only when no row has a NULL trade count. It
refuses otherwise: it never invents values and never deletes rows.

Revision ID: d9b9a0043a96
Revises: c10f029cf102
Create Date: 2026-11-15 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd9b9a0043a96'
down_revision: Union[str, Sequence[str], None] = 'c10f029cf102'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.alter_column(
        "market_candles",
        "trade_count",
        existing_type=sa.BigInteger(),
        existing_nullable=False,
        nullable=True,
    )


def downgrade() -> None:
    """Downgrade schema; refuses if any trade_count is NULL."""
    nulls = op.get_bind().execute(
        sa.text("SELECT count(*) FROM market_candles WHERE trade_count IS NULL")
    ).scalar_one()
    if nulls:
        raise RuntimeError(
            f"Cannot downgrade: {nulls} market_candles row(s) have trade_count NULL "
            "(not reported by the exchange). Refusing to invent values or delete data; "
            "resolve these rows explicitly before downgrading."
        )
    op.alter_column(
        "market_candles",
        "trade_count",
        existing_type=sa.BigInteger(),
        existing_nullable=True,
        nullable=False,
    )
