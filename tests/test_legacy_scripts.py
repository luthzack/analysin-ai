"""Legacy scripts must refuse to run (before touching any database) unless opted in."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = sorted(p.stem for p in (ROOT / "scripts").glob("test_*.py"))


@pytest.mark.parametrize("name", SCRIPTS)
def test_legacy_script_refuses_without_opt_in(name):
    # os.environ already carries the DATABASE_URL redirected by conftest, so even a
    # regressed guard could not reach the development database from this subprocess.
    env = {k: v for k, v in os.environ.items() if k != "ANALYSIN_ALLOW_DEV_DB_WRITES"}
    result = subprocess.run(
        [sys.executable, "-m", f"scripts.{name}"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 2
    assert "Refusing to run" in result.stderr


def test_all_legacy_scripts_are_covered():
    assert SCRIPTS == ["test_asset_errors", "test_asset_repository", "test_candle_repository"]
