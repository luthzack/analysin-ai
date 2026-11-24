"""PostgresCandleStore / PostgresCandleReader logic that needs no database, plus
the trade_count migration's downgrade guard (run against a fake Alembic `op`).

Database behaviour is covered by tests/integration/test_postgres_candle_store.py.
"""

import importlib.util
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from backend.core.errors import ValidationError
from backend.database import candle_store as candle_store_module
from backend.database.candle_store import (
    PostgresCandleReader,
    PostgresCandleStore,
    SessionOwnershipError,
    candle_to_row,
    fits_numeric,
    row_to_candle,
)
from backend.database.repositories.candle_repository import REQUIRED_COLUMNS
from backend.exchanges.base import MarketType
from backend.ingestion.sync import MarketRef
from backend.market.candles import Candle

T0 = datetime(2026, 1, 1, tzinfo=UTC)
H = timedelta(hours=1)
MARKET = MarketRef("BYBIT", MarketType.SPOT, "BTCUSDT")


def candle(hour=0, **kw):
    t = T0 + hour * H
    c = Candle(t, t + H - timedelta(milliseconds=1), Decimal("100"), Decimal("110"),
               Decimal("95"), Decimal("105"), Decimal("1.5"), Decimal("150"), None, True)
    return replace(c, **kw)


def no_io():
    raise AssertionError("a database session was opened")


# --- exact NUMERIC representability -------------------------------------------

@pytest.mark.parametrize("value, precision, scale, fits", [
    ("105", 30, 12, True),
    ("105.000000000000", 30, 12, True),           # trailing zeros need no scale
    ("0.000000000001", 30, 12, True),             # smallest positive at scale 12
    ("0.0000000000001", 30, 12, False),           # 13 fractional digits: would round to 0
    ("0.00000000000010", 30, 12, False),          # = 1E-13
    ("999999999999999999.999999999999", 30, 12, True),  # max NUMERIC(30,12)
    ("1000000000000000000", 30, 12, False),       # 19 integer digits: overflow
    ("1E+17", 30, 12, True),
    ("1E+18", 30, 12, False),
    ("0", 30, 12, True),
    ("-0", 30, 12, True),
    ("0E-30", 30, 12, True),
    ("99999999999999999999.999999999999999999", 38, 18, True),  # max NUMERIC(38,18)
    ("100000000000000000000", 38, 18, False),
    ("1.0000000000000000001", 38, 18, False),     # 19 fractional digits
    ("NaN", 30, 12, False),
    ("Infinity", 30, 12, False),
])
def test_fits_numeric_boundaries(value, precision, scale, fits):
    assert fits_numeric(Decimal(value), precision, scale) is fits


# --- validation happens before any database I/O --------------------------------

@pytest.mark.parametrize("market, interval", [
    (MarketRef("BYBIT", MarketType.SPOT, "BTCUSDT"), "1M"),            # unsupported interval
    (MarketRef("", MarketType.SPOT, "BTCUSDT"), "1h"),                  # empty exchange
    (MarketRef(" BYBIT", MarketType.SPOT, "BTCUSDT"), "1h"),            # whitespace
    (MarketRef("X" * 31, MarketType.SPOT, "BTCUSDT"), "1h"),            # exchange too long
    (MarketRef("BYBIT", MarketType.SPOT, "S" * 51), "1h"),              # symbol too long
    (MarketRef("BYBIT", MarketType.SPOT, ""), "1h"),                    # empty symbol
    (MarketRef("BYBIT", "OPTION", "BTCUSDT"), "1h"),                    # unknown market type
    (MarketRef("BYBIT", MarketType.SPOT, 42), "1h"),                    # non-string symbol
])
def test_malformed_identity_rejected_before_io(market, interval):
    store, reader = PostgresCandleStore(no_io), PostgresCandleReader(no_io)
    for call in (lambda: store.upsert(market, interval, [candle()]),
                 lambda: store.latest_open_time(market, interval),
                 lambda: store.open_times_between(market, interval, T0, T0 + H),
                 lambda: reader.recent_candles(market, interval, 10)):
        with pytest.raises(ValidationError):
            call()


def test_non_marketref_rejected():
    with pytest.raises(ValidationError):
        PostgresCandleStore(no_io).upsert(("BYBIT", "SPOT", "BTCUSDT"), "1h", [candle()])


@pytest.mark.parametrize("bad", [
    {"open_time": T0 + timedelta(minutes=30)},                 # unaligned (validate_candle)
    {"base_volume": Decimal("NaN")},                           # validate_candle
    {"trade_count": -1},                                       # validate_candle
    {"trade_count": True},                                     # validate_candle
    {"trade_count": 2**63},                                    # exceeds BIGINT
    {"low": Decimal("0.0000000000001"), "open": Decimal("1"), "close": Decimal("1"),
     "high": Decimal("1")},                                    # would round to 0
    {"high": Decimal("1000000000000000000")},                  # price overflow
    {"quote_volume": Decimal("1.0000000000000000001")},        # 19 fractional digits
    {"base_volume": Decimal("100000000000000000000")},         # volume overflow
])
def test_unstorable_candle_rejects_whole_batch_before_io(bad):
    batch = [candle(0), candle(1), candle(2, **bad)]  # only the last one is bad
    with pytest.raises(ValidationError):
        PostgresCandleStore(no_io).upsert(MARKET, "1h", batch)


