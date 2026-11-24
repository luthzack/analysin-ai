"""Migration 7c3e5a9d2b41 (T3.1-T3.3) against a fake Alembic `op`: refusal paths,
ordering of the re-key, and the frozen constants. The real DDL is exercised on
`analysin_test` by the session migration and the on-demand round trip
(tests/integration/test_migration_roundtrip.py)."""

import importlib.util
from pathlib import Path

import pytest

from backend.database.models.analysis import ANALYSIS_CHECKS
from backend.database.models.exchange_market import EXCHANGE_MARKET_CHECKS
from backend.database.models.market_candle import MARKET_CANDLE_CHECKS
from backend.exchanges.base import MarketType
from backend.market.intervals import INTERVALS

MIGRATION = Path(__file__).resolve().parents[1] / (
    "migrations/versions/7c3e5a9d2b41_exchange_markets_rekey_candles_analyses.py")


class Result:
    def __init__(self, value):
        self.value = value

    def all(self):
        return self.value

    def scalar_one(self):
        return self.value

    def mappings(self):
        return self

    def one(self):
        return self.value


class FakeOp:
    """Records every Alembic operation and SQL statement, in order. `answers` maps a
    SQL fragment to the value its query returns; the first matching fragment wins."""

    def __init__(self, answers):
        self.answers = answers
        self.log: list[tuple] = []

    def get_bind(self):
        fake = self

        class Bind:
            def execute(self, statement):
                sql = " ".join(str(statement).split())
                fake.log.append(("sql", sql))
                for fragment, value in fake.answers:
                    if fragment in sql:
                        return Result(value)
                return Result(None)  # writes (INSERT/UPDATE) return nothing useful

        return Bind()

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.log.append((name, args, kwargs))
        return record

    def ddl(self):
        return [entry for entry in self.log if entry[0] != "sql"]

    def sql(self):
        return [entry[1] for entry in self.log if entry[0] == "sql"]


def clean_upgrade_answers(candles=328, mapped=None, identities=None):
    mapped = candles if mapped is None else mapped
    identities = candles if identities is None else identities
    return [
        ("WHERE NOT (market_type IN", []),                  # no unmappable identity
        ("FROM market_candles WHERE NOT (", 0),             # no CHECK violation
        ("FROM analyses", {"total": 0, "markets": 0, "first_id": None, "last_id": None}),
        ("count(exchange_market_id) AS mapped",
         {"total": candles, "mapped": mapped, "identities": identities}),
        ("SELECT count(*) FROM market_candles", candles),
    ]


