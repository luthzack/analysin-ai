"""Transaction boundaries.

Repositories only flush. Services (and API handlers, workers, scripts) group
repository calls into one unit of work and commit exactly once:

    with transaction(session):
        asset = create_asset(session, ...)
        session.add(Analysis(asset_id=asset.id, ...))
    # committed here, or rolled back entirely if anything raised

For an operation that is expected to fail without abandoning the outer unit
of work (e.g. probing a unique constraint), wrap it in `session.begin_nested()`.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.orm import Session


@contextmanager
def transaction(session: Session) -> Iterator[Session]:
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
