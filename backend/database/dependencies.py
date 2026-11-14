from collections.abc import Generator

from sqlalchemy.orm import Session

from backend.database.connection import get_sessionmaker


def get_db() -> Generator[Session, None, None]:
    db = get_sessionmaker()()

    try:
        yield db
    finally:
        db.close()
