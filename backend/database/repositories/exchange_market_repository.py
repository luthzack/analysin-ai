"""exchange_markets lookups by identity (T3.1). Flush-only (TD-17).

Callers pass already-validated identity strings; mapping a `MarketRef` to them is
the job of `backend.database.candle_store` (TD-51).
"""

from sqlalchemy import ScalarSelect, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend.database.models.exchange_market import ExchangeMarket


def _identity_filter(exchange: str, market_type: str, native_symbol: str):
    return (
        ExchangeMarket.exchange == exchange,
        ExchangeMarket.market_type == market_type,
        ExchangeMarket.native_symbol == native_symbol,
    )


def exchange_market_id_subquery(
    exchange: str, market_type: str, native_symbol: str
) -> ScalarSelect[int]:
    """Scalar subquery yielding the market's id, or NULL when no such market exists.

    Lets a read resolve the market in the same statement (one snapshot, no
    separate round trip); a NULL id matches no candle.
    """
    return (
        select(ExchangeMarket.id)
        .where(*_identity_filter(exchange, market_type, native_symbol))
        .scalar_subquery()
    )


def get_exchange_market_id(
    db: Session, exchange: str, market_type: str, native_symbol: str
) -> int | None:
    return db.scalar(
        select(ExchangeMarket.id).where(*_identity_filter(exchange, market_type, native_symbol))
    )


def ensure_exchange_market_id(
    db: Session, exchange: str, market_type: str, native_symbol: str
) -> int:
    """Id of the market with this identity, inserting an identity-only row if absent.

    The inserted row carries no asset mapping, sizes or trading status (all NULL:
    unknown until instrument sync, T4.6); nothing is inferred from the symbol.
    Concurrent callers are safe under READ COMMITTED: `ON CONFLICT DO NOTHING`
    waits for a concurrent insert of the same identity, and the following SELECT
    (a new statement) then sees the committed row.
    """
    existing = get_exchange_market_id(db, exchange, market_type, native_symbol)
    if existing is not None:
        return existing
    inserted = db.scalar(
        insert(ExchangeMarket)
        .values(exchange=exchange, market_type=market_type, native_symbol=native_symbol)
        .on_conflict_do_nothing(constraint="uq_exchange_markets_identity")
        .returning(ExchangeMarket.id)
    )
    if inserted is not None:
        return inserted
    resolved = get_exchange_market_id(db, exchange, market_type, native_symbol)
    if resolved is None:  # pragma: no cover - see below; not expected in practice
        # A conflict means a row with this identity existed when the INSERT ran (a
        # concurrent insert that later rolled back is no conflict: the INSERT then
        # succeeds). Under READ COMMITTED this SELECT is a new snapshot and sees that
        # row; it can miss it only if the row was deleted in between, or under
        # REPEATABLE READ/SERIALIZABLE, where PostgreSQL normally raises a
        # serialization failure first. Fail loudly instead of returning a wrong id.
        raise RuntimeError(
            f"exchange market {exchange}/{market_type}/{native_symbol} conflicted on insert "
            "but is not visible; retry the operation"
        )
    return resolved