def test_candle_of_other_interval_rejected():
    with pytest.raises(ValidationError):
        PostgresCandleStore(no_io).upsert(MARKET, "1m", [candle()])  # 1h candle


def test_empty_batch_opens_no_session():
    assert PostgresCandleStore(no_io).upsert(MARKET, "1h", []) == 0


def test_naive_bounds_rejected_before_io():
    with pytest.raises(ValidationError):
        PostgresCandleStore(no_io).open_times_between(MARKET, "1h", datetime(2026, 1, 1), T0)
    with pytest.raises(ValidationError):
        PostgresCandleReader(no_io).recent_candles(MARKET, "1h", 5, until=datetime(2026, 1, 1))


@pytest.mark.parametrize("limit", [0, -1, True, False, 2.5, "10", None])
def test_reader_limit_validated_before_io(limit):
    with pytest.raises(ValidationError, match="limit"):
        PostgresCandleReader(no_io).recent_candles(MARKET, "1h", limit)


@pytest.mark.parametrize("interval", [["1h"], 60, None, b"1h"])
def test_non_string_interval_rejected_before_io(interval):
    store, reader = PostgresCandleStore(no_io), PostgresCandleReader(no_io)
    for call in (lambda: store.upsert(MARKET, interval, [candle()]),
                 lambda: store.latest_open_time(MARKET, interval),
                 lambda: store.open_times_between(MARKET, interval, T0, T0 + H),
                 lambda: reader.recent_candles(MARKET, interval, 10)):
        with pytest.raises(ValidationError, match="interval must be a string"):
            call()


@pytest.mark.parametrize("item", [
    {"open_time": T0},                         # a dict shaped like a candle row
    (T0, T0 + H),                              # a tuple
    None,
    "candle",
])
def test_non_candle_input_rejected_before_io(item):
    with pytest.raises(ValidationError, match="expected a Candle"):
        PostgresCandleStore(no_io).upsert(MARKET, "1h", [candle(0), item])


@pytest.mark.parametrize("market", [
    MarketRef("BY\x00BIT", MarketType.SPOT, "BTCUSDT"),
    MarketRef("BYBIT", MarketType.SPOT, "BTC\x00USDT"),
])
def test_nul_byte_in_identity_rejected_before_io(market):
    with pytest.raises(ValidationError, match="NUL"):
        PostgresCandleStore(no_io).upsert(market, "1h", [candle()])
    with pytest.raises(ValidationError, match="NUL"):
        PostgresCandleReader(no_io).recent_candles(market, "1h", 5)


# --- session ownership guard ----------------------------------------------------

class FakeSession:
    """Session double recording commit/rollback/close; `state` makes it look in use."""

    def __init__(self, in_transaction=False, new=(), dirty=(), deleted=()):
        self._in_transaction = in_transaction
        self.new, self.dirty, self.deleted = set(new), set(dirty), set(deleted)
        self.calls: list[str] = []

    def in_transaction(self):
        return self._in_transaction

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def commit(self):
        self.calls.append("commit")

    def rollback(self):
        self.calls.append("rollback")

    def close(self):
        self.calls.append("close")


IN_USE = [
    {"in_transaction": True},
    {"new": {"pending-object"}},
    {"dirty": {"modified-object"}},
    {"deleted": {"deleted-object"}},
]


@pytest.mark.parametrize("state", IN_USE)
def test_session_in_use_is_refused_untouched(state, monkeypatch):
    def must_not_run(*_a, **_k):
        raise AssertionError("SQL was issued for a refused session")

    for name in ("upsert_candles", "get_latest_open_time", "get_open_times_between",
                 "get_recent_candle_rows", "ensure_exchange_market_id"):
        monkeypatch.setattr(candle_store_module, name, must_not_run)
    store_calls = (lambda s: s.upsert(MARKET, "1h", [candle()]),
                   lambda s: s.latest_open_time(MARKET, "1h"),
                   lambda s: s.open_times_between(MARKET, "1h", T0, T0 + H))
    for call in store_calls:
        session = FakeSession(**state)
        with pytest.raises(SessionOwnershipError):
            call(PostgresCandleStore(lambda s=session: s))
        assert session.calls == []  # not committed, not rolled back, not closed
    session = FakeSession(**state)
    with pytest.raises(SessionOwnershipError):
        PostgresCandleReader(lambda: session).recent_candles(MARKET, "1h", 5)
    assert session.calls == []


