import os

import pytest

from _db_guard import (
    UNREACHABLE_DATABASE_URL,
    UnsafeTestDatabaseError,
    validate_test_database_url,
)

DEV = "postgresql+psycopg://u:p@localhost:5432/marketmind"


def test_accepts_dedicated_test_database():
    url = "postgresql+psycopg://u:p@localhost:5432/analysin_test"
    assert validate_test_database_url(url, DEV) == url


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://u:p@localhost:5432/marketmind",
        "postgresql+psycopg://u:p@localhost:5432/analysin",
        "postgresql+psycopg://u:p@localhost:5432/test_analysin",
        "postgresql+psycopg://u:p@localhost:5432/",
    ],
)
def test_rejects_non_test_database_names(url):
    with pytest.raises(UnsafeTestDatabaseError):
        validate_test_database_url(url, DEV)


def test_rejects_same_database_as_dev_even_if_named_test():
    same = "postgresql+psycopg://other:pw@localhost/shared_test"
    with pytest.raises(UnsafeTestDatabaseError):
        validate_test_database_url(same, "postgresql://u:p@localhost:5432/shared_test")


def test_rejects_malformed_url():
    with pytest.raises(UnsafeTestDatabaseError):
        validate_test_database_url("not a url", DEV)


def test_process_never_points_at_dev_database():
    """conftest must have redirected DATABASE_URL before backend import."""
    from backend.core.config import get_settings

    settings = get_settings()

    assert settings.DATABASE_URL == os.environ["DATABASE_URL"]
    assert (
        settings.DATABASE_URL == UNREACHABLE_DATABASE_URL
        or settings.DATABASE_URL.rsplit("/", 1)[-1].split("?")[0].endswith("_test")
    )
