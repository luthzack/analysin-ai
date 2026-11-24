"""T3.5: on-demand migration round trips (ON DEMAND).

1. Phase 3 (T3.1-T3.3): 7c3e5a9d2b41 -> b39a531d0efa -> 7c3e5a9d2b41 with representative
   candles of three markets: data survives both directions with the same candle ids,
   identities and values; while downgraded, the upgrade is shown to refuse unmappable
   candle identities, candles violating the new CHECKs and existing analyses (transactional
   DDL: nothing changes).
2. Job queue (T3.4): 7c3e5a9d2b41 -> d9b9a0043a96 -> 7c3e5a9d2b41 on empty tables, checking
   `jobs` against its c10f029cf102 definition.

Runs real DDL, so it is deselected by default (see `pytest_collection_modifyitems`
in tests/conftest.py) and runs only when selected explicitly:

    pytest -m migration_roundtrip

Safety: migrations run through `alembic.command` inside this pytest process,
after tests/conftest.py has redirected DATABASE_URL to the test database. Never
through the Alembic CLI, which would use .env's development database. The fixture
`unmigrated_engine` runs no migration, so nothing happens before the preflight. Before any
DDL or write each test aborts unless the target is `analysin_test`, the revision is the
head, `jobs`, `analyses`, `exchange_markets` and `market_candles` are empty and no other
session could hold locks.

Writes (round trip 1 only; an adjustment from the T3.4-only version, which wrote nothing):
showing that the migration preserves data needs committed rows. They are confined to
symbols with the reserved prefix `T35RT` in tables the preflight proved empty. Every
committed write is recorded in a `Ledger` right after it returns, so a failure at any point
(including part-way through seeding) knows exactly which reserved rows remain. At the end,
cleanup deletes them by prefix at head only, each deleted count equal to the ledger's; the
rows inserted to provoke refusals are deleted right after each refusal. After a downgrade
each test always attempts the upgrade back to head; if that recovery fails, the failure is
raised explicitly with the original one and the message states which reserved rows remain
(left for manual inspection, never deleted in an unknown schema). When a step and its
cleanup both fail, both are raised together (BaseExceptionGroup); neither replaces the
other.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import text

import backend.database.models  # noqa: F401  (registers all models)
from backend.database.connection import Base

pytestmark = [pytest.mark.integration, pytest.mark.migration_roundtrip]

TEST_DATABASE = "analysin_test"
HEAD = "7c3e5a9d2b41"
PHASE3_DOWN = "b39a531d0efa"
JOBS_DOWN = "d9b9a0043a96"
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
EMPTY_BEFORE = ("jobs", "analyses", "exchange_markets", "market_candles")
PREFIX = "T35RT"

# Schema of `jobs` at d9b9a0043a96 (defined by c10f029cf102; d9b9a0043a96 does not touch jobs).
JOBS_COLUMNS_AT_DOWN = [
    ("id", "bigint", True, "nextval('jobs_id_seq'::regclass)"),
    ("analysis_id", "bigint", True, None),
    ("job_type", "character varying(50)", True, None),
    ("status", "character varying(20)", True, "'QUEUED'::character varying"),
    ("priority", "integer", True, "5"),
    ("payload", "json", True, None),
    ("result", "json", False, None),
    ("error_message", "text", False, None),
    ("retry_count", "integer", True, "0"),
    ("max_retries", "integer", True, "3"),
    ("created_at", "timestamp with time zone", True, "now()"),
    ("started_at", "timestamp with time zone", False, None),
    ("completed_at", "timestamp with time zone", False, None),
]
JOBS_KEYS_AT_DOWN = {
    ("jobs_pkey", "p", "PRIMARY KEY (id)"),
    ("jobs_analysis_id_fkey", "f",
     "FOREIGN KEY (analysis_id) REFERENCES analyses(id) ON DELETE CASCADE"),
}
JOBS_INDEXES_AT_DOWN = {
    "jobs_pkey": "CREATE UNIQUE INDEX jobs_pkey ON public.jobs USING btree (id)",
    "ix_job_status_priority": "CREATE INDEX ix_job_status_priority ON public.jobs "
                              "USING btree (status, priority)",
}

# market_candles and analyses before 7c3e5a9d2b41 (as created by c10f029cf102, with
# d9b9a0043a96's nullable trade_count), read from the catalog of analysin_test at
# b39a531d0efa. Columns by name: a downgrade re-adds columns at the end of the table.
NUMERIC_PRICE, NUMERIC_VOLUME = "numeric(30,12)", "numeric(38,18)"
TIMESTAMPTZ = "timestamp with time zone"
CANDLES_COLUMNS_BEFORE_PHASE3 = {
    "id": ("bigint", True, "nextval('market_candles_id_seq'::regclass)"),
    "exchange": ("character varying(30)", True, None),
    "market_type": ("character varying(20)", True, None),
    "symbol": ("character varying(50)", True, None),
    "interval": ("character varying(10)", True, None),
    "open_time": (TIMESTAMPTZ, True, None),
    "close_time": (TIMESTAMPTZ, True, None),
    "open": (NUMERIC_PRICE, True, None),
    "high": (NUMERIC_PRICE, True, None),
    "low": (NUMERIC_PRICE, True, None),
    "close": (NUMERIC_PRICE, True, None),
    "base_volume": (NUMERIC_VOLUME, True, None),
    "quote_volume": (NUMERIC_VOLUME, True, None),
    "trade_count": ("bigint", False, None),
    "is_closed": ("boolean", True, None),
    "retrieved_at": (TIMESTAMPTZ, True, "now()"),
}
CANDLES_KEYS_BEFORE_PHASE3 = {
    ("market_candles_pkey", "p", "PRIMARY KEY (id)"),
    ("uq_market_candle_identity", "u",
     'UNIQUE (exchange, market_type, symbol, "interval", open_time)'),
}
CANDLES_INDEXES_BEFORE_PHASE3 = {
    "market_candles_pkey":
        "CREATE UNIQUE INDEX market_candles_pkey ON public.market_candles USING btree (id)",
    "uq_market_candle_identity":
        "CREATE UNIQUE INDEX uq_market_candle_identity ON public.market_candles USING btree "
        '(exchange, market_type, symbol, "interval", open_time)',
    "ix_market_candle_lookup":
        "CREATE INDEX ix_market_candle_lookup ON public.market_candles USING btree "
        '(symbol, market_type, "interval", open_time)',
}
ANALYSES_COLUMNS_BEFORE_PHASE3 = {
    "id": ("bigint", True, "nextval('analyses_id_seq'::regclass)"),
    "asset_id": ("integer", True, None),
    "exchange": ("character varying(30)", True, None),
    "market_type": ("character varying(20)", True, None),
    "symbol": ("character varying(50)", True, None),
    "timeframe": ("character varying(10)", True, None),
    "status": ("character varying(20)", True, "'PENDING'::character varying"),
    "summary": ("text", False, None),
    "error_message": ("text", False, None),
    "created_at": (TIMESTAMPTZ, True, "now()"),
    "started_at": (TIMESTAMPTZ, False, None),
    "completed_at": (TIMESTAMPTZ, False, None),
}
ANALYSES_KEYS_BEFORE_PHASE3 = {
    ("analyses_pkey", "p", "PRIMARY KEY (id)"),
    ("analyses_asset_id_fkey", "f",
     "FOREIGN KEY (asset_id) REFERENCES assets(id) ON DELETE RESTRICT"),
}
ANALYSES_INDEXES_BEFORE_PHASE3 = {
    "analyses_pkey": "CREATE UNIQUE INDEX analyses_pkey ON public.analyses USING btree (id)",
    "ix_analysis_status_created": "CREATE INDEX ix_analysis_status_created ON public.analyses "
                                  "USING btree (status, created_at)",
}

# --- representative data (round trip 1) -------------------------------------------------

T0 = datetime(2026, 3, 1, tzinfo=UTC)
RETRIEVED = datetime(2026, 3, 2, 12, 34, 56, 789000, tzinfo=UTC)
H = timedelta(hours=1)
# (exchange, market_type, native_symbol, interval, hours, trade_count, last candle open?)
SEED_MARKETS = [
    ("BINANCE", "SPOT", f"{PREFIX}BTCUSDT", "1h", 3, 42, True),
    ("BYBIT", "SPOT", f"{PREFIX}BTCUSDT", "1h", 2, None, False),     # same symbol, other exchange
    ("BINANCE", "PERP_LINEAR", f"{PREFIX}BTCUSDT", "4h", 2, 7, False),  # other market type
]
INTERVAL_HOURS = {"1h": 1, "4h": 4}


def _seed_rows():
    rows = []
    for exchange, market_type, symbol, interval, count, trades, last_open in SEED_MARKETS:
        step = INTERVAL_HOURS[interval] * H
        for i in range(count):
            open_time = T0 + i * step
            rows.append({
                "exchange": exchange, "market_type": market_type, "symbol": symbol,
                "interval": interval, "open_time": open_time,
                "close_time": open_time + step - timedelta(milliseconds=1),
                "open": Decimal("100.000000000001"), "high": Decimal("999999999999999999.5"),
                "low": Decimal("0.000000000001"), "close": Decimal(f"{101 + i}.25"),
                "base_volume": Decimal("0.000000000000000001"),
                "quote_volume": Decimal("12345678901234567890.123456789012345678"),
                "trade_count": trades, "is_closed": not (last_open and i == count - 1),
                "retrieved_at": RETRIEVED,
            })
    return rows


CANDLE_VALUES = ("interval, open_time, close_time, open, high, low, close, base_volume, "
                 "quote_volume, trade_count, is_closed, retrieved_at")


def _candles_at_head(conn) -> list[tuple]:
    """(id, exchange, market_type, symbol, values...) of the seeded candles, by id."""
    prefixed = ", ".join(f"c.{c.strip()}" for c in CANDLE_VALUES.split(","))
    return [tuple(r) for r in conn.execute(text(
        f"SELECT c.id, m.exchange, m.market_type, m.native_symbol, {prefixed} "
        "FROM market_candles AS c JOIN exchange_markets AS m ON m.id = c.exchange_market_id "
        "WHERE m.native_symbol LIKE :p ORDER BY c.id"), {"p": f"{PREFIX}%"})]


def _candles_before_phase3(conn) -> list[tuple]:
    return [tuple(r) for r in conn.execute(text(
        f"SELECT id, exchange, market_type, symbol, {CANDLE_VALUES} FROM market_candles "
        "WHERE symbol LIKE :p ORDER BY id"), {"p": f"{PREFIX}%"})]


# --- helpers ----------------------------------------------------------------------------

def _revision(conn) -> str:
    return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _snapshot(conn) -> dict:
    """Complete catalog description of every public table, plus row counts."""
    tables = conn.execute(text(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")).scalars().all()
    snap = {}
    for table in tables:
        columns = [tuple(r) for r in conn.execute(text(
            "SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, "
            "pg_get_expr(d.adbin, d.adrelid) "
            "FROM pg_attribute a LEFT JOIN pg_attrdef d "
            "ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
            "WHERE a.attrelid = CAST(:t AS regclass) AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY a.attnum"), {"t": table})]
        constraints = {tuple(r) for r in conn.execute(text(
            "SELECT conname, contype, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = CAST(:t AS regclass)"), {"t": table})}
        indexes = dict(conn.execute(text(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = 'public' AND tablename = :t"), {"t": table}).all())
        rows = conn.execute(text(f'SELECT count(*) FROM "{table}"')).scalar_one()
        snap[table] = {"columns": columns, "constraints": constraints, "indexes": indexes,
                       "rows": rows}
    return snap


def _preflight(engine) -> None:
    """Abort before any DDL or write unless every safety condition holds."""
    assert engine.url.database == TEST_DATABASE, f"refusing: engine targets {engine.url.database!r}"
    engine.dispose()  # drop this process's pooled connections so only this one remains
    with engine.connect() as conn:
        assert conn.execute(text("SELECT current_database()")).scalar_one() == TEST_DATABASE
        assert _revision(conn) == HEAD, f"refusing: revision is {_revision(conn)}, not {HEAD}"
        for table in EMPTY_BEFORE:
            rows = conn.execute(text(f'SELECT count(*) FROM "{table}"')).scalar_one()
            assert rows == 0, f"refusing: {table} has {rows} row(s)"
        busy = conn.execute(text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND state IS DISTINCT FROM 'idle'")).scalar_one()
        assert busy == 0, f"refusing: {busy} other non-idle session(s) on {TEST_DATABASE}"
        locks = conn.execute(text(
            "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
            "WHERE d.datname = current_database() AND l.pid <> pg_backend_pid()")).scalar_one()
        assert locks == 0, f"refusing: {locks} lock(s) held by other sessions"
        conn.rollback()


def _write(engine, statement, params=None) -> int:
    """One committed write on analysin_test (checked again before writing)."""
    with engine.begin() as conn:
        assert conn.execute(text("SELECT current_database()")).scalar_one() == TEST_DATABASE
        return conn.execute(text(statement), params or {}).rowcount


class Ledger:
    """Committed rows this test wrote and has not deleted yet, per table.

    Every write is one committed statement, so its rowcount is recorded right after it
    returns (before any assertion on it): whatever fails later, the ledger says exactly
    which reserved rows remain in analysin_test.
    """

    def __init__(self) -> None:
        self.rows: dict[str, int] = {}

    def add(self, table: str, count: int) -> None:
        if count:
            self.rows[table] = self.rows.get(table, 0) + count

    def remove(self, table: str, count: int) -> None:
        left = self.rows.get(table, 0) - count
        if left > 0:
            self.rows[table] = left
        else:
            self.rows.pop(table, None)

    def describe(self) -> str:
        if not self.rows:
            return f"no {PREFIX} rows written by this test remain in {TEST_DATABASE}"
        parts = ", ".join(f"{count} {table}" for table, count in sorted(self.rows.items()))
        return (f"{PREFIX} rows written by this test REMAIN in {TEST_DATABASE}: {parts}; "
                f"delete them (reserved prefix {PREFIX}) before the next run")


def _insert(engine, ledger: Ledger, table: str, statement: str, params: dict) -> None:
    written = _write(engine, statement, params)
    ledger.add(table, written)  # committed: record before asserting anything
    assert written == 1, f"inserted {written} {table} row(s), expected 1"


def _delete(engine, ledger: Ledger, table: str, statement: str, params: dict,
            expected: int) -> None:
    deleted = _write(engine, statement, params)
    ledger.remove(table, deleted)
    assert deleted == expected, f"deleted {deleted} {table} row(s), expected {expected}"


def _with_cleanup(action: Callable[[], None], cleanup: Callable[[], None], what: str) -> None:
    """Run `action`, then always `cleanup`; neither failure hides the other."""
    failure: BaseException | None = None
    try:
        action()
    except BaseException as exc:
        failure = exc
    try:
        cleanup()
    except BaseException as cleanup_failure:
        if failure is None:
            raise
        raise BaseExceptionGroup(f"{what}: the step failed and so did its cleanup",
                                 [failure, cleanup_failure]) from None
    if failure is not None:
        raise failure


def _revision_or_unknown(engine) -> str:
    """Best-effort revision for the recovery-failure message; never raises."""
    try:
        with engine.connect() as conn:
            return _revision(conn)
    except BaseException as exc:  # noqa: BLE001 - must never mask the failures being reported
        return f"<unknown: {type(exc).__name__}>"


def _downgrade_verify_recover(engine, config, target: str, verify: Callable[[], None],
                              leftovers: Callable[[], str]) -> None:
    """Downgrade to `target` and verify; always attempt the upgrade back to head.

    Any failure (including KeyboardInterrupt/SystemExit) is recorded and re-raised only
    after recovery has been attempted; a failed recovery is raised explicitly, stating
    which reserved rows (`leftovers()`) remain in the database.
    """
    failure: BaseException | None = None
    try:
        command.downgrade(config, target)
        verify()
    except BaseException as exc:
        failure = exc

    try:
        command.upgrade(config, "head")
    except BaseException as recovery:
        left_at = _revision_or_unknown(engine)
        problems = [recovery] if failure is None else [failure, recovery]
        # BaseExceptionGroup: either exception may be a KeyboardInterrupt/SystemExit.
        raise BaseExceptionGroup(
            f"RECOVERY FAILED: {TEST_DATABASE} is at revision {left_at}, not {HEAD}; "
            f"restore it before running other tests; {leftovers()}", problems) from None
    if failure is not None:
        raise failure


def _verify_head(engine, before: dict) -> None:
    with engine.connect() as conn:
        assert _revision(conn) == HEAD
        assert _snapshot(conn) == before  # schema and row counts identical to the start
        context = MigrationContext.configure(
            conn, opts={"compare_type": True, "compare_server_default": True})
        assert compare_metadata(context, Base.metadata) == []


def _by_name(columns: list[tuple]) -> dict:
    return {name: rest for name, *rest in ((c[0], c[1], c[2], c[3]) for c in columns)}


def _verify_pre_phase3_shape(snap: dict) -> None:
    """market_candles and analyses exactly as before 7c3e5a9d2b41; no exchange_markets."""
    assert "exchange_markets" not in snap
    for table, columns, keys, indexes in (
            ("market_candles", CANDLES_COLUMNS_BEFORE_PHASE3, CANDLES_KEYS_BEFORE_PHASE3,
             CANDLES_INDEXES_BEFORE_PHASE3),
            ("analyses", ANALYSES_COLUMNS_BEFORE_PHASE3, ANALYSES_KEYS_BEFORE_PHASE3,
             ANALYSES_INDEXES_BEFORE_PHASE3)):
        actual = snap[table]
        assert {n: tuple(v) for n, v in _by_name(actual["columns"]).items()} == columns, table
        not_null = {name for name, kind, _ in actual["constraints"] if kind == "n"}
        assert not_null == {f"{table}_{c}_not_null" for c, (_, nn, _) in columns.items()
                            if nn}, table
        assert {c for c in actual["constraints"] if c[1] != "n"} == keys, table  # no CHECKs
        assert actual["indexes"] == indexes, table


# --- round trip 1: Phase 3 with data ----------------------------------------------------

def _seed(engine, ledger: Ledger) -> list[dict]:
    rows = _seed_rows()
    markets = sorted({(r["exchange"], r["market_type"], r["symbol"]) for r in rows})
    for exchange, market_type, symbol in markets:
        _insert(engine, ledger, "exchange_markets",
                "INSERT INTO exchange_markets (exchange, market_type, native_symbol) "
                "VALUES (:e, :t, :s)", {"e": exchange, "t": market_type, "s": symbol})
    for row in rows:
        _insert(engine, ledger, "market_candles", (
            f"INSERT INTO market_candles (exchange_market_id, {CANDLE_VALUES}) SELECT m.id, "
            ":interval, :open_time, :close_time, :open, :high, :low, :close, :base_volume, "
            ":quote_volume, :trade_count, :is_closed, :retrieved_at FROM exchange_markets AS m "
            "WHERE m.exchange = :exchange AND m.market_type = :market_type "
            "AND m.native_symbol = :symbol"), row)
    return rows


ROUNDTRIP_ASSET = "t35rt-roundtrip"  # coingecko_id of the asset created for the refusal check


def _cleanup(engine, ledger: Ledger) -> None:
    """Delete exactly the rows in the ledger, at HEAD only (never in an unknown schema).

    Deletion is by reserved prefix in tables the preflight proved empty, and each
    deleted count must equal what this test committed.
    """
    left_at = _revision_or_unknown(engine)
    if left_at != HEAD:
        raise RuntimeError(
            f"cleanup skipped: {TEST_DATABASE} is at revision {left_at}, not {HEAD}, so the "
            f"rows are left for manual inspection; {ledger.describe()}")
    prefix = {"p": f"{PREFIX}%"}
    _delete(engine, ledger, "market_candles",
            "DELETE FROM market_candles WHERE exchange_market_id IN "
            "(SELECT id FROM exchange_markets WHERE native_symbol LIKE :p)", prefix,
            ledger.rows.get("market_candles", 0))
    _delete(engine, ledger, "exchange_markets",
            "DELETE FROM exchange_markets WHERE native_symbol LIKE :p", prefix,
            ledger.rows.get("exchange_markets", 0))
    if "assets" in ledger.rows:
        _delete(engine, ledger, "assets", "DELETE FROM assets WHERE coingecko_id = :c",
                {"c": ROUNDTRIP_ASSET}, ledger.rows["assets"])
    assert not ledger.rows, f"cleanup incomplete: {ledger.describe()}"


def _run_and_clean_up(engine, ledger: Ledger, body: Callable[[], None]) -> None:
    """Run the test body, then always clean up what the ledger records.

    Both failures are reported when both happen (BaseExceptionGroup); a body failure
    after a successful cleanup carries a note saying no reserved rows remain.
    """
    failure: BaseException | None = None
    try:
        body()
    except BaseException as exc:
        failure = exc
    cleanup_failure: BaseException | None = None
    if ledger.rows:
        try:
            _cleanup(engine, ledger)
        except BaseException as exc:
            cleanup_failure = exc
    if failure is not None and cleanup_failure is not None:
        raise BaseExceptionGroup(
            f"round trip failed and its cleanup failed too; {ledger.describe()}",
            [failure, cleanup_failure]) from None
    if failure is not None:
        failure.add_note(f"cleanup after the failure: {ledger.describe()}")
        raise failure
    if cleanup_failure is not None:
        raise cleanup_failure


def _expect_upgrade_refused(engine, config, ledger: Ledger, mid: dict, table: str,
                            insert: str, cleanup: str, params: dict, message: str) -> None:
    """Insert a row the upgrade must refuse; the failed upgrade changes nothing."""
    _insert(engine, ledger, table, insert, params)

    def refused() -> None:
        with pytest.raises(RuntimeError, match=message):
            command.upgrade(config, HEAD)
        with engine.connect() as conn:
            assert _revision(conn) == PHASE3_DOWN
            after = _snapshot(conn)
        assert {t: {k: v for k, v in s.items() if k != "rows"} for t, s in after.items()} == {
            t: {k: v for k, v in s.items() if k != "rows"} for t, s in mid.items()}

    _with_cleanup(refused, lambda: _delete(engine, ledger, table, cleanup, params, 1),
                  f"refusal check {message!r}")


def _verify_phase3_downgraded(engine, config, ledger: Ledger, before: dict,
                              candles: list[tuple]) -> None:
    with engine.connect() as conn:
        assert _revision(conn) == PHASE3_DOWN
        mid = _snapshot(conn)
        assert _candles_before_phase3(conn) == candles  # same ids, identities and values
    _verify_pre_phase3_shape(mid)
    assert mid["market_candles"]["rows"] == before["market_candles"]["rows"] == len(candles)
    for table in before:  # tables this migration does not touch
        if table not in ("market_candles", "analyses", "exchange_markets", "alembic_version"):
            assert mid[table] == before[table], f"{table} changed during downgrade"

    candle = ("INSERT INTO market_candles (exchange, market_type, symbol, interval, open_time, "
              "close_time, open, high, low, close, base_volume, quote_volume, trade_count, "
              "is_closed) VALUES (:e, :t, :s, '1h', :o, :c, 100, :high, :low, 105, 1, 1, 1, true)")
    delete_candle = "DELETE FROM market_candles WHERE symbol = :s"
    base = {"e": "BINANCE", "o": T0, "c": T0 + H - timedelta(milliseconds=1), "high": 110,
            "low": 95}
    _expect_upgrade_refused(engine, config, ledger, mid, "market_candles", candle,
                            delete_candle, {**base, "t": "OPTION", "s": f"{PREFIX}BADTYPE"},
                            "cannot be mapped to an exchange market")
    _expect_upgrade_refused(engine, config, ledger, mid, "market_candles", candle,
                            delete_candle,
                            {**base, "t": "SPOT", "s": f"{PREFIX}BADPRICE", "low": 0},
                            "ck_market_candles_prices")
    _expect_upgrade_refused(engine, config, ledger, mid, "market_candles", candle,
                            delete_candle,
                            {**base, "t": "SPOT", "s": f"{PREFIX}BADNAN", "high": "NaN"},
                            "ck_market_candles_finite")
    with engine.connect() as conn:
        asset_id = conn.execute(text("SELECT id FROM assets ORDER BY id LIMIT 1")).scalar()
    created_asset = asset_id is None
    if created_asset:
        _insert(engine, ledger, "assets", "INSERT INTO assets (symbol, name, coingecko_id) "
                "VALUES ('T35RT', 'Round trip', :c)", {"c": ROUNDTRIP_ASSET})
        with engine.connect() as conn:
            asset_id = conn.execute(text("SELECT id FROM assets WHERE coingecko_id = :c"),
                                    {"c": ROUNDTRIP_ASSET}).scalar_one()

    def analysis_refused() -> None:
        _expect_upgrade_refused(
            engine, config, ledger, mid, "analyses",
            "INSERT INTO analyses (asset_id, exchange, market_type, symbol, timeframe) "
            "VALUES (:a, 'BINANCE', 'SPOT', :s, '1h')",
            "DELETE FROM analyses WHERE symbol = :s",
            {"a": asset_id, "s": f"{PREFIX}BTCUSDT"}, "analyses contains 1 row")

    def remove_asset() -> None:
        if created_asset:
            _delete(engine, ledger, "assets", "DELETE FROM assets WHERE coingecko_id = :c",
                    {"c": ROUNDTRIP_ASSET}, 1)

    _with_cleanup(analysis_refused, remove_asset, "analysis refusal check")
    with engine.connect() as conn:
        assert _snapshot(conn) == mid  # every refusal row removed again


def test_phase3_migration_round_trip_preserves_data(unmigrated_engine):
    engine = unmigrated_engine
    _preflight(engine)  # nothing is written or migrated before this
    config = Config(str(ALEMBIC_INI))
    ledger = Ledger()

    def body() -> None:
        rows = _seed(engine, ledger)
        with engine.connect() as conn:
            before = _snapshot(conn)
            candles = _candles_at_head(conn)
        assert len(candles) == len(rows) and before["exchange_markets"]["rows"] == 3

        _downgrade_verify_recover(
            engine, config, PHASE3_DOWN,
            lambda: _verify_phase3_downgraded(engine, config, ledger, before, candles),
            ledger.describe)

        _verify_head(engine, before)
        with engine.connect() as conn:
            assert _candles_at_head(conn) == candles  # same ids, identities and values again
            markets = conn.execute(text(
                "SELECT count(*) FROM exchange_markets WHERE base_asset_id IS NULL AND "
                "quote_asset_id IS NULL AND settle_asset_id IS NULL AND is_trading IS NULL "
                "AND tick_size IS NULL AND step_size IS NULL AND contract_size IS NULL"
            )).scalar_one()
        assert markets == 3  # backfilled identity only: nothing inferred

    _run_and_clean_up(engine, ledger, body)
    assert not ledger.rows
    with engine.connect() as conn:
        for table in EMPTY_BEFORE:
            assert conn.execute(text(f'SELECT count(*) FROM "{table}"')).scalar_one() == 0


# --- round trip 2: job queue (T3.4) on empty tables --------------------------------------

def _verify_jobs_downgraded(engine, before: dict) -> None:
    with engine.connect() as conn:
        assert _revision(conn) == JOBS_DOWN
        after = _snapshot(conn)
    jobs = after["jobs"]
    assert jobs["columns"] == JOBS_COLUMNS_AT_DOWN
    keys = {(name, kind, d) for name, kind, d in jobs["constraints"] if kind != "n"}
    assert keys == JOBS_KEYS_AT_DOWN  # no CHECK, no UNIQUE, FK back to CASCADE
    assert jobs["indexes"] == JOBS_INDEXES_AT_DOWN
    assert jobs["rows"] == 0
    _verify_pre_phase3_shape(after)  # 7c3e5a9d2b41 undone on the way down
    for table in before:  # every table neither migration touches is unchanged
        if table not in ("jobs", "market_candles", "analyses", "exchange_markets",
                         "alembic_version"):
            assert after[table] == before[table], f"{table} changed during downgrade"


def test_job_queue_migration_round_trip(unmigrated_engine):
    # 1. The engine was created without any migration (no upgrade in the fixture).
    engine = unmigrated_engine
    # 2. Safety checks before any DDL.
    _preflight(engine)
    # 3. Initial snapshot.
    with engine.connect() as conn:
        before = _snapshot(conn)
    # Alembic's env.py uses get_engine(), i.e. DATABASE_URL as redirected by conftest.py.
    config = Config(str(ALEMBIC_INI))
    # 4-6. Downgrade, verify, and always attempt recovery to head.
    _downgrade_verify_recover(engine, config, JOBS_DOWN,
                              lambda: _verify_jobs_downgraded(engine, before),
                              lambda: f"no {PREFIX} rows were written by this test")
    # 7. Final verification: revision, snapshot, metadata drift.
    _verify_head(engine, before)