def test_fresh_session_is_committed_then_closed(monkeypatch):
    resolved = []
    monkeypatch.setattr(candle_store_module, "ensure_exchange_market_id",
                        lambda session, **key: resolved.append(key) or 7)
    written = []
    monkeypatch.setattr(candle_store_module, "upsert_candles",
                        lambda session, rows: written.extend(rows) or len(rows))
    session = FakeSession()
    assert PostgresCandleStore(lambda: session).upsert(MARKET, "1h", [candle()]) == 1
    assert session.calls == ["commit", "close"]
    # MarketRef -> exchange_markets identity, resolved inside the store's own session.
    assert resolved == [{"exchange": "BYBIT", "market_type": "SPOT", "native_symbol": "BTCUSDT"}]
    assert [(r["exchange_market_id"], r["interval"]) for r in written] == [(7, "1h")]


def test_empty_upsert_resolves_no_market_and_opens_no_session(monkeypatch):
    def must_not_run(*_a, **_k):
        raise AssertionError("market resolved for an empty batch")

    monkeypatch.setattr(candle_store_module, "ensure_exchange_market_id", must_not_run)
    assert PostgresCandleStore(no_io).upsert(MARKET, "1h", []) == 0


def test_invalid_batch_resolves_no_market(monkeypatch):
    def must_not_run(*_a, **_k):
        raise AssertionError("market resolved before validation")

    monkeypatch.setattr(candle_store_module, "ensure_exchange_market_id", must_not_run)
    with pytest.raises(ValidationError):
        PostgresCandleStore(no_io).upsert(MARKET, "1h", [candle(), candle(low=Decimal("0"))])


def test_failure_in_fresh_session_rolls_back_then_closes(monkeypatch):
    def boom(session, rows):
        raise ConnectionError("db down")

    monkeypatch.setattr(candle_store_module, "ensure_exchange_market_id",
                        lambda session, **key: 7)
    monkeypatch.setattr(candle_store_module, "upsert_candles", boom)
    session = FakeSession()
    with pytest.raises(ConnectionError):
        PostgresCandleStore(lambda: session).upsert(MARKET, "1h", [candle()])
    assert session.calls == ["rollback", "close"]


# --- row mapping --------------------------------------------------------------

def test_candle_row_round_trip_and_utc_normalisation():
    bangkok = timezone(timedelta(hours=7))
    c = candle(trade_count=7)
    local = replace(c, open_time=c.open_time.astimezone(bangkok),
                    close_time=c.close_time.astimezone(bangkok))
    row = candle_to_row(7, "1h", local)
    assert set(row) == set(REQUIRED_COLUMNS)
    assert (row["exchange_market_id"], row["interval"]) == (7, "1h")
    assert row["open_time"].utcoffset() == timedelta(0) and row["open_time"] == c.open_time
    assert isinstance(row["open"], Decimal) and row["trade_count"] == 7
    assert row_to_candle(row) == c


# --- migration d9b9a0043a96: downgrade refuses NULL trade counts ---------------

MIGRATION = Path(__file__).resolve().parents[1] / (
    "migrations/versions/d9b9a0043a96_make_market_candles_trade_count_nullable.py")


class FakeOp:
    """Records Alembic operations; the bind answers the NULL-count query."""

    def __init__(self, null_rows):
        self.null_rows = null_rows
        self.sql: list[str] = []
        self.altered: list[tuple] = []

    def get_bind(self):
        op = self

        class Bind:
            def execute(self, statement):
                op.sql.append(str(statement))
                return type("Result", (), {"scalar_one": lambda _self: op.null_rows})()

        return Bind()

    def alter_column(self, table, column, **kw):
        self.altered.append((table, column, kw))


@pytest.fixture
def migration(monkeypatch):
    spec = importlib.util.spec_from_file_location("trade_count_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_revision_metadata(migration):
    assert migration.revision == "d9b9a0043a96"
    assert migration.down_revision == "c10f029cf102"


def test_upgrade_makes_trade_count_nullable(migration, monkeypatch):
    op = FakeOp(null_rows=0)
    monkeypatch.setattr(migration, "op", op)
    migration.upgrade()
    assert op.altered == [("market_candles", "trade_count",
                           {"existing_type": op.altered[0][2]["existing_type"],
                            "existing_nullable": False, "nullable": True})]


def test_downgrade_refuses_when_null_rows_exist_and_changes_nothing(migration, monkeypatch):
    op = FakeOp(null_rows=3)
    monkeypatch.setattr(migration, "op", op)
    with pytest.raises(RuntimeError, match="3 market_candles row"):
        migration.downgrade()
    assert op.altered == []  # no ALTER issued
    assert len(op.sql) == 1 and op.sql[0].lstrip().upper().startswith("SELECT")  # read only


def test_downgrade_restores_not_null_when_no_nulls(migration, monkeypatch):
    op = FakeOp(null_rows=0)
    monkeypatch.setattr(migration, "op", op)
    migration.downgrade()
    [(table, column, kw)] = op.altered
    assert (table, column, kw["nullable"], kw["existing_nullable"]) == (
        "market_candles", "trade_count", False, True)
    assert all("UPDATE" not in s.upper() and "DELETE" not in s.upper() for s in op.sql)
