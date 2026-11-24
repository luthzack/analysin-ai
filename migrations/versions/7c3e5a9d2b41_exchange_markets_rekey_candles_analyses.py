"""exchange_markets; re-key market_candles and analyses to exchange_market_id (T3.1-T3.3)

T3.1: creates `exchange_markets` (identity unique on exchange, market_type,
native_symbol; nullable base/quote/settle asset FKs, tick/step/contract size and
`is_trading`, all NULL until instrument sync and explicit asset mapping, T4.6).

T3.2: backfills one identity-only market per distinct (exchange, market_type,
symbol) found in `market_candles`, then re-keys every candle to
`exchange_market_id` in place: candle ids, timestamps, OHLCV, trade_count,
is_closed and retrieved_at are untouched. The new identity
(exchange_market_id, interval, open_time) is created and validated before the old
identity constraint, lookup index and columns are dropped. The new CHECK
constraints (TD-16) enforce: supported interval, close_time > open_time, finite
prices and volumes (NaN, which NUMERIC(p,s) accepts, and +/-Infinity, which the
column type already rejects), low > 0, OHLC consistency and non-negative volumes
and trade count. They are a subset of the application rules:
`validate_candle` additionally requires open_time aligned to the interval and
close_time < open_time + interval; those are not checked here or by the database.

T3.3: `analyses` gets `exchange_market_id` (FK), `interval` (renamed from
`timeframe`), `updated_at`, a nullable `asset_id` and the composite FK
(exchange_market_id, asset_id) -> exchange_markets (id, base_asset_id) (TD-62).

Upgrade refuses (RuntimeError, before any DDL) when
- a candle identity cannot be mapped safely (unknown market type, empty or
  padded exchange/symbol): it is never guessed or dropped;
- a candle violates a new CHECK: it is never rewritten;
- `analyses` has any row: an existing analysis names an asset that no market is
  mapped to yet, so it cannot satisfy the composite FK without inventing an
  asset mapping or discarding its asset.

Downgrade restores the previous shape (identity strings copied back from
`exchange_markets`, the old unique constraint and lookup index recreated) and
refuses (RuntimeError, before any DDL) when that would lose data: any `analyses`
row, any market carrying data beyond its identity (asset mapping, sizes, trading
status) or any market without candles.

Revision ID: 7c3e5a9d2b41
Revises: b39a531d0efa
Create Date: 2026-11-19 09:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7c3e5a9d2b41'
down_revision: Union[str, Sequence[str], None] = 'b39a531d0efa'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Frozen copies (must match backend/database/models/*.py at this revision).
MARKET_TYPES = ("SPOT", "PERP_LINEAR", "PERP_INVERSE", "FUTURE")
INTERVALS = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "1w")
_MARKET_TYPES_SQL = ", ".join(f"'{m}'" for m in MARKET_TYPES)
_INTERVALS_SQL = ", ".join(f"'{i}'" for i in INTERVALS)
_NUMERIC_VALUE_COLUMNS = ("open", "high", "low", "close", "base_volume", "quote_volume")
_NON_FINITE_SQL = "'NaN'::numeric, 'Infinity'::numeric, '-Infinity'::numeric"

EXCHANGE_MARKET_CHECKS: dict[str, str] = {
    "ck_exchange_markets_market_type": f"market_type IN ({_MARKET_TYPES_SQL})",
    "ck_exchange_markets_exchange_format": "exchange <> '' AND exchange = btrim(exchange)",
    "ck_exchange_markets_native_symbol_format":
        "native_symbol <> '' AND native_symbol = btrim(native_symbol)",
    "ck_exchange_markets_tick_size": "tick_size IS NULL OR tick_size > 0",
    "ck_exchange_markets_step_size": "step_size IS NULL OR step_size > 0",
    "ck_exchange_markets_contract_size": "contract_size IS NULL OR contract_size > 0",
    "ck_exchange_markets_distinct_assets":
        "base_asset_id IS NULL OR quote_asset_id IS NULL OR base_asset_id <> quote_asset_id",
}
MARKET_CANDLE_CHECKS: dict[str, str] = {
    "ck_market_candles_interval": f'"interval" IN ({_INTERVALS_SQL})',
    "ck_market_candles_close_after_open": "close_time > open_time",
    "ck_market_candles_finite": " AND ".join(
        f"{column} NOT IN ({_NON_FINITE_SQL})" for column in _NUMERIC_VALUE_COLUMNS),
    "ck_market_candles_prices":
        "low > 0 AND high >= open AND high >= close AND low <= open AND low <= close",
    "ck_market_candles_volumes": "base_volume >= 0 AND quote_volume >= 0",
    "ck_market_candles_trade_count": "trade_count IS NULL OR trade_count >= 0",
}
ANALYSIS_CHECKS: dict[str, str] = {
    "ck_analyses_interval": f'"interval" IN ({_INTERVALS_SQL})',
    "ck_analyses_timestamps":
        "started_at IS NULL OR completed_at IS NULL OR started_at <= completed_at",
}

# How a candle identity maps to an exchange market; rows failing it are refused.
_MAPPABLE_IDENTITY = (
    f"market_type IN ({_MARKET_TYPES_SQL}) "
    "AND exchange <> '' AND exchange = btrim(exchange) "
    "AND symbol <> '' AND symbol = btrim(symbol)"
)
_DIAGNOSTIC_LIMIT = 20


# --- upgrade ----------------------------------------------------------------------

def upgrade() -> None:
    """Upgrade schema."""
    bind = op.get_bind()
    candle_count = _refuse_unsafe_upgrade(bind)

    _create_exchange_markets()
    _rekey_market_candles(bind, candle_count)
    _rekey_analyses()


def _refuse_unsafe_upgrade(bind) -> int:
    """All read-only checks, before any DDL. Returns the market_candles row count."""
    problems: list[str] = []

    unmappable = bind.execute(sa.text(
        "SELECT exchange, market_type, symbol, count(*) AS candles FROM market_candles "
        f"WHERE NOT ({_MAPPABLE_IDENTITY}) GROUP BY 1, 2, 3 ORDER BY 1, 2, 3 "
        f"LIMIT {_DIAGNOSTIC_LIMIT + 1}"
    )).all()
    if unmappable:
        shown = ", ".join(f"({r[0]!r}, {r[1]!r}, {r[2]!r}): {r[3]} candle(s)"
                          for r in unmappable[:_DIAGNOSTIC_LIMIT])
        more = " and more" if len(unmappable) > _DIAGNOSTIC_LIMIT else ""
        problems.append(
            "market_candles identities that cannot be mapped to an exchange market "
            f"(market_type must be one of {', '.join(MARKET_TYPES)}; exchange and symbol "
            f"non-empty without surrounding spaces): {shown}{more}")

    violations = {}
    for name, condition in MARKET_CANDLE_CHECKS.items():
        count = bind.execute(sa.text(
            f"SELECT count(*) FROM market_candles WHERE NOT ({condition})")).scalar_one()
        if count:
            violations[name] = count
    if violations:
        problems.append(f"market_candles rows violating new constraints {violations}")

    analyses = bind.execute(sa.text(
        "SELECT count(*) AS total, count(DISTINCT (exchange, market_type, symbol)) AS markets, "
        "min(id) AS first_id, max(id) AS last_id FROM analyses")).mappings().one()
    if analyses["total"]:
        problems.append(
            f"analyses contains {analyses['total']} row(s) (ids {analyses['first_id']}.."
            f"{analyses['last_id']}, {analyses['markets']} distinct market identities). "
            "Their asset_id cannot be checked against an exchange market because no market "
            "has a mapped base asset yet (T4.6); migrating them would require inventing an "
            "asset mapping or discarding asset_id")

    if problems:
        raise RuntimeError(
            "Cannot upgrade to 7c3e5a9d2b41: " + "; ".join(problems) + ". Resolve these rows "
            "explicitly; the migration never guesses mappings, rewrites or deletes data.")
    return bind.execute(sa.text("SELECT count(*) FROM market_candles")).scalar_one()


def _create_exchange_markets() -> None:
    op.create_table(
        "exchange_markets",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("exchange", sa.String(length=30), nullable=False),
        sa.Column("market_type", sa.String(length=20), nullable=False),
        sa.Column("native_symbol", sa.String(length=50), nullable=False),
        sa.Column("base_asset_id", sa.Integer(), nullable=True),
        sa.Column("quote_asset_id", sa.Integer(), nullable=True),
        sa.Column("settle_asset_id", sa.Integer(), nullable=True),
        sa.Column("is_trading", sa.Boolean(), nullable=True),
        sa.Column("tick_size", sa.Numeric(precision=38, scale=18), nullable=True),
        sa.Column("step_size", sa.Numeric(precision=38, scale=18), nullable=True),
        sa.Column("contract_size", sa.Numeric(precision=38, scale=18), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
                  nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"),
                  nullable=False),
        sa.PrimaryKeyConstraint("id", name="exchange_markets_pkey"),
        sa.ForeignKeyConstraint(["base_asset_id"], ["assets.id"], ondelete="RESTRICT",
                                name="exchange_markets_base_asset_id_fkey"),
        sa.ForeignKeyConstraint(["quote_asset_id"], ["assets.id"], ondelete="RESTRICT",
                                name="exchange_markets_quote_asset_id_fkey"),
        sa.ForeignKeyConstraint(["settle_asset_id"], ["assets.id"], ondelete="RESTRICT",
                                name="exchange_markets_settle_asset_id_fkey"),
        sa.UniqueConstraint("exchange", "market_type", "native_symbol",
                            name="uq_exchange_markets_identity"),
        sa.UniqueConstraint("id", "base_asset_id", name="uq_exchange_markets_id_base_asset"),
        *(sa.CheckConstraint(condition, name=name)
          for name, condition in EXCHANGE_MARKET_CHECKS.items()),
    )
    for column in ("base_asset_id", "quote_asset_id", "settle_asset_id"):
        op.create_index(f"ix_exchange_markets_{column}", "exchange_markets", [column])


def _rekey_market_candles(bind, candle_count: int) -> None:
    # Backfill: one identity-only market per distinct candle identity (no assets inferred).
    bind.execute(sa.text(
        "INSERT INTO exchange_markets (exchange, market_type, native_symbol) "
        "SELECT DISTINCT exchange, market_type, symbol FROM market_candles ORDER BY 1, 2, 3"))

    op.add_column("market_candles", sa.Column("exchange_market_id", sa.Integer(),
                                              nullable=True))
    bind.execute(sa.text(
        "UPDATE market_candles AS c SET exchange_market_id = m.id FROM exchange_markets AS m "
        "WHERE m.exchange = c.exchange AND m.market_type = c.market_type "
        "AND m.native_symbol = c.symbol"))

    # Validate the new keys before anything old is removed.
    check = bind.execute(sa.text(
        "SELECT count(*) AS total, count(exchange_market_id) AS mapped, "
        "count(DISTINCT (exchange_market_id, \"interval\", open_time)) AS identities "
        "FROM market_candles")).mappings().one()
    if not (check["total"] == check["mapped"] == check["identities"] == candle_count):
        raise RuntimeError(
            f"Cannot upgrade to 7c3e5a9d2b41: re-keying market_candles is inconsistent "
            f"({candle_count} rows before, {dict(check)} after); the transaction is rolled "
            "back and nothing is changed.")

    op.alter_column("market_candles", "exchange_market_id", existing_type=sa.Integer(),
                    existing_nullable=True, nullable=False)
    op.create_foreign_key("market_candles_exchange_market_id_fkey", "market_candles",
                          "exchange_markets", ["exchange_market_id"], ["id"],
                          ondelete="RESTRICT")
    op.create_unique_constraint("uq_market_candles_identity", "market_candles",
                                ["exchange_market_id", "interval", "open_time"])
    for name, condition in MARKET_CANDLE_CHECKS.items():
        op.create_check_constraint(name, "market_candles", condition)

    # Only now remove the old identity (the new unique constraint covers every lookup).
    op.drop_index("ix_market_candle_lookup", table_name="market_candles")
    op.drop_constraint("uq_market_candle_identity", "market_candles", type_="unique")
    for column in ("exchange", "market_type", "symbol"):
        op.drop_column("market_candles", column)


def _rekey_analyses() -> None:
    # analyses is empty here (checked before any DDL), so NOT NULL needs no backfill.
    op.add_column("analyses", sa.Column("exchange_market_id", sa.Integer(), nullable=False))
    op.add_column("analyses", sa.Column("updated_at", sa.DateTime(timezone=True),
                                        server_default=sa.text("now()"), nullable=False))
    op.alter_column("analyses", "timeframe", new_column_name="interval",
                    existing_type=sa.String(length=10), existing_nullable=False)
    op.alter_column("analyses", "asset_id", existing_type=sa.Integer(),
                    existing_nullable=False, nullable=True)
    op.create_foreign_key("analyses_exchange_market_id_fkey", "analyses", "exchange_markets",
                          ["exchange_market_id"], ["id"], ondelete="RESTRICT")
    op.create_foreign_key("fk_analyses_market_base_asset", "analyses", "exchange_markets",
                          ["exchange_market_id", "asset_id"], ["id", "base_asset_id"],
                          ondelete="RESTRICT")
    op.create_index("ix_analyses_exchange_market_asset", "analyses",
                    ["exchange_market_id", "asset_id"])
    for name, condition in ANALYSIS_CHECKS.items():
        op.create_check_constraint(name, "analyses", condition)
    for column in ("exchange", "market_type", "symbol"):
        op.drop_column("analyses", column)


# --- downgrade --------------------------------------------------------------------

def downgrade() -> None:
    """Downgrade schema; refuses whenever it would lose data."""
    bind = op.get_bind()
    candle_count = _refuse_unsafe_downgrade(bind)

    _restore_analyses()
    _restore_market_candles(bind, candle_count)
    op.drop_table("exchange_markets")  # its indexes and constraints go with it


def _refuse_unsafe_downgrade(bind) -> int:
    """All read-only checks, before any DDL. Returns the market_candles row count."""
    problems: list[str] = []
    analyses = bind.execute(sa.text("SELECT count(*) FROM analyses")).scalar_one()
    if analyses:
        problems.append(
            f"analyses contains {analyses} row(s) whose market link, updated_at and nullable "
            "asset_id cannot be represented before this revision")

    markets = bind.execute(sa.text(
        "SELECT count(*) FILTER (WHERE base_asset_id IS NOT NULL OR quote_asset_id IS NOT NULL "
        "OR settle_asset_id IS NOT NULL OR is_trading IS NOT NULL OR tick_size IS NOT NULL "
        "OR step_size IS NOT NULL OR contract_size IS NOT NULL) AS with_metadata, "
        "count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM market_candles AS c "
        "WHERE c.exchange_market_id = m.id)) AS without_candles "
        "FROM exchange_markets AS m")).mappings().one()
    if markets["with_metadata"]:
        problems.append(
            f"{markets['with_metadata']} exchange_markets row(s) carry asset mappings, sizes or "
            "trading status that the previous schema cannot store")
    if markets["without_candles"]:
        problems.append(
            f"{markets['without_candles']} exchange_markets row(s) have no candles and would "
            "be lost")

    if problems:
        raise RuntimeError(
            "Cannot downgrade 7c3e5a9d2b41: " + "; ".join(problems) + ". The migration never "
            "deletes or rewrites data; resolve these rows explicitly before downgrading.")
    return bind.execute(sa.text("SELECT count(*) FROM market_candles")).scalar_one()


def _restore_analyses() -> None:
    # analyses is empty here (checked before any DDL).
    op.add_column("analyses", sa.Column("exchange", sa.String(length=30), nullable=False))
    op.add_column("analyses", sa.Column("market_type", sa.String(length=20), nullable=False))
    op.add_column("analyses", sa.Column("symbol", sa.String(length=50), nullable=False))
    for name in reversed(list(ANALYSIS_CHECKS)):
        op.drop_constraint(name, "analyses", type_="check")
    op.drop_index("ix_analyses_exchange_market_asset", table_name="analyses")
    op.drop_constraint("fk_analyses_market_base_asset", "analyses", type_="foreignkey")
    op.drop_constraint("analyses_exchange_market_id_fkey", "analyses", type_="foreignkey")
    op.alter_column("analyses", "asset_id", existing_type=sa.Integer(),
                    existing_nullable=True, nullable=False)
    op.alter_column("analyses", "interval", new_column_name="timeframe",
                    existing_type=sa.String(length=10), existing_nullable=False)
    op.drop_column("analyses", "updated_at")
    op.drop_column("analyses", "exchange_market_id")


def _restore_market_candles(bind, candle_count: int) -> None:
    op.add_column("market_candles", sa.Column("exchange", sa.String(length=30), nullable=True))
    op.add_column("market_candles", sa.Column("market_type", sa.String(length=20),
                                              nullable=True))
    op.add_column("market_candles", sa.Column("symbol", sa.String(length=50), nullable=True))
    bind.execute(sa.text(
        "UPDATE market_candles AS c SET exchange = m.exchange, market_type = m.market_type, "
        "symbol = m.native_symbol FROM exchange_markets AS m WHERE m.id = c.exchange_market_id"))
    restored = bind.execute(sa.text(
        "SELECT count(*) FROM market_candles WHERE exchange IS NOT NULL "
        "AND market_type IS NOT NULL AND symbol IS NOT NULL")).scalar_one()
    if restored != candle_count:
        raise RuntimeError(
            f"Cannot downgrade 7c3e5a9d2b41: restored the identity of {restored} of "
            f"{candle_count} market_candles rows; the transaction is rolled back.")
    for column in ("exchange", "market_type", "symbol"):
        op.alter_column("market_candles", column, existing_nullable=True, nullable=False)

    op.create_unique_constraint("uq_market_candle_identity", "market_candles",
                                ["exchange", "market_type", "symbol", "interval", "open_time"])
    op.create_index("ix_market_candle_lookup", "market_candles",
                    ["symbol", "market_type", "interval", "open_time"])
    for name in reversed(list(MARKET_CANDLE_CHECKS)):
        op.drop_constraint(name, "market_candles", type_="check")
    op.drop_constraint("uq_market_candles_identity", "market_candles", type_="unique")
    op.drop_constraint("market_candles_exchange_market_id_fkey", "market_candles",
                       type_="foreignkey")
    op.drop_column("market_candles", "exchange_market_id")
