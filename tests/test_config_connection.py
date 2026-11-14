"""Settings resolution and lazy engine creation (no database connection made)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy.exc import ArgumentError

import backend.core.config as config
import backend.database.connection as connection

ROOT = Path(__file__).resolve().parent.parent


def test_env_file_is_resolved_from_project_root():
    env_file = config.Settings.model_config["env_file"]
    assert Path(env_file).is_absolute()
    assert Path(env_file) == ROOT / ".env"


def test_settings_are_cached_and_backward_compatible():
    from backend.core.config import settings

    assert settings is config.get_settings()
    with pytest.raises(AttributeError):
        config.does_not_exist  # noqa: B018


def test_driver_normalization():
    for raw in ("postgresql://u@h/db", "postgres://u@h/db"):
        assert connection.normalize_database_url(raw).drivername == "postgresql+psycopg"
    assert connection.normalize_database_url("postgresql+psycopg://u@h/db").database == "db"


def test_engine_is_cached_uses_utc_and_matches_settings():
    engine = connection.get_engine()
    assert engine is connection.get_engine() is connection.engine
    assert connection.SessionLocal is connection.get_sessionmaker()
    assert connection.CONNECT_ARGS == {"options": "-c timezone=UTC"}
    assert engine.url.drivername == "postgresql+psycopg"
    assert engine.url.database == connection.normalize_database_url(
        config.get_settings().DATABASE_URL).database
    with pytest.raises(AttributeError):
        connection.does_not_exist  # noqa: B018


def _run(code: str, database_url: str, tmp_path: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "TEST_DATABASE_URL"}
    env["DATABASE_URL"] = database_url  # env wins over .env; never the dev database
    env["PYTHONPATH"] = str(ROOT)
    return subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)


def test_imports_do_not_build_engine_or_need_valid_url(tmp_path):
    code = (
        "import backend.database.models, backend.database.connection as c, backend.main\n"
        "from sqlalchemy.exc import ArgumentError\n"
        "try:\n    c.get_engine()\nexcept ArgumentError:\n    print('lazy-ok')\n"
    )
    result = _run(code, "this is not a url", tmp_path)
    assert result.returncode == 0, result.stderr[-500:]
    assert "lazy-ok" in result.stdout


def test_settings_load_from_other_working_directory(tmp_path):
    # Runs from tmp_path; Settings must still find configuration (env var here).
    result = _run("from backend.core.config import get_settings as g;"
                  "print(g().DATABASE_URL.endswith('/elsewhere_test'))",
                  "postgresql+psycopg://x@127.0.0.1:1/elsewhere_test", tmp_path)
    assert result.stdout.strip() == "True", result.stderr[-500:]


def test_invalid_url_fails_at_first_use_not_import():
    with pytest.raises(ArgumentError):
        connection.normalize_database_url("this is not a url")
