"""Safety checks that keep the test suite away from non-test databases."""

from sqlalchemy.engine import make_url

# Used when no test database is configured, so that nothing in the test
# process can fall back to the development DATABASE_URL from .env.
UNREACHABLE_DATABASE_URL = (
    "postgresql+psycopg://no_test_db@127.0.0.1:1/__test_database_not_configured__"
)


class UnsafeTestDatabaseError(RuntimeError):
    pass


def _identity(url: str) -> tuple[str | None, int, str | None]:
    parsed = make_url(url)
    return (parsed.host or "localhost", parsed.port or 5432, parsed.database)


def validate_test_database_url(test_url: str, dev_url: str | None) -> str:
    """Return test_url if it is safe to use for destructive test setup.

    Rules:
    - the database name must end with "_test";
    - it must not point at the same host/port/database as the dev URL.
    """
    try:
        host, port, database = _identity(test_url)
    except Exception as exc:  # malformed URL
        raise UnsafeTestDatabaseError(f"Invalid TEST_DATABASE_URL: {exc}") from None

    if not database or not database.endswith("_test"):
        raise UnsafeTestDatabaseError(
            f"Test database name must end with '_test' (got {database!r})."
        )

    if dev_url:
        try:
            if _identity(dev_url) == (host, port, database):
                raise UnsafeTestDatabaseError(
                    "TEST_DATABASE_URL points at the same database as DATABASE_URL."
                )
        except UnsafeTestDatabaseError:
            raise
        except Exception:
            pass  # unparsable dev URL cannot collide with a valid test URL

    return test_url
