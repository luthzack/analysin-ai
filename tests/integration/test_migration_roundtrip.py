"""T3.5: migration round trip b39a531d0efa -> d9b9a0043a96 -> b39a531d0efa (ON DEMAND).

Runs real DDL, so it is deselected by default (see `pytest_collection_modifyitems`
in tests/conftest.py) and runs only when selected explicitly:

    pytest -m migration_roundtrip

Safety: migrations run through `alembic.command` inside this pytest process,
after tests/conftest.py has redirected DATABASE_URL to the test database. Never
through the Alembic CLI, which would use .env's development database. The fixture
`unmigrated_engine` runs no migration, so nothing happens before the preflight. Before any
DDL the test aborts unless the target is `analysin_test`, the revision is
b39a531d0efa, `jobs` is empty and no other session could hold locks. It never
writes application data. After the downgrade it always attempts to upgrade back to
head; if that recovery fails, the failure is raised explicitly with the original one.
"""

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
HEAD = "b39a531d0efa"
DOWN = "d9b9a0043a96"
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"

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
    """Abort before any DDL unless every safety condition holds."""
    assert engine.url.database == TEST_DATABASE, f"refusing: engine targets {engine.url.database!r}"
    engine.dispose()  # drop this process's pooled connections so only this one remains
    with engine.connect() as conn:
        assert conn.execute(text("SELECT current_database()")).scalar_one() == TEST_DATABASE
        assert _revision(conn) == HEAD, f"refusing: revision is {_revision(conn)}, not {HEAD}"
        jobs = conn.execute(text("SELECT count(*) FROM jobs")).scalar_one()
        assert jobs == 0, f"refusing: jobs has {jobs} row(s)"
        busy = conn.execute(text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND state IS DISTINCT FROM 'idle'")).scalar_one()
        assert busy == 0, f"refusing: {busy} other non-idle session(s) on {TEST_DATABASE}"
        locks = conn.execute(text(
            "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
            "WHERE d.datname = current_database() AND l.pid <> pg_backend_pid()")).scalar_one()
        assert locks == 0, f"refusing: {locks} lock(s) held by other sessions"
        conn.rollback()


def _verify_downgraded(engine, before: dict) -> None:
    with engine.connect() as conn:
        assert _revision(conn) == DOWN
        after = _snapshot(conn)
    jobs = after["jobs"]
    assert jobs["columns"] == JOBS_COLUMNS_AT_DOWN
    keys = {(name, kind, d) for name, kind, d in jobs["constraints"] if kind != "n"}
    assert keys == JOBS_KEYS_AT_DOWN  # no CHECK, no UNIQUE, FK back to CASCADE
    assert jobs["indexes"] == JOBS_INDEXES_AT_DOWN
    assert jobs["rows"] == 0
    for table in before:  # every other table is untouched by this migration
        if table not in ("jobs", "alembic_version"):
            assert after[table] == before[table], f"{table} changed during downgrade"


def _revision_or_unknown(engine) -> str:
    """Best-effort revision for the recovery-failure message; never raises."""
    try:
        with engine.connect() as conn:
            return _revision(conn)
    except BaseException as exc:  # noqa: BLE001 - must never mask the failures being reported
        return f"<unknown: {type(exc).__name__}>"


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

    # 4-5. Downgrade and verify; any failure (including KeyboardInterrupt/SystemExit)
    # is recorded and re-raised only after recovery has been attempted.
    failure: BaseException | None = None
    try:
        command.downgrade(config, DOWN)
        _verify_downgraded(engine, before)
    except BaseException as exc:
        failure = exc

    # 6. Recovery: always attempt the upgrade back to head; failure is reported below.
    try:
        command.upgrade(config, "head")
    except BaseException as recovery:
        left_at = _revision_or_unknown(engine)
        problems = [recovery] if failure is None else [failure, recovery]
        # BaseExceptionGroup: either exception may be a KeyboardInterrupt/SystemExit.
        raise BaseExceptionGroup(
            f"RECOVERY FAILED: {TEST_DATABASE} is at revision {left_at}, not {HEAD}; "
            "restore it before running other tests", problems) from None
    if failure is not None:
        raise failure

    # 7. Final verification: revision, snapshot, metadata drift.

    with engine.connect() as conn:
        assert _revision(conn) == HEAD
        assert _snapshot(conn) == before  # schema and row counts identical to the start
        context = MigrationContext.configure(
            conn, opts={"compare_type": True, "compare_server_default": True})
        assert compare_metadata(context, Base.metadata) == []