@pytest.fixture
def migration():
    spec = importlib.util.spec_from_file_location("phase3_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def install(migration, monkeypatch, answers):
    op = FakeOp(answers)
    monkeypatch.setattr(migration, "op", op)
    return op


def test_revision_metadata(migration):
    assert (migration.revision, migration.down_revision) == ("7c3e5a9d2b41", "b39a531d0efa")


def test_frozen_constants_match_the_models(migration):
    assert migration.MARKET_TYPES == tuple(m.value for m in MarketType)
    assert migration.INTERVALS == tuple(INTERVALS)
    assert migration.EXCHANGE_MARKET_CHECKS == EXCHANGE_MARKET_CHECKS
    assert migration.MARKET_CANDLE_CHECKS == MARKET_CANDLE_CHECKS
    assert migration.ANALYSIS_CHECKS == ANALYSIS_CHECKS


# --- upgrade refusals: read-only, before any DDL -----------------------------------------

def test_upgrade_refuses_unmappable_candle_identities(migration, monkeypatch):
    answers = [("WHERE NOT (market_type IN",
                [("BINANCE", "OPTION", "BTCUSDT", 12), (" OKX", "SPOT", "BTC-USDT", 3)]),
               *clean_upgrade_answers()]
    op = install(migration, monkeypatch, answers)
    with pytest.raises(RuntimeError) as error:
        migration.upgrade()
    message = str(error.value)
    assert "cannot be mapped to an exchange market" in message
    assert "('BINANCE', 'OPTION', 'BTCUSDT'): 12 candle(s)" in message
    assert "(' OKX', 'SPOT', 'BTC-USDT'): 3 candle(s)" in message
    assert op.ddl() == []
    assert all(s.startswith("SELECT") for s in op.sql())


def test_upgrade_diagnostics_are_bounded(migration, monkeypatch):
    many = [("EX", "OPTION", f"S{i}", 1) for i in range(migration._DIAGNOSTIC_LIMIT + 1)]
    op = install(migration, monkeypatch,
                 [("WHERE NOT (market_type IN", many), *clean_upgrade_answers()])
    with pytest.raises(RuntimeError, match="and more") as error:
        migration.upgrade()
    assert f"S{migration._DIAGNOSTIC_LIMIT}'" not in str(error.value)
    assert op.ddl() == []


def test_upgrade_refuses_candles_violating_new_checks(migration, monkeypatch):
    answers = [("WHERE NOT (low > 0", 4), *clean_upgrade_answers()]
    op = install(migration, monkeypatch, answers)
    with pytest.raises(RuntimeError, match=r"violating new constraints \{'ck_market_candles_prices"
                                           r"': 4\}"):
        migration.upgrade()
    assert op.ddl() == []


def test_upgrade_refuses_non_finite_candle_values(migration, monkeypatch):
    answers = [("WHERE NOT (open NOT IN ('NaN'::numeric", 2), *clean_upgrade_answers()]
    op = install(migration, monkeypatch, answers)
    with pytest.raises(RuntimeError, match=r"\{'ck_market_candles_finite': 2\}"):
        migration.upgrade()
    assert op.ddl() == []


def test_finite_check_covers_every_price_and_volume_column(migration):
    condition = migration.MARKET_CANDLE_CHECKS["ck_market_candles_finite"]
    for column in ("open", "high", "low", "close", "base_volume", "quote_volume"):
        assert (f"{column} NOT IN ('NaN'::numeric, 'Infinity'::numeric, '-Infinity'::numeric)"
                in condition)


def test_upgrade_refuses_existing_analyses(migration, monkeypatch):
    answers = [("FROM analyses",
                {"total": 2, "markets": 1, "first_id": 5, "last_id": 9}),
               *clean_upgrade_answers()]
    op = install(migration, monkeypatch, answers)
    with pytest.raises(RuntimeError) as error:
        migration.upgrade()
    message = str(error.value)
    assert "analyses contains 2 row(s) (ids 5..9, 1 distinct market identities)" in message
    assert "inventing an asset mapping" in message
    assert op.ddl() == []


def test_upgrade_reports_every_problem_at_once(migration, monkeypatch):
    answers = [("WHERE NOT (market_type IN", [("X", "OPTION", "Y", 1)]),
               ("WHERE NOT (trade_count IS NULL", 2),
               ("FROM analyses", {"total": 1, "markets": 1, "first_id": 1, "last_id": 1}),
               *clean_upgrade_answers()]
    install(migration, monkeypatch, answers)
    with pytest.raises(RuntimeError) as error:
        migration.upgrade()
    message = str(error.value)
    assert "cannot be mapped" in message and "ck_market_candles_trade_count" in message
    assert "analyses contains 1 row(s)" in message


# --- upgrade: order of the re-key --------------------------------------------------------

def _index(log, predicate):
    return next(i for i, entry in enumerate(log) if predicate(entry))


def test_upgrade_backfills_and_validates_before_removing_the_old_identity(migration,
                                                                          monkeypatch):
    op = install(migration, monkeypatch, clean_upgrade_answers())
    migration.upgrade()
    log = op.log
    created = _index(log, lambda e: e[0] == "create_table" and e[1][0] == "exchange_markets")
    backfill = _index(log, lambda e: e[0] == "sql" and e[1].startswith(
        "INSERT INTO exchange_markets (exchange, market_type, native_symbol) SELECT DISTINCT"))
    rekey = _index(log, lambda e: e[0] == "sql" and e[1].startswith(
        "UPDATE market_candles AS c SET exchange_market_id = m.id"))
    validated = _index(log, lambda e: e[0] == "sql" and "AS mapped" in e[1])
    not_null = _index(log, lambda e: e[0] == "alter_column" and e[1][:2] == (
        "market_candles", "exchange_market_id"))
    new_unique = _index(log, lambda e: e[0] == "create_unique_constraint"
                        and e[1][0] == "uq_market_candles_identity")
    old_unique = _index(log, lambda e: e[0] == "drop_constraint"
                        and e[1][0] == "uq_market_candle_identity")
    old_index = _index(log, lambda e: e[0] == "drop_index" and e[1][0] == "ix_market_candle_lookup")
    dropped = [i for i, e in enumerate(log)
               if e[0] == "drop_column" and e[1][0] == "market_candles"]
    assert created < backfill < rekey < validated < not_null < new_unique < old_index < old_unique
    assert len(dropped) == 3 and min(dropped) > old_unique
    # No candle row is deleted or inserted; only exchange_market_id is set.
    assert not any(s.startswith(("DELETE", "INSERT INTO market_candles", "TRUNCATE"))
                   for s in op.sql())
    assert [s for s in op.sql() if s.startswith("UPDATE")] == [log[rekey][1]]
    # The backfill inserts identity columns only: no asset ids or metadata inferred.
    assert "asset" not in log[backfill][1]


def test_upgrade_renames_timeframe_and_relaxes_asset_id(migration, monkeypatch):
    op = install(migration, monkeypatch, clean_upgrade_answers())
    migration.upgrade()
    alters = [(e[1], e[2]) for e in op.ddl() if e[0] == "alter_column" and e[1][0] == "analyses"]
    assert (("analyses", "timeframe"), {"new_column_name": "interval",
                                        "existing_type": alters[0][1]["existing_type"],
                                        "existing_nullable": False}) in alters
    asset = [kw for args, kw in alters if args[1] == "asset_id"]
    assert asset and asset[0]["nullable"] is True
    composite = [e for e in op.ddl() if e[0] == "create_foreign_key"
                 and e[1][0] == "fk_analyses_market_base_asset"]
    assert composite[0][1][1:] == ("analyses", "exchange_markets",
                                   ["exchange_market_id", "asset_id"], ["id", "base_asset_id"])


@pytest.mark.parametrize("mapped, identities", [(327, 328), (328, 327)])
def test_upgrade_aborts_if_rekey_is_inconsistent(migration, monkeypatch, mapped, identities):
    op = install(migration, monkeypatch,
                 clean_upgrade_answers(mapped=mapped, identities=identities))
    with pytest.raises(RuntimeError, match="re-keying market_candles is inconsistent"):
        migration.upgrade()
    names = [e[1][0] for e in op.ddl() if e[0] in ("drop_constraint", "drop_index")]
    assert "uq_market_candle_identity" not in names and "ix_market_candle_lookup" not in names
    assert not any(e[0] == "drop_column" for e in op.ddl())


# --- downgrade --------------------------------------------------------------------------

def clean_downgrade_answers(candles=328, restored=None):
    return [
        ("SELECT count(*) FROM analyses", 0),
        ("AS with_metadata", {"with_metadata": 0, "without_candles": 0}),
        ("WHERE exchange IS NOT NULL", candles if restored is None else restored),
        ("SELECT count(*) FROM market_candles", candles),
    ]


@pytest.mark.parametrize("answer, expected", [
    (("SELECT count(*) FROM analyses", 3), "analyses contains 3 row(s)"),
    (("AS with_metadata", {"with_metadata": 2, "without_candles": 0}),
     "2 exchange_markets row(s) carry asset mappings"),
    (("AS with_metadata", {"with_metadata": 0, "without_candles": 1}),
     "1 exchange_markets row(s) have no candles"),
])
def test_downgrade_refuses_when_data_would_be_lost(migration, monkeypatch, answer, expected):
    op = install(migration, monkeypatch, [answer, *clean_downgrade_answers()])
    with pytest.raises(RuntimeError, match="Cannot downgrade 7c3e5a9d2b41") as error:
        migration.downgrade()
    assert expected in str(error.value)
    assert op.ddl() == []
    assert all(s.startswith("SELECT") for s in op.sql())


def test_downgrade_restores_identity_before_dropping_the_new_key(migration, monkeypatch):
    op = install(migration, monkeypatch, clean_downgrade_answers())
    migration.downgrade()
    log = op.log
    copied = _index(log, lambda e: e[0] == "sql" and e[1].startswith(
        "UPDATE market_candles AS c SET exchange = m.exchange"))
    old_unique = _index(log, lambda e: e[0] == "create_unique_constraint"
                        and e[1][0] == "uq_market_candle_identity")
    dropped_key = _index(log, lambda e: e[0] == "drop_column"
                         and e[1] == ("market_candles", "exchange_market_id"))
    dropped_table = _index(log, lambda e: e[0] == "drop_table")
    assert copied < old_unique < dropped_key < dropped_table
    assert log[old_unique][1][2] == ["exchange", "market_type", "symbol", "interval", "open_time"]
    assert not any(s.startswith(("DELETE", "TRUNCATE")) for s in op.sql())


def test_downgrade_aborts_if_identity_restore_is_incomplete(migration, monkeypatch):
    op = install(migration, monkeypatch, clean_downgrade_answers(restored=327))
    with pytest.raises(RuntimeError, match="restored the identity of 327 of 328"):
        migration.downgrade()
    assert not any(e[0] == "drop_table" for e in op.ddl())
    assert not any(e[0] == "drop_column" and e[1][0] == "market_candles" for e in op.ddl())
