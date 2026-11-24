"""Test configuration.

IMPORTANT: this module redirects DATABASE_URL *before* any backend module is
imported, because backend.core.config and backend.database.connection read
settings at import time. Environment variables take precedence over .env in
pydantic-settings, so the development database can never be used by tests.
"""

import os
from pathlib import Path

from dotenv import dotenv_values

from _db_guard import UNREACHABLE_DATABASE_URL, validate_test_database_url

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_dotenv = dotenv_values(PROJECT_ROOT / ".env")

_dev_url = os.environ.get("DATABASE_URL") or _dotenv.get("DATABASE_URL")
_test_url = os.environ.get("TEST_DATABASE_URL") or _dotenv.get("TEST_DATABASE_URL")

if _test_url:
    # Raises (aborting the run) if the URL is not clearly a test database.
    os.environ["DATABASE_URL"] = validate_test_database_url(_test_url, _dev_url)
else:
    os.environ["DATABASE_URL"] = UNREACHABLE_DATABASE_URL

# Market-data refresh (TD-60) makes exchange requests from the worker. It stays off
# for the whole test session whatever .env says; tests that need a refresher build
# one explicitly over simulated exchanges (never the network).
os.environ["WORKER_REFRESH_MARKET_DATA"] = "false"

# Backend imports must come after DATABASE_URL has been redirected.
import pytest  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from backend.database.connection import get_engine  # noqa: E402

ROUNDTRIP_MARKER = "migration_roundtrip"


def pytest_collection_modifyitems(config, items):
    """On-demand only: tests marked `migration_roundtrip` run real DDL (downgrade and
    upgrade) and are deselected unless the -m expression names the marker,
    e.g. `pytest -m migration_roundtrip`."""
    if ROUNDTRIP_MARKER in (config.getoption("markexpr") or ""):
        return
    deselected = [item for item in items if item.get_closest_marker(ROUNDTRIP_MARKER)]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = [item for item in items if not item.get_closest_marker(ROUNDTRIP_MARKER)]


@pytest.fixture(scope="session")
def migrated_engine():
    """Engine for the test database, upgraded to the latest Alembic revision."""
    if not _test_url:
        pytest.skip("TEST_DATABASE_URL is not configured (see tests/README.md)")

    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    command.upgrade(config, "head")
    return get_engine()


@pytest.fixture
def unmigrated_engine():
    """Engine for the test database WITHOUT running any migration or other DDL.

    Used by the on-demand migration round trip, which must run its preflight
    checks before any DDL. Pooled connections are disposed at teardown.
    """
    if not _test_url:
        pytest.skip("TEST_DATABASE_URL is not configured (see tests/README.md)")

    engine = get_engine()
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db_connection(migrated_engine):
    """Connection holding the outer transaction that is always rolled back."""
    connection = migrated_engine.connect()
    outer = connection.begin()
    try:
        yield connection
    finally:
        outer.rollback()
        connection.close()


def _savepoint_session(connection):
    # commit()/rollback() on this session operate on a SAVEPOINT inside the
    # outer transaction of `db_connection`, never on the outer transaction.
    return Session(bind=connection, join_transaction_mode="create_savepoint", autoflush=False)


@pytest.fixture
def db_session(db_connection):
    """Session whose work is rolled back after each test.

    Repositories never commit; callers do via transaction(). With
    join_transaction_mode="create_savepoint", those commits operate on a
    SAVEPOINT inside an outer transaction that is always rolled back.
    """
    session = _savepoint_session(db_connection)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def db_session_factory(db_connection):
    """Session factory for code that owns its sessions (e.g. PostgresCandleStore).

    Every session shares the connection and outer transaction of `db_session`,
    so committed work is visible across sessions within the test and is rolled
    back afterwards.
    """
    return lambda: _savepoint_session(db_connection)
