"""upsert_candles logic that can be verified without a database.

Execution against PostgreSQL is covered by tests/integration/test_candle_repository.py.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.dialects import postgresql

from backend.database.repositories.candle_repository import (
    UPSERT_CHUNK_ROWS,
    build_upsert_statement,
    dedupe_candle_rows,
    upsert_candles,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def row(minute, close="105", closed=True, **kw):
    t = T0 + timedelta(minutes=minute)
    base = dict(exchange="BINANCE", market_type="SPOT", symbol="TESTUSDT", interval="1m",
                open_time=t, close_time=t + timedelta(seconds=59), open=Decimal("100"),
                high=Decimal("110"), low=Decimal("95"), close=Decimal(close),
                base_volume=Decimal("1"), quote_volume=Decimal("100"), trade_count=1,
                is_closed=closed)
    base.update(kw)
    return base


class FakeSession:
    def __init__(self, rowcount_per_call=None):
        self.statements = []
        self.commits = self.rollbacks = 0
        self.rowcount_per_call = rowcount_per_call

    def execute(self, statement):
        self.statements.append(statement)
        rows = len(statement.compile(dialect=postgresql.dialect()).params) // 14
        return type("R", (), {"rowcount": self.rowcount_per_call or rows})()

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def test_dedupe_later_wins_closed_beats_open():
    rows = dedupe_candle_rows([row(0, "101"), row(0, "102"), row(1, "105"),
                               row(1, "999", closed=False)])
    by_minute = {r["open_time"]: r for r in rows}
    assert by_minute[T0]["close"] == Decimal("102")
    assert by_minute[T0 + timedelta(minutes=1)]["close"] == Decimal("105")


def test_dedupe_keeps_distinct_identities():
    rows = dedupe_candle_rows([row(0), row(0, exchange="BYBIT"), row(0, market_type="PERP_LINEAR")])
    assert len(rows) == 3


def test_missing_columns_rejected():
    bad = row(0)
    del bad["close_time"]
    with pytest.raises(ValueError, match="close_time"):
        dedupe_candle_rows([bad])


def test_large_batch_is_chunked_without_committing():
    session = FakeSession()
    n = UPSERT_CHUNK_ROWS * 2 + 500
    affected = upsert_candles(session, [row(i) for i in range(n)])
    assert len(session.statements) == 3
    assert affected == n  # sum of per-statement rowcounts
    assert session.commits == 0 and session.rollbacks == 0  # caller owns the transaction
    params = len(session.statements[0].compile(dialect=postgresql.dialect()).params)
    assert params < 65_535


def test_rowcount_comes_from_database_not_batch_size():
    session = FakeSession(rowcount_per_call=7)
    assert upsert_candles(session, [row(i) for i in range(20)]) == 7


def test_empty_batch_touches_nothing():
    session = FakeSession()
    assert upsert_candles(session, []) == 0
    assert session.statements == [] and session.commits == 0


def test_failure_propagates_to_caller_without_rollback():
    class Boom(FakeSession):
        def execute(self, statement):
            raise RuntimeError("db down")

    session = Boom()
    with pytest.raises(RuntimeError):
        upsert_candles(session, [row(0)])
    assert session.rollbacks == 0 and session.commits == 0


def test_statement_guards_closed_candles_and_skips_noops():
    sql = str(build_upsert_statement([row(0)]).compile(dialect=postgresql.dialect()))
    normalized = " ".join(sql.split())
    assert "ON CONFLICT ON CONSTRAINT uq_market_candle_identity DO UPDATE" in normalized
    where = normalized.split(" WHERE ", 1)[1]
    assert "NOT (market_candles.is_closed IS true AND excluded.is_closed IS false)" in where
    assert "IS DISTINCT FROM" in where
    assert "retrieved_at = now()" in normalized
