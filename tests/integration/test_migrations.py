from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

import backend.database.models  # noqa: F401  (registers all models)
from backend.database.connection import Base


PROJECT_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.integration


def test_single_head_revision():
    script = ScriptDirectory.from_config(Config(str(PROJECT_ROOT / "alembic.ini")))
    assert len(script.get_heads()) == 1


def test_database_is_at_head(migrated_engine):
    script = ScriptDirectory.from_config(Config(str(PROJECT_ROOT / "alembic.ini")))
    with migrated_engine.connect() as connection:
        current = MigrationContext.configure(connection).get_current_revision()
    assert current == script.get_current_head()


def test_models_match_migrated_schema(migrated_engine):
    """Equivalent of `alembic check`: models and migrations must not drift."""
    with migrated_engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"compare_type": True}
        )
        diff = compare_metadata(context, Base.metadata)
    assert diff == []
