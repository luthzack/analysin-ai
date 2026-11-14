"""Database engine, session factory and declarative base.

The engine is created lazily on first use (`get_engine()`), so importing models
or this module does not require a configured or reachable database.
"""

from functools import lru_cache

from sqlalchemy import create_engine
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from backend.core.config import get_settings

# Every connection uses UTC, so timestamps read back from timestamptz columns
# are UTC regardless of the server's or the client host's time zone.
CONNECT_ARGS = {"options": "-c timezone=UTC"}


def normalize_database_url(raw: str) -> URL:
    """Parse a database URL and force the installed psycopg 3 driver."""
    url = make_url(raw)
    if url.drivername in ("postgres", "postgresql"):
        url = url.set(drivername="postgresql+psycopg")
    return url


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    return create_engine(
        normalize_database_url(get_settings().DATABASE_URL),
        pool_pre_ping=True,
        connect_args=CONNECT_ARGS,
    )


@lru_cache(maxsize=1)
def get_sessionmaker() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    """Base class for database models."""


def __getattr__(name: str):
    # Backward compatibility for `from backend.database.connection import engine`
    # and `SessionLocal`; both are created on first access.
    if name == "engine":
        return get_engine()
    if name == "SessionLocal":
        return get_sessionmaker()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
